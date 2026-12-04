from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from bot.api_client import ApiDailyNotFoundError, OjApiClient
from bot.i18n import I18nService
from bot.utils import ui_helpers
from bot.utils.ui_helpers import get_daily_payload, send_daily_challenge


def _problem(problem_id: str, title: str) -> dict:
    return {
        "id": problem_id,
        "source": "codeforces",
        "slug": problem_id,
        "title": title,
        "difficulty": "1500",
        "rating": 1500,
        "tags": ["dp"],
        "link": f"https://codeforces.com/problemset/problem/{problem_id}",
    }


def _bot_with_daily(daily: dict):
    bot = MagicMock(spec=commands.Bot)
    bot.api = SimpleNamespace(get_daily=AsyncMock(return_value=daily))
    bot.config = SimpleNamespace(default_locale="zh-TW")
    bot.i18n = MagicMock()
    bot.i18n.t = MagicMock(side_effect=lambda key, locale, **kwargs: key.format(**kwargs))
    bot.llm = MagicMock()
    bot.llm_pro = MagicMock()
    channel = MagicMock()
    channel.send = AsyncMock()
    channel.guild.get_role.return_value = None
    bot.get_channel.return_value = channel
    return bot, channel


@pytest.mark.asyncio
async def test_api_client_get_daily_uses_source_without_domain():
    client = OjApiClient("https://example.test/api/v1")
    client._request = AsyncMock(return_value={"date": "2026-06-09", "source": "sheep", "problems": []})

    await client.get_daily(date="2026-06-09", source="sheep")

    client._request.assert_awaited_once_with(
        "GET",
        "daily",
        params={"source": "sheep", "date": "2026-06-09"},
    )


@pytest.mark.asyncio
async def test_api_client_get_daily_preserves_domain_calls():
    client = OjApiClient("https://example.test/api/v1")
    client._request = AsyncMock(return_value={"id": "1"})

    await client.get_daily("cn", "2026-06-09")

    client._request.assert_awaited_once_with(
        "GET",
        "daily",
        params={"domain": "cn", "date": "2026-06-09"},
    )


@pytest.mark.asyncio
async def test_api_client_distinguishes_missing_additional_source():
    client = OjApiClient("https://example.test/api/v1")
    client._request = AsyncMock(return_value=None)

    with pytest.raises(ApiDailyNotFoundError):
        await client.get_daily(source="0x3f")


@pytest.mark.asyncio
async def test_daily_payload_cache_is_isolated_by_source(monkeypatch):
    responses = {
        "sheep": {"date": "2026-06-09", "source": "sheep", "problems": [_problem("1A", "A")]},
        "0x3f": {"date": "2026-06-09", "source": "0x3f", "problems": [_problem("2B", "B")]},
    }
    bot, _ = _bot_with_daily(responses["sheep"])

    async def get_daily(*_args, source=None, **_kwargs):
        return responses[source]

    bot.api.get_daily.side_effect = get_daily
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda _anchor: [])

    sheep = await get_daily_payload(bot, date_str="2026-06-09", source="sheep")
    zero_x3f = await get_daily_payload(bot, date_str="2026-06-09", source="0x3f")
    sheep_again = await get_daily_payload(bot, date_str="2026-06-09", source="sheep")

    assert sheep["challenge_info"]["id"] == "1A"
    assert zero_x3f["challenge_info"]["id"] == "2B"
    assert sheep_again is sheep
    assert bot.api.get_daily.await_count == 2


