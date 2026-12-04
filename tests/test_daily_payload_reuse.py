import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytz
from discord.ext import commands

from bot.api_client import ApiProcessingError, OjApiClient
from bot.utils import ui_helpers
from bot.utils.ui_helpers import (
    _get_daily_problems,
    _get_primary_daily_problem,
    create_problems_overview_embed,
    create_problems_overview_view,
    get_daily_payload,
    is_embed_within_limits,
    send_api_error,
    send_daily_challenge,
)


def _daily_problem(date: str = "2026-06-03") -> dict:
    return {
        "id": "1",
        "source": "leetcode",
        "slug": "two-sum",
        "title": "Two Sum",
        "difficulty": "Easy",
        "ac_rate": 52.34,
        "rating": 1234,
        "tags": ["Array"],
        "link": "https://leetcode.com/problems/two-sum/",
        "date": date,
    }


def _daily_response(date: str = "2026-06-03", domain: str = "com") -> dict:
    problem = _daily_problem(date)
    problem.pop("date")
    return {
        "date": date,
        "source": f"leetcode.{domain}",
        "problems": [problem],
    }


def _make_bot():
    bot = MagicMock(spec=commands.Bot)
    bot.api = SimpleNamespace(get_daily=AsyncMock(return_value=_daily_response()))
    bot.llm = MagicMock()
    bot.llm_pro = MagicMock()
    bot.config = SimpleNamespace(default_locale="zh-TW")
    bot.i18n = MagicMock()
    bot.i18n.resolve_locale = MagicMock(return_value="zh-TW")
    bot.i18n.t = MagicMock(side_effect=lambda key, locale, **kwargs: key.format(**kwargs))
    return bot


def _make_interaction():
    interaction = AsyncMock(spec=discord.Interaction)
    interaction.followup = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.guild = MagicMock()
    interaction.guild.id = 123
    interaction.guild_locale = None
    interaction.locale = discord.Locale.taiwan_chinese
    return interaction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("domain", "daily_source"),
    [("com", "leetcode.com"), ("cn", "leetcode.cn")],
)
async def test_get_daily_wraps_v040_flat_response(domain, daily_source):
    legacy_response = {
        "date": "2026-06-03",
        "domain": domain,
        "id": "1",
        "slug": "two-sum",
        "title": "Two Sum",
        "title_cn": "兩數之和",
    }
    api = OjApiClient("http://test")
    api._session = AsyncMock()
    api._request = AsyncMock(return_value=legacy_response)

    result = await api.get_daily(domain, "2026-06-03")

    assert result == {
        "date": "2026-06-03",
        "source": daily_source,
        "problems": [
            {
                "id": "1",
                "source": "leetcode",
                "slug": "two-sum",
                "title": "Two Sum",
                "title_cn": "兩數之和",
            }
        ],
    }
    assert legacy_response["domain"] == domain
    api._request.assert_awaited_once_with("GET", "daily", params={"domain": domain, "date": "2026-06-03"})


@pytest.mark.asyncio
async def test_get_daily_preserves_current_envelope_response():
    current_response = _daily_response()
    api = OjApiClient("http://test")
    api._session = AsyncMock()
    api._request = AsyncMock(return_value=current_response)

    result = await api.get_daily("com")

    assert result is current_response
    api._request.assert_awaited_once_with("GET", "daily", params={"domain": "com"})


@pytest.mark.asyncio
async def test_get_daily_payload_coalesces_concurrent_identical_requests(monkeypatch):
    bot = _make_bot()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fetch_daily(domain, date=None):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _daily_response(date or "2026-06-03", domain)

    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])
    bot.api.get_daily.side_effect = fetch_daily

    first = asyncio.create_task(get_daily_payload(bot, "com", "2026-06-03"))
    await started.wait()
    second = asyncio.create_task(get_daily_payload(bot, "com", "2026-06-03"))
    release.set()

    first_payload, second_payload = await asyncio.gather(first, second)

    assert first_payload is second_payload
    assert first_payload["challenge_info"]["id"] == "1"
    assert calls == 1


