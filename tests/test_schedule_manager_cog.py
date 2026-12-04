import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import pytz
from discord.ext import commands

from bot.api_client import ApiDailyNotFoundError, ApiProcessingError
from bot.app import _create_reschedule_helper
from bot.cogs import schedule_manager_cog as schedule_module
from bot.cogs.schedule_manager_cog import ScheduleManagerCog


def _push(source: str, *, channel_id: int = 456, post_time: str = "09:30") -> dict:
    return {
        "server_id": 123,
        "source": source,
        "channel_id": channel_id,
        "role_id": 789,
        "post_time": post_time,
        "timezone": "UTC",
        "language": "zh-TW",
    }


def _make_bot():
    bot = MagicMock(spec=commands.Bot)
    bot.config = SimpleNamespace(default_locale="zh-TW")
    bot.i18n = MagicMock()
    bot.i18n.resolve_locale = MagicMock(return_value="zh-TW")
    bot.db = MagicMock()
    bot.logger = MagicMock()
    return bot


def test_scheduler_job_defaults_prevent_overlapping_daily_jobs():
    cog = ScheduleManagerCog(_make_bot())

    assert cog.scheduler._job_defaults["coalesce"] is True
    assert cog.scheduler._job_defaults["max_instances"] == 1
    assert cog.scheduler._job_defaults["misfire_grace_time"] == 300


@pytest.mark.asyncio
async def test_initialize_schedules_creates_one_job_per_push(monkeypatch):
    bot = _make_bot()
    bot.db.get_all_daily_pushes.return_value = [_push("leetcode.com"), _push("sheep"), _push("0x3f")]
    cog = ScheduleManagerCog(bot)
    monkeypatch.setattr(cog.scheduler, "start", MagicMock())
    monkeypatch.setattr(cog.scheduler, "remove_all_jobs", MagicMock())
    monkeypatch.setattr(cog.scheduler, "get_job", MagicMock(return_value=None))
    add_job = MagicMock()
    monkeypatch.setattr(cog.scheduler, "add_job", add_job)

    await cog.initialize_schedules()

    assert [item.kwargs["id"] for item in add_job.call_args_list] == [
        "daily_challenge:123:leetcode.com",
        "daily_challenge:123:sheep",
        "daily_challenge:123:0x3f",
    ]


@pytest.mark.asyncio
async def test_add_server_schedule_keeps_source_identity_and_misfire_grace_time(monkeypatch):
    cog = ScheduleManagerCog(_make_bot())
    add_job = MagicMock()
    monkeypatch.setattr(cog.scheduler, "add_job", add_job)
    monkeypatch.setattr(cog.scheduler, "get_job", MagicMock(return_value=None))

    await cog.add_server_schedule(_push("sheep"))

    kwargs = add_job.call_args.kwargs
    assert kwargs["misfire_grace_time"] == 300
    assert kwargs["id"] == "daily_challenge:123:sheep"
    assert kwargs["args"] == [123, "sheep", 456, 789, "UTC"]


@pytest.mark.asyncio
async def test_invalid_push_does_not_prevent_peer_source_schedule(monkeypatch):
    bot = _make_bot()
    bot.db.get_all_daily_pushes.return_value = [_push("sheep", post_time="bad"), _push("0x3f")]
    cog = ScheduleManagerCog(bot)
    monkeypatch.setattr(cog.scheduler, "start", MagicMock())
    monkeypatch.setattr(cog.scheduler, "remove_all_jobs", MagicMock())
    monkeypatch.setattr(cog.scheduler, "get_job", MagicMock(return_value=None))
    add_job = MagicMock()
    monkeypatch.setattr(cog.scheduler, "add_job", add_job)

    await cog.initialize_schedules()

    add_job.assert_called_once()
    assert add_job.call_args.kwargs["id"] == "daily_challenge:123:0x3f"