@pytest.mark.asyncio
async def test_multi_problem_source_uses_existing_overview_helpers(monkeypatch):
    daily = {
        "date": "2026-06-09",
        "source": "sheep",
        "problems": [_problem("1A", "A"), _problem("2B", "B")],
    }
    bot, channel = _bot_with_daily(daily)
    overview_embed = discord.Embed(title="Sheep Daily")
    overview_view = MagicMock()
    create_overview_embed = MagicMock(return_value=overview_embed)
    create_overview_view = MagicMock(return_value=overview_view)
    create_problem_embed = AsyncMock()
    monkeypatch.setattr(ui_helpers, "create_problems_overview_embed", create_overview_embed)
    monkeypatch.setattr(ui_helpers, "create_problems_overview_view", create_overview_view)
    monkeypatch.setattr(ui_helpers, "create_problem_embed", create_problem_embed)

    result = await send_daily_challenge(bot=bot, channel_id=123, daily_source="sheep", guild_locale="zh-TW")

    bot.api.get_daily.assert_awaited_once_with(source="sheep")
    create_overview_embed.assert_called_once()
    expected_problems = [{**problem, "date": "2026-06-09"} for problem in daily["problems"]]
    create_overview_view.assert_called_once_with(expected_problems, "com")
    create_problem_embed.assert_not_awaited()
    channel.send.assert_awaited_once_with(content=None, embed=overview_embed, view=overview_view)
    assert result["id"] == "1A"


@pytest.mark.asyncio
async def test_single_problem_source_preserves_daily_problem_rendering(monkeypatch):
    problem = _problem("1A", "A")
    daily = {"date": "2026-06-09", "source": "sheep", "problems": [problem]}
    bot, channel = _bot_with_daily(daily)
    problem_embed = discord.Embed(title="A")
    problem_view = MagicMock()
    create_problem_embed = AsyncMock(return_value=problem_embed)
    create_problem_view = AsyncMock(return_value=problem_view)
    create_overview_embed = MagicMock()
    monkeypatch.setattr(ui_helpers, "create_problem_embed", create_problem_embed)
    monkeypatch.setattr(ui_helpers, "create_problem_view", create_problem_view)
    monkeypatch.setattr(ui_helpers, "create_problems_overview_embed", create_overview_embed)

    await send_daily_challenge(bot=bot, channel_id=123, daily_source="sheep", guild_locale="zh-TW")

    create_problem_embed.assert_awaited_once()
    create_problem_view.assert_awaited_once()
    create_overview_embed.assert_not_called()
    channel.send.assert_awaited_once_with(content=None, embed=problem_embed, view=problem_view)


@pytest.mark.asyncio
async def test_source_delivery_preserves_role_mention(monkeypatch):
    problem = _problem("1A", "A")
    daily = {"date": "2026-06-09", "source": "sheep", "problems": [problem]}
    bot, channel = _bot_with_daily(daily)
    role = SimpleNamespace(mention="<@&456>")
    channel.guild.get_role.return_value = role
    monkeypatch.setattr(ui_helpers, "create_problem_embed", AsyncMock(return_value=discord.Embed(title="A")))
    monkeypatch.setattr(ui_helpers, "create_problem_view", AsyncMock(return_value=MagicMock()))

    await send_daily_challenge(
        bot=bot,
        channel_id=123,
        role_id=456,
        daily_source="sheep",
        guild_locale="zh-TW",
    )

    assert channel.send.await_args.kwargs["content"] == "<@&456>"


@pytest.mark.asyncio
async def test_scheduled_source_delivery_propagates_not_found():
    bot, _ = _bot_with_daily({})
    bot.api.get_daily.side_effect = ApiDailyNotFoundError("0x3f")

    with pytest.raises(ApiDailyNotFoundError, match="0x3f"):
        await send_daily_challenge(bot=bot, channel_id=123, daily_source="0x3f", guild_locale="zh-TW")


@pytest.mark.asyncio
async def test_api_client_get_daily_source_leetcode_normalizes_v04_flat_payload():
    client = OjApiClient("https://example.test/api/v1")
    client._request = AsyncMock(return_value={"date": "2026-06-09", "domain": "com", "id": "1", "title": "Two Sum"})

    normalized = await client.get_daily(source="leetcode.com")

    assert normalized == {
        "date": "2026-06-09",
        "source": "leetcode.com",
        "problems": [{"id": "1", "title": "Two Sum", "source": "leetcode"}],
    }