@pytest.mark.asyncio
async def test_get_daily_payload_reuses_short_lived_cache(monkeypatch):
    bot = _make_bot()
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])

    first_payload = await get_daily_payload(bot, "com", "2026-06-03")
    second_payload = await get_daily_payload(bot, "com", "2026-06-03")

    assert first_payload is second_payload
    assert bot.api.get_daily.await_count == 1


@pytest.mark.asyncio
async def test_current_daily_payload_cache_is_scoped_to_fallback_date(monkeypatch):
    bot = _make_bot()
    dates = iter(
        [
            datetime(2026, 6, 2, tzinfo=pytz.UTC),
            datetime(2026, 6, 3, tzinfo=pytz.UTC),
        ]
    )
    fetched_dates = iter(["2026-06-02", "2026-06-03"])
    monkeypatch.setattr(ui_helpers, "datetime", SimpleNamespace(now=lambda tz=None: next(dates)))
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])

    async def fetch_daily(domain, date=None):
        return _daily_response(next(fetched_dates), domain)

    bot.api.get_daily.side_effect = fetch_daily

    first_payload = await get_daily_payload(bot, "com")
    second_payload = await get_daily_payload(bot, "com")

    assert first_payload["resolved_date"] == "2026-06-02"
    assert second_payload["resolved_date"] == "2026-06-03"
    assert bot.api.get_daily.await_count == 2


@pytest.mark.asyncio
async def test_get_daily_payload_ignores_completed_failed_in_flight_task(monkeypatch):
    bot = _make_bot()
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])

    async def failed_fetch():
        raise ApiProcessingError("processing")

    failed_task = asyncio.create_task(failed_fetch())
    with pytest.raises(ApiProcessingError):
        await failed_task

    bot._daily_payload_in_flight = {("domain:com", "2026-06-03"): failed_task}

    payload = await get_daily_payload(bot, "com", "2026-06-03")

    assert payload["challenge_info"]["id"] == "1"
    assert bot.api.get_daily.await_count == 1


@pytest.mark.asyncio
async def test_get_daily_payload_cache_is_scoped_to_bot_instance(monkeypatch):
    first_bot = _make_bot()
    second_bot = _make_bot()
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])

    await get_daily_payload(first_bot, "com", "2026-06-03")
    await get_daily_payload(second_bot, "com", "2026-06-03")

    assert first_bot.api.get_daily.await_count == 1
    assert second_bot.api.get_daily.await_count == 1
    assert first_bot._daily_payload_cache is not second_bot._daily_payload_cache


@pytest.mark.asyncio
async def test_get_daily_payload_prunes_expired_cache_entries(monkeypatch):
    bot = _make_bot()
    old_payload = {
        "challenge_info": _daily_problem("2026-06-01"),
        "history_problems": [],
        "resolved_date": "2026-06-01",
    }
    bot._daily_payload_cache = {("domain:com", "2026-06-01"): (0.0, old_payload)}
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])
    monkeypatch.setattr(ui_helpers.time, "monotonic", lambda: 61.0)

    await get_daily_payload(bot, "com", "2026-06-03")

    assert ("domain:com", "2026-06-01") not in bot._daily_payload_cache
    assert ("domain:com", "2026-06-03") in bot._daily_payload_cache


@pytest.mark.asyncio
async def test_send_daily_challenge_uses_resolved_date_when_api_omits_date(monkeypatch):
    bot = _make_bot()
    response = _daily_response()
    response.pop("date")
    bot.api.get_daily.return_value = response
    fixed_now = datetime(2026, 6, 3, tzinfo=pytz.UTC)
    monkeypatch.setattr(ui_helpers, "datetime", SimpleNamespace(now=lambda tz=None: fixed_now))
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])
    bot.i18n.t = MagicMock(
        side_effect=lambda key, locale, **kwargs: f"Daily | {kwargs['date']}" if key == "ui.embed.daily_footer" else key
    )
    interaction = _make_interaction()

    await send_daily_challenge(bot=bot, interaction=interaction, domain="com", ephemeral=True)

    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert embed.footer.text == "Daily | 2026-06-03"