@pytest.mark.asyncio
async def test_duplicate_scheduled_delivery_is_skipped_per_source(monkeypatch):
    cog = ScheduleManagerCog(_make_bot())
    release = asyncio.Event()
    send_calls = 0

    async def send_daily_challenge(**kwargs):
        nonlocal send_calls
        send_calls += 1
        await release.wait()
        return {"title": "Two Sum"}

    monkeypatch.setattr(schedule_module, "send_daily_challenge", send_daily_challenge)

    first = asyncio.create_task(cog.send_daily_challenge_job(123, "sheep", 456, 789))
    await asyncio.sleep(0)
    duplicate = asyncio.create_task(cog.send_daily_challenge_job(123, "sheep", 456, 789))
    peer_source = asyncio.create_task(cog.send_daily_challenge_job(123, "0x3f", 456, 789))
    await asyncio.sleep(0)
    release.set()

    await asyncio.gather(first, duplicate, peer_source)

    assert send_calls == 2
    assert cog.scheduled_deliveries_in_progress == set()


@pytest.mark.asyncio
async def test_scheduled_delivery_forwards_source_and_uses_source_guard(monkeypatch):
    cog = ScheduleManagerCog(_make_bot())
    fixed_utc = datetime(2026, 6, 2, 16, tzinfo=pytz.UTC)
    sent_kwargs = None

    async def send_daily_challenge(**kwargs):
        nonlocal sent_kwargs
        sent_kwargs = kwargs
        assert cog.scheduled_deliveries_in_progress == {(123, 456, "sheep", "2026-06-03")}
        return {"title": "Two Sum"}

    monkeypatch.setattr(schedule_module, "datetime", SimpleNamespace(now=lambda tz=None: fixed_utc.astimezone(tz)))
    monkeypatch.setattr(schedule_module, "send_daily_challenge", send_daily_challenge)

    await cog.send_daily_challenge_job(123, "sheep", 456, 789, "Asia/Taipei")

    assert sent_kwargs["daily_source"] == "sheep"
    assert "date_str" not in sent_kwargs


@pytest.mark.asyncio
async def test_scheduled_source_not_found_is_expected_skip(monkeypatch):
    cog = ScheduleManagerCog(_make_bot())
    send = AsyncMock(side_effect=ApiDailyNotFoundError("0x3f"))
    monkeypatch.setattr(schedule_module, "send_daily_challenge", send)

    await cog.send_daily_challenge_job(123, "0x3f", 456)

    send.assert_awaited_once()
    assert cog.scheduled_deliveries_in_progress == set()


@pytest.mark.asyncio
async def test_processing_response_retries_source_delivery(monkeypatch):
    cog = ScheduleManagerCog(_make_bot())
    send = AsyncMock(side_effect=[ApiProcessingError(), {"title": "Two Sum"}])
    sleep = AsyncMock()
    monkeypatch.setattr(schedule_module, "send_daily_challenge", send)
    monkeypatch.setattr(schedule_module.asyncio, "sleep", sleep)
    monkeypatch.setattr(schedule_module.random, "uniform", lambda *_args: 0)

    await cog.send_daily_challenge_job(123, "sheep", 456)

    assert send.await_count == 2
    assert all(item.kwargs["daily_source"] == "sheep" for item in send.await_args_list)
    sleep.assert_awaited_once_with(2)


@pytest.mark.asyncio
async def test_scheduled_delivery_guard_cleans_up_after_exception(monkeypatch):
    cog = ScheduleManagerCog(_make_bot())
    send = AsyncMock(side_effect=RuntimeError("discord send failed"))
    monkeypatch.setattr(schedule_module, "send_daily_challenge", send)

    await cog.send_daily_challenge_job(123, "leetcode.com", 456, 789)
    await cog.send_daily_challenge_job(123, "leetcode.com", 456, 789)

    assert send.await_count == 2
    assert cog.scheduled_deliveries_in_progress == set()


@pytest.mark.asyncio
async def test_targeted_source_removal_preserves_peer_jobs(monkeypatch):
    bot = _make_bot()
    bot.db.get_daily_push.return_value = None
    cog = ScheduleManagerCog(bot)
    get_job = MagicMock(return_value=object())
    remove_job = MagicMock()
    monkeypatch.setattr(cog.scheduler, "get_job", get_job)
    monkeypatch.setattr(cog.scheduler, "remove_job", remove_job)

    await cog.reschedule_daily_challenge(123, "sheep")

    get_job.assert_called_once_with("daily_challenge:123:sheep")
    remove_job.assert_called_once_with("daily_challenge:123:sheep")
    bot.db.get_daily_push.assert_called_once_with(123, "sheep")