@pytest.mark.asyncio
async def test_shared_inflight_404_semantics_match_for_manual_and_scheduled():
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()

    async def get_daily(*_args, **_kwargs):
        started.set()
        await release.wait()
        raise ApiDailyNotFoundError("sheep", "2026-06-07")

    bot, _ = _bot_with_daily({})
    bot.api.get_daily = AsyncMock(side_effect=get_daily)
    bot.api.get_daily_by_source = AsyncMock(return_value=None)

    scheduled_task = asyncio.create_task(
        send_daily_challenge(bot=bot, channel_id=123, date_str="2026-06-07", daily_source="sheep")
    )
    await started.wait()
    manual_task = asyncio.create_task(get_daily_payload(bot, source="sheep", date_str="2026-06-07"))
    release.set()

    manual_result = await manual_task
    assert manual_result is None
    with pytest.raises(ApiDailyNotFoundError):
        await scheduled_task


@pytest.mark.asyncio
async def test_leetcode_source_push_preserves_history_lookup(monkeypatch):
    today_problem = {
        "id": "1",
        "source": "leetcode",
        "slug": "two-sum",
        "title": "Two Sum",
        "difficulty": "Easy",
        "link": "https://leetcode.com/problems/two-sum/",
    }
    history_problem = {
        "id": "2",
        "source": "leetcode",
        "slug": "add-two-numbers",
        "title": "Add Two Numbers",
        "difficulty": "Medium",
        "link": "https://leetcode.com/problems/add-two-numbers/",
        "date": "2025-06-09",
    }

    async def get_daily(*args, source=None, **_kwargs):
        if source == "leetcode.com":
            return {"date": "2026-06-09", "source": "leetcode.com", "problems": [today_problem]}
        return {"date": args[1], "source": "leetcode.com", "problems": [history_problem]}

    bot, channel = _bot_with_daily({})
    bot.api.get_daily = AsyncMock(side_effect=get_daily)
    monkeypatch.setattr(ui_helpers, "generate_history_dates", lambda _anchor: ["2025-06-09"])
    embed_spy = AsyncMock(return_value=discord.Embed(title="Two Sum"))
    monkeypatch.setattr(ui_helpers, "create_problem_embed", embed_spy)
    monkeypatch.setattr(ui_helpers, "create_problem_view", AsyncMock(return_value=MagicMock()))

    await send_daily_challenge(bot=bot, channel_id=123, daily_source="leetcode.com", guild_locale="zh-TW")

    assert embed_spy.await_args.kwargs["history_problems"] == [history_problem]
    assert embed_spy.await_args.kwargs["footer_text"] is None
    channel.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("locale", ["zh-TW", "en-US", "zh-CN"])
async def test_single_problem_additional_source_push_uses_localized_daily_footer(locale):
    problem = _problem("1A", "A")
    daily = {"date": "2026-06-09", "source": "sheep", "problems": [problem]}
    bot, channel = _bot_with_daily(daily)
    bot.i18n = I18nService(locales_dir=Path(__file__).resolve().parents[1] / "src" / "bot" / "i18n" / "locales")

    await send_daily_challenge(bot=bot, channel_id=123, daily_source="sheep", guild_locale=locale)

    embed = channel.send.await_args.kwargs["embed"]
    footer = embed.footer.text
    assert "Sheep" in footer
    assert "2026-06-09" in footer
    assert "{source_label}" not in footer
    assert "{date}" not in footer


@pytest.mark.asyncio
async def test_send_daily_challenge_aborts_when_push_removed_before_discord_send():
    problem = _problem("1A", "A")
    daily = {"date": "2026-06-09", "source": "sheep", "problems": [problem]}
    bot, channel = _bot_with_daily(daily)
    channel.guild = SimpleNamespace(id=999, get_role=MagicMock(return_value=None))
    bot.db = SimpleNamespace(get_daily_push=MagicMock(return_value=None))

    result = await send_daily_challenge(bot=bot, channel_id=123, daily_source="sheep", guild_locale="zh-TW")

    assert result is None
    bot.db.get_daily_push.assert_called_once_with(999, "sheep")
    channel.send.assert_not_awaited()