@pytest.mark.asyncio
async def test_send_daily_challenge_sends_each_manual_response_from_cached_payload(monkeypatch):
    bot = _make_bot()
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])
    first_interaction = _make_interaction()
    second_interaction = _make_interaction()

    await send_daily_challenge(bot=bot, interaction=first_interaction, domain="com", ephemeral=True)
    await send_daily_challenge(bot=bot, interaction=second_interaction, domain="com", ephemeral=False)

    assert bot.api.get_daily.await_count == 1
    first_interaction.followup.send.assert_awaited_once()
    second_interaction.followup.send.assert_awaited_once()
    assert first_interaction.followup.send.await_args.kwargs["ephemeral"] is True
    assert second_interaction.followup.send.await_args.kwargs["ephemeral"] is False


@pytest.mark.asyncio
async def test_current_daily_payload_does_not_pollute_explicit_fallback_date(monkeypatch):
    bot = _make_bot()
    fixed_now = datetime(2026, 6, 2, tzinfo=pytz.UTC)
    calls = []

    async def fetch_daily(domain, date=None):
        calls.append(date)
        response = _daily_response(date or "2026-06-02", domain)
        response["problems"][0]["title"] = "Current" if date is None else "Explicit"
        if date is None:
            response.pop("date")
        return response

    monkeypatch.setattr(ui_helpers, "datetime", SimpleNamespace(now=lambda tz=None: fixed_now))
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])
    bot.api.get_daily.side_effect = fetch_daily

    current_payload = await get_daily_payload(bot, "com")
    explicit_payload = await get_daily_payload(bot, "com", "2026-06-02")

    assert current_payload["challenge_info"]["title"] == "Current"
    assert explicit_payload["challenge_info"]["title"] == "Explicit"
    assert calls == [None, "2026-06-02"]


@pytest.mark.asyncio
async def test_get_daily_payload_shields_shared_fetch_from_waiter_cancellation(monkeypatch):
    bot = _make_bot()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fetch_daily(domain, date=None):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _daily_response(date or "2026-06-03", domain)

    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])
    bot.api.get_daily.side_effect = fetch_daily

    first = asyncio.create_task(get_daily_payload(bot, "com"))
    await started.wait()
    second = asyncio.create_task(get_daily_payload(bot, "com"))
    first.cancel()

    with pytest.raises(asyncio.CancelledError):
        await first

    release.set()
    payload = await second

    assert payload["challenge_info"]["id"] == "1"
    assert calls == 1


def _extra_problem(problem_id: str, source: str = "codeforces", title: str | None = None) -> dict:
    return {
        "id": problem_id,
        "source": source,
        "slug": problem_id,
        "title": title or f"Problem {problem_id}",
        "difficulty": None,
        "rating": 1500,
        "tags": ["greedy"],
        "link": f"https://codeforces.com/problemset/problem/{problem_id}",
    }


def _extra_response(source: str = "sheep", date: str = "2026-06-03", count: int = 2) -> dict:
    return {
        "date": date,
        "source": source,
        "problems": [_extra_problem(f"2000{chr(65 + i)}") for i in range(count)],
    }


def test_get_daily_problems_returns_shallow_copies_with_date_and_validates_shape():
    original_a = _extra_problem("2000A")
    original_b = _extra_problem("2000B")
    response = {"date": "2026-06-03", "source": "sheep", "problems": [original_a, original_b]}

    problems = _get_daily_problems(response)

    assert problems is not None
    assert [p["id"] for p in problems] == ["2000A", "2000B"]
    assert all(p["date"] == "2026-06-03" for p in problems)
    assert "date" not in original_a
    assert "date" not in original_b
    assert _get_primary_daily_problem(response) == problems[0]

    assert _get_daily_problems(None) is None
    assert _get_daily_problems({}) is None
    assert _get_daily_problems({"problems": []}) is None
    assert _get_daily_problems({"problems": "not-a-list"}) is None
    assert _get_daily_problems({"problems": [original_a, "invalid"]}) is None
    assert _get_primary_daily_problem({"problems": []}) is None