@pytest.mark.asyncio
async def test_server_reschedule_rebuilds_all_source_jobs(monkeypatch):
    bot = _make_bot()
    bot.db.get_daily_pushes.return_value = [_push("leetcode.com"), _push("0x3f")]
    cog = ScheduleManagerCog(bot)
    monkeypatch.setattr(cog.scheduler, "get_job", MagicMock(return_value=object()))
    remove_job = MagicMock()
    monkeypatch.setattr(cog.scheduler, "remove_job", remove_job)
    add_schedule = AsyncMock()
    monkeypatch.setattr(cog, "add_server_schedule", add_schedule)

    await cog.reschedule_daily_challenge(123)

    assert remove_job.call_args_list == [
        call("daily_challenge:123:leetcode.com"),
        call("daily_challenge:123:sheep"),
        call("daily_challenge:123:0x3f"),
    ]
    assert [item.args[0]["source"] for item in add_schedule.await_args_list] == ["leetcode.com", "0x3f"]


@pytest.mark.asyncio
async def test_app_reschedule_helper_forwards_optional_source():
    bot = _make_bot()
    schedule_cog = SimpleNamespace(reschedule_daily_challenge=AsyncMock())
    bot.get_cog.return_value = schedule_cog
    helper = _create_reschedule_helper(bot)

    await helper(123, "config_update", source="sheep")

    schedule_cog.reschedule_daily_challenge.assert_awaited_once_with(123, "sheep")


@pytest.mark.asyncio
async def test_removing_source_cancels_inflight_delivery_and_keeps_peer_sources(monkeypatch):
    bot = _make_bot()
    bot.db.get_daily_push.side_effect = lambda _sid, src: (None if src == "sheep" else _push(src))
    cog = ScheduleManagerCog(bot)
    monkeypatch.setattr(cog.scheduler, "get_job", MagicMock(return_value=None))
    monkeypatch.setattr(cog.scheduler, "add_job", MagicMock())

    sheep_started = asyncio.Event()
    peer_started = asyncio.Event()
    release_peer = asyncio.Event()
    sent_sources = []

    async def fake_send_daily_challenge(*, daily_source=None, **_kwargs):
        if daily_source == "sheep":
            sheep_started.set()
            await asyncio.Future()  # wait until cancelled
        peer_started.set()
        await release_peer.wait()
        sent_sources.append(daily_source)
        return {"title": "OK"}

    monkeypatch.setattr(schedule_module, "send_daily_challenge", fake_send_daily_challenge)

    sheep_task = asyncio.create_task(cog.send_daily_challenge_job(123, "sheep", 456, 789))
    peer_task = asyncio.create_task(cog.send_daily_challenge_job(123, "0x3f", 456, 789))
    await asyncio.gather(sheep_started.wait(), peer_started.wait())

    await cog.reschedule_daily_challenge(123, "sheep")
    with pytest.raises(asyncio.CancelledError):
        await sheep_task

    release_peer.set()
    await peer_task
    assert sent_sources == ["0x3f"]