@pytest.mark.asyncio
async def test_get_daily_payload_isolates_cache_across_domains_and_sources(monkeypatch):
    bot = _make_bot()
    bot.api.get_daily = AsyncMock(side_effect=lambda domain, date=None: _daily_response(date or "2026-06-03", domain))
    bot.api.get_daily_by_source = AsyncMock(
        side_effect=lambda source, date=None: _extra_response(source, date or "2026-06-03", count=2)
    )
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda anchor_date: [])

    com_payload = await get_daily_payload(bot, "com", "2026-06-03")
    cn_payload = await get_daily_payload(bot, "cn", "2026-06-03")
    sheep_payload = await get_daily_payload(bot, source="sheep", date_str="2026-06-03")
    z3f_payload = await get_daily_payload(bot, source="0x3f", date_str="2026-06-03")

    # Repeated calls hit independent cached entries
    assert await get_daily_payload(bot, "com", "2026-06-03") is com_payload
    assert await get_daily_payload(bot, "cn", "2026-06-03") is cn_payload
    assert await get_daily_payload(bot, source="sheep", date_str="2026-06-03") is sheep_payload
    assert await get_daily_payload(bot, source="0x3f", date_str="2026-06-03") is z3f_payload

    assert bot.api.get_daily.await_count == 2
    assert bot.api.get_daily_by_source.await_count == 2
    assert set(bot._daily_payload_cache.keys()) == {
        ("domain:com", "2026-06-03"),
        ("domain:cn", "2026-06-03"),
        ("source:sheep", "2026-06-03"),
        ("source:0x3f", "2026-06-03"),
    }
    assert com_payload["daily_source"] == "leetcode.com"
    assert cn_payload["daily_source"] == "leetcode.cn"
    assert sheep_payload["daily_source"] == "sheep"
    assert len(sheep_payload["problems"]) == 2
    assert z3f_payload["daily_source"] == "0x3f"


@pytest.mark.asyncio
async def test_get_daily_payload_additional_source_uses_utc8_fallback_and_skips_history(monkeypatch):
    bot = _make_bot()
    bot.api.get_daily = AsyncMock(
        side_effect=lambda domain, date=None: {
            "source": f"leetcode.{domain}",
            "problems": [_daily_problem("2026-06-02") | {"date": None}],
        }
    )
    bot.api.get_daily_by_source = AsyncMock(
        return_value={
            "source": "sheep",
            "problems": [_extra_problem("2000A"), _extra_problem("2000B")],
        }
    )
    fixed_utc = datetime(2026, 6, 2, 17, 0, 0, tzinfo=pytz.UTC)  # 2026-06-03 01:00 in Asia/Taipei
    seen_tzs = []

    def fake_now(tz=None):
        seen_tzs.append(getattr(tz, "zone", str(tz)))
        return fixed_utc.astimezone(tz) if tz is not None else fixed_utc

    history_spy = AsyncMock(return_value=[])
    monkeypatch.setattr(ui_helpers, "datetime", SimpleNamespace(now=fake_now))
    monkeypatch.setattr(ui_helpers, "_fetch_daily_history", history_spy)

    lc_payload = await get_daily_payload(bot, "com")
    sheep_payload = await get_daily_payload(bot, source="sheep")

    assert seen_tzs == ["UTC", "Asia/Taipei"]
    assert lc_payload["resolved_date"] == "2026-06-02"
    assert sheep_payload["resolved_date"] == "2026-06-03"
    assert sheep_payload["history_problems"] == []
    assert history_spy.await_count == 1  # Called for leetcode.com, skipped for sheep
    bot.api.get_daily_by_source.assert_awaited_once_with("sheep", None)


@pytest.mark.asyncio
async def test_get_daily_payload_coalesces_concurrent_source_requests(monkeypatch):
    bot = _make_bot()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fetch_source(source, date=None):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return _extra_response(source, date or "2026-06-03", count=3)

    bot.api.get_daily_by_source = AsyncMock(side_effect=fetch_source)
    history_spy = AsyncMock(return_value=[])
    monkeypatch.setattr(ui_helpers, "_fetch_daily_history", history_spy)

    first = asyncio.create_task(get_daily_payload(bot, source="sheep"))
    await started.wait()
    second = asyncio.create_task(get_daily_payload(bot, source="sheep"))
    release.set()

    first_payload, second_payload = await asyncio.gather(first, second)

    assert first_payload is second_payload
    assert len(first_payload["problems"]) == 3
    assert calls == 1
    assert history_spy.await_count == 0


@pytest.mark.asyncio
async def test_overview_safety_helpers_and_ingestion_required_error():
    bot = _make_bot()
    problems = [_extra_problem(f"2000{i}") for i in range(25)]

    embed = create_problems_overview_embed(
        problems,
        "com",
        source_label="Sheep",
        footer_text="Sheep Daily | 2026-06-03",
        bot=bot,
        locale="en-US",
    )
    assert embed.footer.text == "Sheep Daily | 2026-06-03"
    assert is_embed_within_limits(embed) is True

    oversized_field_embed = discord.Embed(title="Too long")
    oversized_field_embed.add_field(name="Field", value="x" * 1025)
    assert is_embed_within_limits(oversized_field_embed) is False

    oversized_total_embed = discord.Embed(title="Total")
    for idx in range(7):
        oversized_total_embed.add_field(name=f"F{idx}", value="x" * 900)
    assert is_embed_within_limits(oversized_total_embed) is False

    view_25 = create_problems_overview_view(problems, "com", default_source=None)
    assert view_25 is not None
    assert len(view_25.children) == 25
    assert [btn.row for btn in view_25.children] == [i // 5 for i in range(25)]

    # Reject >25, empty, missing source when default_source=None, pipe delimiter, and overlong custom_id
    assert create_problems_overview_view([], "com", default_source=None) is None
    too_many = [_extra_problem(str(i)) for i in range(26)]
    assert create_problems_overview_view(too_many, "com", default_source=None) is None
    assert create_problems_overview_view([{"id": "2000A"}], "com", default_source=None) is None
    assert create_problems_overview_view([{"id": "2000A"}], "com") is not None  # legacy default_source="leetcode"
    assert create_problems_overview_view([_extra_problem("2000|A")], "com", default_source=None) is None
    assert create_problems_overview_view([_extra_problem("x" * 81)], "com", default_source=None) is None
    overlong_custom_id = [_extra_problem("x" * 75, source="codeforces")]
    assert create_problems_overview_view(overlong_custom_id, "com", default_source=None) is None

    interaction = _make_interaction()
    await send_api_error(interaction, "ingestion_required", bot, ephemeral=True)
    interaction.followup.send.assert_awaited_once_with("errors.api.ingestion_required", ephemeral=True)


@pytest.mark.asyncio
async def test_get_daily_payload_distinguishes_empty_200_from_404_for_additional_sources():
    bot = _make_bot()
    bot.api.get_daily_by_source = AsyncMock(
        side_effect=[
            {"date": "2026-06-03", "source": "sheep", "problems": []},
            None,
        ]
    )

    empty_payload = await get_daily_payload(bot, source="sheep")
    not_found_payload = await get_daily_payload(bot, source="sheep", date_str="2026-06-04")

    assert empty_payload == {
        "challenge_info": None,
        "problems": [],
        "history_problems": [],
        "resolved_date": "2026-06-03",
        "daily_source": "sheep",
    }
    assert not_found_payload is None


def test_is_embed_within_limits_enforces_individual_discord_limits():
    assert is_embed_within_limits(discord.Embed(title="T" * 256, description="D" * 100)) is True
    assert is_embed_within_limits(discord.Embed(title="T" * 257)) is False
    assert is_embed_within_limits(discord.Embed(title="Ok", description="D" * 4097)) is False

    overlong_field_name = discord.Embed(title="Ok")
    overlong_field_name.add_field(name="N" * 257, value="ok")
    assert is_embed_within_limits(overlong_field_name) is False

    too_many_fields = discord.Embed(title="Ok")
    for i in range(26):
        too_many_fields.add_field(name=f"F{i}", value="v")
    assert is_embed_within_limits(too_many_fields) is False

    overlong_footer = discord.Embed(title="Ok")
    overlong_footer.set_footer(text="F" * 2049)
    assert is_embed_within_limits(overlong_footer) is False

    overlong_author = discord.Embed(title="Ok")
    overlong_author.set_author(name="A" * 257)
    assert is_embed_within_limits(overlong_author) is False


@pytest.mark.asyncio
async def test_inflight_separates_manual_domain_from_scheduled_source_but_shares_cache(monkeypatch):
    bot = _make_bot()
    manual_started = asyncio.Event()
    release_manual = asyncio.Event()
    calls = []

    async def get_daily(*args, source=None, **_kwargs):
        calls.append((args, source))
        if source is None:
            manual_started.set()
            await release_manual.wait()
            return _daily_response("2026-06-03", "com")
        return _daily_response("2026-06-03", "com")

    bot.api.get_daily = AsyncMock(side_effect=get_daily)
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda _anchor: [])

    manual_task = asyncio.create_task(get_daily_payload(bot, domain="com", date_str="2026-06-03"))
    await manual_started.wait()
    scheduled_payload = await get_daily_payload(
        bot, domain="com", date_str="2026-06-03", source="leetcode.com", prefer_get_daily=True
    )
    release_manual.set()
    manual_payload = await manual_task

    assert len(calls) == 2
    assert scheduled_payload["daily_source"] == "leetcode.com"
    assert manual_payload["daily_source"] == "leetcode.com"
    assert await get_daily_payload(bot, domain="com", date_str="2026-06-03") is manual_payload