@pytest.mark.asyncio
async def test_schedule_version_and_cleared_role_abort_stale_job(tmp_path, monkeypatch):
    import logging
    from types import SimpleNamespace

    from bot.utils import ui_helpers
    from bot.utils.database import SettingsDatabaseManager

    db = SettingsDatabaseManager(tmp_path / "schedule_version.db")
    assert db.set_daily_push(123, "sheep", 456, role_id=789, post_time="08:00", timezone="UTC") is True
    push, version = db.get_daily_push_with_version(123, "sheep")
    assert push is not None and version is not None

    added_jobs = []

    class _DummyScheduler:
        def get_job(self, _job_id):
            return None

        def get_jobs(self):
            return []

        def remove_job(self, _job_id):
            return None

        def add_job(self, func, trigger, args=None, kwargs=None, id=None, **_extra):
            added_jobs.append({"func": func, "args": args, "kwargs": kwargs, "id": id})

    class _DummyChannel:
        def __init__(self):
            self.id = 456
            self.guild = SimpleNamespace(id=123)
            self.sent = []

        async def send(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    channel = _DummyChannel()

    class _DummyBot:
        def __init__(self):
            self.db = db
            self.llm = None
            self.llm_pro = None
            self.config = SimpleNamespace(default_locale="en-US")
            self.i18n = SimpleNamespace(
                resolve_locale=lambda **_kw: "en-US",
                t=lambda key, *_a, **_kw: key,
            )

        def get_channel(self, channel_id):
            return channel if channel_id == 456 else None

    bot = _DummyBot()
    cog = schedule_module.ScheduleManagerCog.__new__(schedule_module.ScheduleManagerCog)
    cog.bot = bot
    cog.logger = logging.getLogger("test_schedule_version")
    cog.scheduler = _DummyScheduler()
    cog._active_source_tasks = {}

    await cog.add_server_schedule(push)
    assert len(added_jobs) == 1
    assert added_jobs[0]["kwargs"] == {"expected_version": version}

    # Case 1: role_id cleared before already-submitted job starts (same row, version unchanged)
    assert db.set_daily_push(123, "sheep", 456, role_id=None, post_time="08:00", timezone="UTC") is True
    called_send = []

    async def fake_send_daily_challenge(*args, **kwargs):
        called_send.append((args, kwargs))

    monkeypatch.setattr(schedule_module, "send_daily_challenge", fake_send_daily_challenge)
    await cog.send_daily_challenge_job(*added_jobs[0]["args"], **added_jobs[0]["kwargs"])
    assert called_send == []
    assert channel.sent == []

    # Case 2: version changes mid-flight inside ui_helpers.send_daily_challenge before channel.send
    assert db.set_daily_push(123, "sheep", 456, role_id=789, post_time="08:00", timezone="UTC") is True
    _, version_v2 = db.get_daily_push_with_version(123, "sheep")
    assert version_v2 is not None

    async def fake_get_daily_payload(*_args, **_kwargs):
        # Mutate push version while daily fetch is in flight
        assert db.delete_daily_push(123, "sheep") is True
        assert db.set_daily_push(123, "sheep", 456, role_id=789, post_time="08:00", timezone="UTC") is True
        problem = {
            "id": "demo-1",
            "source": "sheep",
            "slug": "demo-problem",
            "title": "Demo",
            "title_cn": "",
            "link": "https://example.com",
            "difficulty": "Medium",
            "ac_rate": 50.0,
            "rating": 1500,
            "tags": [],
            "date": "2026-06-04",
        }
        return {
            "challenge_info": problem,
            "problems": [problem],
            "history_problems": [],
            "resolved_date": "2026-06-04",
            "daily_source": "sheep",
        }

    monkeypatch.setattr(ui_helpers, "get_daily_payload", fake_get_daily_payload)
    await ui_helpers.send_daily_challenge(bot, 456, 789, daily_source="sheep", expected_push_version=version_v2)
    assert channel.sent == []


@pytest.mark.asyncio
async def test_send_daily_challenge_job_honors_processing_retry_after(monkeypatch):
    import logging
    from types import SimpleNamespace

    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr(schedule_module.asyncio, "sleep", fake_sleep)

    attempts = 0

    async def fake_send_daily_challenge(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ApiProcessingError("fetching upstream", retry_after=30)
        return {"title": "Ready Problem"}

    monkeypatch.setattr(schedule_module, "send_daily_challenge", fake_send_daily_challenge)

    cog = schedule_module.ScheduleManagerCog.__new__(schedule_module.ScheduleManagerCog)
    cog.bot = SimpleNamespace(
        db=SimpleNamespace(),
        config=SimpleNamespace(default_locale="en-US"),
        i18n=SimpleNamespace(resolve_locale=lambda **_kw: "en-US"),
    )
    cog.logger = logging.getLogger("test_retry_after")
    cog.scheduled_delivery_lock = asyncio.Lock()
    cog.scheduled_deliveries_in_progress = set()
    cog._active_source_tasks = {}

    await cog.send_daily_challenge_job(123, "sheep", 456, 789, "UTC")

    assert attempts == 2
    assert len(sleep_calls) == 1
    assert 30.0 <= sleep_calls[0] <= 30.5


@pytest.mark.asyncio
async def test_schedule_atomic_snapshot_prevents_stale_trigger_with_new_version(tmp_path):
    import logging
    from types import SimpleNamespace

    from bot.utils.database import SettingsDatabaseManager

    db = SettingsDatabaseManager(tmp_path / "atomic_schedule.db")
    assert (
        db.set_daily_push_and_language(
            123, "sheep", 456, role_id=None, post_time="08:00", timezone="UTC", language="en-US"
        )
        is True
    )
    stale_snapshot = db.get_daily_push(123, "sheep")
    assert stale_snapshot is not None
    assert "version" not in stale_snapshot

    # Simulate another SQLite connection updating post_time + version before scheduling runs
    assert db.set_daily_push(123, "sheep", 456, role_id=None, post_time="10:00", timezone="UTC") is True
    _, latest_version = db.get_daily_push_with_version(123, "sheep")
    assert latest_version is not None

    added_jobs = []

    class _DummyScheduler:
        running = True

        def get_job(self, _job_id):
            return None

        def remove_all_jobs(self):
            added_jobs.clear()

        def remove_job(self, _job_id):
            return None

        def add_job(self, func, trigger, args=None, kwargs=None, id=None, **_extra):
            added_jobs.append({"func": func, "trigger": trigger, "args": args, "kwargs": kwargs, "id": id})

    cog = schedule_module.ScheduleManagerCog.__new__(schedule_module.ScheduleManagerCog)
    cog.bot = SimpleNamespace(db=db)
    cog.logger = logging.getLogger("test_atomic_schedule")
    cog.scheduler = _DummyScheduler()
    cog._active_source_tasks = {}

    # Unversioned input triggers single atomic SQLite read so trigger matches latest_version (10:00, not 08:00)
    await cog.add_server_schedule(stale_snapshot)
    assert len(added_jobs) == 1
    hour_field = next(f for f in added_jobs[0]["trigger"].fields if f.name == "hour")
    assert str(hour_field) == "10"
    assert added_jobs[0]["kwargs"] == {"expected_version": latest_version}

    # initialize_schedules and reschedule_daily_challenge also fetch rows+version atomically
    await cog.initialize_schedules()
    assert len(added_jobs) == 1
    assert added_jobs[0]["kwargs"] == {"expected_version": latest_version}

    added_jobs.clear()
    await cog.reschedule_daily_challenge(123, "sheep")
    assert len(added_jobs) == 1
    assert added_jobs[0]["kwargs"] == {"expected_version": latest_version}


@pytest.mark.asyncio
async def test_notification_only_change_preserves_inflight_delivery_and_uses_live_target(tmp_path, monkeypatch):
    import logging
    from types import SimpleNamespace

    from bot.utils import ui_helpers
    from bot.utils.database import SettingsDatabaseManager

    db = SettingsDatabaseManager(tmp_path / "inflight_edit.db")
    assert db.set_daily_push(123, "sheep", 456, role_id=789, post_time="08:00", timezone="UTC") is True
    push, _ = db.get_daily_push_with_version(123, "sheep")

    class _DummyScheduler:
        def get_job(self, _job_id):
            return None

        def remove_job(self, _job_id):
            return None

        def add_job(self, func, trigger, args=None, kwargs=None, id=None, **_extra):
            added_jobs.append({"func": func, "args": args, "kwargs": kwargs, "id": id})

    class _DummyChannel:
        def __init__(self, cid):
            self.id = cid
            self.guild = SimpleNamespace(id=123, get_role=lambda rid: SimpleNamespace(mention=f"<@&{rid}>"))
            self.sent = []

        async def send(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    added_jobs = []
    old_channel = _DummyChannel(456)
    new_channel = _DummyChannel(999)

    class _DummyBot:
        def __init__(self):
            self.db = db
            self.llm = None
            self.llm_pro = None
            self.config = SimpleNamespace(default_locale="en-US")
            self.i18n = SimpleNamespace(
                resolve_locale=lambda **_kw: "en-US",
                t=lambda key, *_a, **_kw: key,
            )

        def get_channel(self, cid):
            return {456: old_channel, 999: new_channel}.get(cid)

    cog = schedule_module.ScheduleManagerCog.__new__(schedule_module.ScheduleManagerCog)
    cog.bot = _DummyBot()
    cog.logger = logging.getLogger("test_inflight_notify_edit")
    cog.scheduler = _DummyScheduler()
    cog.scheduled_delivery_lock = asyncio.Lock()
    cog.scheduled_deliveries_in_progress = set()
    cog._active_source_tasks = {}

    await cog.add_server_schedule(push)

    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def fake_get_daily_payload(*_args, **_kwargs):
        fetch_started.set()
        await release_fetch.wait()
        problem = {
            "id": "demo-1",
            "source": "sheep",
            "slug": "demo-problem",
            "title": "Demo",
            "title_cn": "",
            "link": "https://example.com",
            "difficulty": "Medium",
            "ac_rate": 50.0,
            "rating": 1500,
            "tags": [],
            "date": "2026-06-04",
        }
        return {
            "challenge_info": problem,
            "problems": [problem],
            "history_problems": [],
            "resolved_date": "2026-06-04",
            "daily_source": "sheep",
        }

    monkeypatch.setattr(ui_helpers, "get_daily_payload", fake_get_daily_payload)

    job_task = asyncio.create_task(cog.send_daily_challenge_job(*added_jobs[0]["args"], **added_jobs[0]["kwargs"]))
    await fetch_started.wait()

    # Admin updates channel + clears role while keeping 08:00 UTC
    assert db.set_daily_push(123, "sheep", 999, role_id=None, post_time="08:00", timezone="UTC") is True
    await cog.reschedule_daily_challenge(123, "sheep")
    assert not job_task.cancelled()

    release_fetch.set()
    await job_task

    assert old_channel.sent == []
    assert len(new_channel.sent) == 1
    assert new_channel.sent[0][1]["content"] is None


@pytest.mark.asyncio
async def test_scheduled_retry_pins_source_publish_date_across_midnight(monkeypatch):
    import logging

    now_utc = datetime(2026, 6, 3, 15, 59, 30, tzinfo=pytz.UTC)  # 23:59:30 Asia/Taipei
    seen_dates = []

    async def fake_sleep(_seconds):
        nonlocal now_utc
        now_utc = datetime(2026, 6, 3, 16, 1, 0, tzinfo=pytz.UTC)  # 00:01:00 next day in Asia/Taipei

    async def fake_send_daily_challenge(**kwargs):
        seen_dates.append(kwargs.get("date_str"))
        if len(seen_dates) == 1:
            raise ApiProcessingError("fetching upstream", retry_after=90)
        return {"title": "Pinned Date Problem"}

    monkeypatch.setattr(schedule_module, "datetime", SimpleNamespace(now=lambda tz=None: now_utc.astimezone(tz)))
    monkeypatch.setattr(schedule_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(schedule_module, "send_daily_challenge", fake_send_daily_challenge)

    cog = schedule_module.ScheduleManagerCog.__new__(schedule_module.ScheduleManagerCog)
    cog.bot = SimpleNamespace(
        db=SimpleNamespace(),
        config=SimpleNamespace(default_locale="en-US"),
        i18n=SimpleNamespace(resolve_locale=lambda **_kw: "en-US"),
    )
    cog.logger = logging.getLogger("test_midnight_retry")
    cog.scheduled_delivery_lock = asyncio.Lock()
    cog.scheduled_deliveries_in_progress = set()
    cog._active_source_tasks = {}

    await cog.send_daily_challenge_job(123, "sheep", 456, 789, "Asia/Taipei")

    assert seen_dates == [None, "2026-06-03"]