@pytest.mark.asyncio
async def test_concurrent_manual_and_scheduled_leetcode_share_history_fetches():
    expected_history_dates = ui_helpers.generate_history_dates("2026-06-03")
    assert len(expected_history_dates) > 0

    bot = _make_bot()
    primary_calls = []
    history_calls = []
    manual_primary_started = asyncio.Event()
    release_manual_primary = asyncio.Event()
    history_started = asyncio.Event()
    release_history = asyncio.Event()

    async def fake_get_daily(domain="com", date_str=None, *, date=None, source=None):
        effective_date = date if date is not None else date_str
        if effective_date == "2026-06-03":
            primary_calls.append(("get_daily", domain, effective_date, source))
            if len(primary_calls) == 1:
                manual_primary_started.set()
                await release_manual_primary.wait()
            return _daily_response(date=effective_date, domain=domain)

        history_calls.append((domain, effective_date))
        if effective_date == expected_history_dates[0]:
            history_started.set()
            await release_history.wait()
        return _daily_response(date=effective_date, domain=domain)

    async def fake_get_daily_by_source(source, date_str=None):
        primary_calls.append(("get_daily_by_source", source, date_str))
        return _daily_response(date=date_str or "2026-06-03", domain="com")

    bot.api = SimpleNamespace(
        get_daily=AsyncMock(side_effect=fake_get_daily),
        get_daily_by_source=AsyncMock(side_effect=fake_get_daily_by_source),
    )

    manual_task = asyncio.create_task(get_daily_payload(bot, domain="com", date_str="2026-06-03"))
    await manual_primary_started.wait()
    scheduled_task = asyncio.create_task(
        get_daily_payload(bot, domain="com", date_str="2026-06-03", source="leetcode.com", prefer_get_daily=True)
    )

    # Let scheduled finish its primary call and enter _fetch_daily_history first, then release manual
    await history_started.wait()
    release_manual_primary.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release_history.set()

    manual_payload, scheduled_payload = await asyncio.gather(manual_task, scheduled_task)

    assert len(primary_calls) == 2
    assert len(history_calls) == len(expected_history_dates)
    assert manual_payload["daily_source"] == "leetcode.com"
    assert scheduled_payload["daily_source"] == "leetcode.com"
    assert len(manual_payload["history_problems"]) == len(expected_history_dates)
    assert len(scheduled_payload["history_problems"]) == len(expected_history_dates)


@pytest.mark.asyncio
async def test_fetch_daily_history_skips_cache_on_transient_error():
    expected_history_dates = ui_helpers.generate_history_dates("2026-06-03")
    assert len(expected_history_dates) >= 2

    bot = _make_bot()
    fail_once = True

    async def fake_get_daily(domain="com", date_str=None):
        nonlocal fail_once
        if date_str == expected_history_dates[0] and fail_once:
            fail_once = False
            raise ApiProcessingError("transient upstream processing")
        return _daily_response(date=date_str or "2026-06-03", domain=domain)

    bot.api = SimpleNamespace(get_daily=AsyncMock(side_effect=fake_get_daily))

    first = await ui_helpers._fetch_daily_history(bot, "com", "2026-06-03")
    assert len(first) == len(expected_history_dates) - 1

    # Because the first run experienced a transient error, it must NOT cache the incomplete result
    second = await ui_helpers._fetch_daily_history(bot, "com", "2026-06-03")
    assert len(second) == len(expected_history_dates)
    assert bot.api.get_daily.await_count == len(expected_history_dates) * 2


@pytest.mark.asyncio
async def test_scheduled_source_delivery_uses_extended_timeout_while_manual_preserves_session_timeout():
    api = OjApiClient("https://example.test/api/v1", timeout=10)
    recorded_timeouts = []

    async def fake_do_request(_method, _path, **kwargs):
        recorded_timeouts.append(kwargs.get("timeout"))
        return {"date": "2026-06-09", "source": "sheep", "problems": [_daily_problem("2026-06-09")]}

    api._do_request = AsyncMock(side_effect=fake_do_request)

    bot = _make_bot()
    bot.api = api
    bot.get_channel = MagicMock(return_value=None)

    manual_payload = await get_daily_payload(bot, source="sheep")
    assert manual_payload is not None
    assert recorded_timeouts == [None]

    channel = AsyncMock()
    channel.guild = SimpleNamespace(id=123)
    bot.get_channel = MagicMock(return_value=channel)
    bot.db = SimpleNamespace(get_daily_push_with_version=lambda *_a: (None, None))

    # Scheduled delivery bypasses cached entry because inflight_key / fresh date differs when clearing cache
    bot._daily_payload_cache.clear()
    await send_daily_challenge(bot, 456, None, daily_source="sheep")
    assert len(recorded_timeouts) == 2
    assert recorded_timeouts[1] is not None and recorded_timeouts[1].total >= 25


def test_overview_embed_splits_long_problem_lines_within_discord_field_limit():
    problems = [
        {
            "id": f"CF2100{chr(65 + idx)}",
            "source": "codeforces",
            "title": f"Long Problem {idx} " + ("X" * 180),
            "difficulty": "1800",
            "rating": 1800,
            "link": f"https://codeforces.com/problemset/problem/2100/{chr(65 + idx)}",
        }
        for idx in range(5)
    ]

    embed = create_problems_overview_embed(problems, "com", source_label="Sheep", show_instructions=False)

    assert is_embed_within_limits(embed) is True
    assert len(embed.fields) > 1
    assert all(len(field.value) <= 1024 for field in embed.fields)
    combined = "\n".join(field.value for field in embed.fields)
    positions = [combined.index(f"Long Problem {idx}") for idx in range(5)]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("locale", "expected_header"),
    [("zh-TW", "每日推送"), ("zh-CN", "每日推送"), ("en-US", "Daily Pushes")],
)
def test_settings_embed_empty_pushes_localizes_field_title(locale, expected_header):
    from pathlib import Path

    from bot.i18n import I18nService

    bot = SimpleNamespace(
        i18n=I18nService(locales_dir=Path(__file__).resolve().parents[1] / "src" / "bot" / "i18n" / "locales")
    )
    embed = ui_helpers.create_settings_embed("Guild", [], language=locale, bot=bot, locale=locale)
    assert embed.fields[-1].name == expected_header
