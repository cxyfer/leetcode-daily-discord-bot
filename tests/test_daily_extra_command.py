from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from bot.api_client import (
    ApiError,
    ApiIngestionRequiredError,
    ApiNetworkError,
    ApiProcessingError,
    ApiRateLimitError,
)
from bot.cogs import slash_commands_cog as slash_commands_module
from bot.cogs.interaction_handler_cog import InteractionHandlerCog
from bot.cogs.slash_commands_cog import SlashCommandsCog
from bot.i18n import I18nService
from bot.i18n.translator import BotTranslator
from bot.utils.ui_constants import MAX_EMBED_LENGTH, MAX_FIELD_LENGTH, MAX_PROBLEMS_PER_OVERVIEW
from bot.utils.ui_helpers import is_embed_within_limits

_LOCALES_DIR = Path(__file__).resolve().parent.parent / "src" / "bot" / "i18n" / "locales"


def _make_interaction(*, locale: discord.Locale = discord.Locale.american_english) -> AsyncMock:
    interaction = AsyncMock(spec=discord.Interaction)
    interaction.response = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = AsyncMock()
    interaction.followup.send = AsyncMock()
    user = MagicMock()
    user.id = 123456789
    user.name = "tester"
    user.display_name = "tester"
    user.display_avatar = MagicMock(url="https://example.com/avatar.png")
    interaction.user = user
    interaction.guild = MagicMock()
    interaction.guild.id = 987654321
    interaction.guild_locale = None
    interaction.locale = locale
    return interaction


def _make_bot(locale: str = "en-US") -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.api = AsyncMock()
    bot.llm = MagicMock()
    bot.llm_pro = MagicMock()
    bot.config = MagicMock()
    bot.config.default_locale = locale
    i18n = I18nService(default_locale=locale, locales_dir=_LOCALES_DIR)
    bot.i18n = i18n
    return bot


def _make_cf_problem(
    problem_id: str = "1985D",
    *,
    source: str | None = "codeforces",
    title: str = "Manhattan Circle",
    rating: int = 1000,
) -> dict:
    problem = {
        "id": problem_id,
        "slug": problem_id,
        "title": title,
        "difficulty": None,
        "rating": rating,
        "tags": ["math", "implementation"],
        "link": f"https://codeforces.com/problemset/problem/{problem_id[:-1]}/{problem_id[-1]}",
    }
    if source is not None:
        problem["source"] = source
    return problem


def test_daily_extra_command_registration_and_choices():
    bot = _make_bot()
    cog = SlashCommandsCog(bot)
    cmd = cog.daily_extra_command

    assert cmd.name == "daily_extra"
    params = {p.name: p for p in cmd.parameters}
    assert set(params) == {"source", "date", "public"}
    assert params["source"].required is True
    assert [c.value for c in params["source"].choices] == ["sheep", "0x3f"]
    assert params["date"].required is False
    assert params["date"].default is None
    assert params["public"].required is False
    assert params["public"].default is False


@pytest.mark.asyncio
async def test_daily_extra_single_problem_renders_full_card():
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-02",
        "source": "sheep",
        "problems": [_make_cf_problem("1985D", title="Manhattan Circle")],
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction(locale=discord.Locale.american_english)

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date="2026-06-02", public=False)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    bot.api.get_daily_by_source.assert_awaited_once_with("sheep", "2026-06-02")
    bot.api.get_daily.assert_not_awaited()

    interaction.followup.send.assert_awaited_once()
    kwargs = interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    embed = kwargs["embed"]
    view = kwargs["view"]
    assert "1985D: Manhattan Circle" in embed.title
    assert "Sheep" in embed.footer.text
    assert "2026-06-02" in embed.footer.text
    assert [item.custom_id for item in view.children] == [
        "problem|codeforces|1985D|desc",
        "problem|codeforces|1985D|translate",
        "problem|codeforces|1985D|inspire",
        "problem|codeforces|1985D|similar",
    ]


@pytest.mark.asyncio
async def test_daily_extra_multiple_problems_renders_ordered_overview_and_buttons():
    bot = _make_bot("en-US")
    ordered_problems = [
        _make_cf_problem("1985A", title="Creating Words", rating=800),
        _make_cf_problem("1985C", title="Good Prefixes", rating=1000),
        _make_cf_problem("1985B", title="Maximum Multiple Sum", rating=900),
        _make_cf_problem("1985D", title="Manhattan Circle", rating=1100),
    ]
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-03",
        "source": "0x3f",
        "problems": ordered_problems,
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction(locale=discord.Locale.american_english)

    await cog.daily_extra_command.callback(cog, interaction, source="0x3f", date=None, public=True)

    interaction.response.defer.assert_awaited_once_with(ephemeral=False)
    bot.api.get_daily_by_source.assert_awaited_once_with("0x3f", None)
    bot.api.get_daily.assert_not_awaited()

    kwargs = interaction.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is False
    embed = kwargs["embed"]
    view = kwargs["view"]

    assert "0x3f" in embed.title
    assert "2026-06-03" in embed.title
    assert "0x3f" in embed.footer.text
    assert "2026-06-03" in embed.footer.text

    problems_field_value = embed.fields[0].value
    positions = [problems_field_value.index(pid) for pid in ("1985A", "1985C", "1985B", "1985D")]
    assert positions == sorted(positions)

    assert [item.custom_id for item in view.children] == [
        "problem|codeforces|1985A|view",
        "problem|codeforces|1985C|view",
        "problem|codeforces|1985B|view",
        "problem|codeforces|1985D|view",
    ]


@pytest.mark.asyncio
async def test_daily_extra_exact_25_problems_boundary():
    bot = _make_bot("en-US")
    problems = [
        _make_cf_problem(f"2000{chr(65 + (i % 26))}{i}", title=f"P{i}") for i in range(MAX_PROBLEMS_PER_OVERVIEW)
    ]
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-04",
        "source": "sheep",
        "problems": problems,
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date="2026-06-04", public=False)

    kwargs = interaction.followup.send.await_args.kwargs
    embed = kwargs["embed"]
    view = kwargs["view"]
    assert is_embed_within_limits(embed) is True
    assert len(view.children) == 25
    assert [btn.row for btn in view.children] == [i // 5 for i in range(25)]
    assert max(btn.row for btn in view.children) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problems", "expected_snippet"),
    [
        ([], "no problems"),
        ([_make_cf_problem(f"2000A{i}", title=f"P{i}") for i in range(26)], "exceeding Discord's 25-button"),
    ],
)
async def test_daily_extra_rejects_empty_or_over_25_problems_all_or_nothing(problems, expected_snippet):
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-05",
        "source": "sheep",
        "problems": problems,
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date="2026-06-05", public=False)

    interaction.followup.send.assert_awaited_once()
    args, kwargs = interaction.followup.send.await_args
    assert expected_snippet in args[0]
    assert kwargs["ephemeral"] is True
    assert "embed" not in kwargs
    assert "view" not in kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_problem",
    [
        _make_cf_problem("1985A", source=None),
        _make_cf_problem("1985A", source=""),
        {"source": "codeforces", "title": "Missing ID", "link": "https://example.com"},
        _make_cf_problem("1985A", source="code|forces"),
        _make_cf_problem("1985|A"),
        _make_cf_problem("A" * 81),
        _make_cf_problem("A" * 80),  # "problem|codeforces|" (19) + 80 + "|translate" (10) = 109 > 100
    ],
)
async def test_daily_extra_rejects_missing_or_unsafe_routing_without_leetcode_fallback(bad_problem):
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-05",
        "source": "0x3f",
        "problems": [_make_cf_problem("1985B"), bad_problem],
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="0x3f", date="2026-06-05", public=False)

    interaction.followup.send.assert_awaited_once()
    args, kwargs = interaction.followup.send.await_args
    assert "missing or invalid for Discord buttons" in args[0]
    assert kwargs["ephemeral"] is True
    assert "embed" not in kwargs
    assert "view" not in kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_problem",
    [
        _make_cf_problem("1985A", source=None),
        _make_cf_problem("1985|A"),
        _make_cf_problem("A" * 80),
    ],
)
async def test_daily_extra_rejects_unsafe_single_problem_routing(bad_problem):
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-05",
        "source": "sheep",
        "problems": [bad_problem],
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date="2026-06-05", public=False)

    args, kwargs = interaction.followup.send.await_args
    assert "missing or invalid for Discord buttons" in args[0]
    assert "embed" not in kwargs
    assert "view" not in kwargs


@pytest.mark.asyncio
async def test_daily_extra_rejects_oversized_overview_embed():
    bot = _make_bot("en-US")
    long_title = "Very Long Problem Title " * 12
    problems = [_make_cf_problem(f"1985{chr(65 + i)}", title=long_title) for i in range(25)]
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-05",
        "source": "0x3f",
        "problems": problems,
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="0x3f", date="2026-06-05", public=False)

    interaction.followup.send.assert_awaited_once()
    args, kwargs = interaction.followup.send.await_args
    assert "exceeds Discord embed length limits" in args[0]
    assert "embed" not in kwargs
    assert "view" not in kwargs


@pytest.mark.asyncio
async def test_daily_extra_rejects_oversized_single_problem_embed(monkeypatch):
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-05",
        "source": "sheep",
        "problems": [_make_cf_problem("1985D")],
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    oversized = discord.Embed(title="Huge")
    for i in range(6):
        oversized.add_field(name=f"F{i}", value="x" * MAX_FIELD_LENGTH)
    assert len(oversized) > MAX_EMBED_LENGTH

    monkeypatch.setattr(slash_commands_module, "create_problem_embed", AsyncMock(return_value=oversized))

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date="2026-06-05", public=False)

    args, kwargs = interaction.followup.send.await_args
    assert "exceeds Discord embed length limits" in args[0]
    assert "embed" not in kwargs
    assert "view" not in kwargs


@pytest.mark.asyncio
async def test_daily_extra_rejects_single_problem_with_overlong_title():
    bot = _make_bot("en-US")
    problem = _make_cf_problem("1985D", title="T" * 260)
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-05",
        "source": "sheep",
        "problems": [problem],
    }
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date="2026-06-05", public=False)

    interaction.followup.send.assert_awaited_once()
    args, kwargs = interaction.followup.send.await_args
    assert "exceeds Discord embed length limits" in args[0]
    assert kwargs["ephemeral"] is True
    assert "embed" not in kwargs
    assert "view" not in kwargs


@pytest.mark.asyncio
async def test_daily_extra_public_overview_button_detail_is_ephemeral_and_does_not_edit_original():
    bot = _make_bot("en-US")
    problems = [_make_cf_problem("1985A", title="Word"), _make_cf_problem("1985D", title="Circle")]
    bot.api.get_daily_by_source.return_value = {
        "date": "2026-06-02",
        "source": "sheep",
        "problems": problems,
    }
    bot.api.get_problem.return_value = _make_cf_problem("1985D", title="Circle")

    slash_cog = SlashCommandsCog(bot)
    overview_interaction = _make_interaction(locale=discord.Locale.american_english)
    await slash_cog.daily_extra_command.callback(
        slash_cog, overview_interaction, source="sheep", date="2026-06-02", public=True
    )

    overview_kwargs = overview_interaction.followup.send.await_args.kwargs
    assert overview_kwargs["ephemeral"] is False
    detail_custom_id = overview_kwargs["view"].children[1].custom_id
    assert detail_custom_id == "problem|codeforces|1985D|view"

    handler_cog = InteractionHandlerCog(bot)
    click_interaction = _make_interaction(locale=discord.Locale.american_english)
    click_interaction.type = discord.InteractionType.component
    click_interaction.data = {"custom_id": detail_custom_id}

    await handler_cog.on_interaction(click_interaction)

    bot.api.get_problem.assert_awaited_once_with("codeforces", "1985D")
    click_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    click_interaction.response.edit_message.assert_not_awaited()
    click_interaction.edit_original_response.assert_not_awaited()
    click_kwargs = click_interaction.followup.send.await_args.kwargs
    assert click_kwargs["ephemeral"] is True
    assert "1985D: Circle" in click_kwargs["embed"].title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("date_arg", "expected_fragments"),
    [
        ("2026-06-06", ("Sheep", "2026-06-06")),
        (None, ("0x3f", "today")),
    ],
)
async def test_daily_extra_404_references_source_and_date_context(date_arg, expected_fragments):
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.return_value = None
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()
    source = "sheep" if date_arg else "0x3f"

    await cog.daily_extra_command.callback(cog, interaction, source=source, date=date_arg, public=False)

    args, kwargs = interaction.followup.send.await_args
    for fragment in expected_fragments:
        assert fragment in args[0]
    assert kwargs["ephemeral"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_key"),
    [
        (ApiProcessingError("fetching"), "errors.api.processing"),
        (ApiIngestionRequiredError("missing token"), "errors.api.ingestion_required"),
        (ApiNetworkError("timeout"), "errors.api.network"),
        (ApiRateLimitError("429"), "errors.api.rate_limit"),
        (ApiError(500, "boom"), "errors.api.generic"),
    ],
)
async def test_daily_extra_error_mapping(exc, expected_key):
    bot = _make_bot("en-US")
    bot.api.get_daily_by_source.side_effect = exc
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction(locale=discord.Locale.american_english)

    await cog.daily_extra_command.callback(cog, interaction, source="0x3f", date="2026-06-02", public=True)

    args, kwargs = interaction.followup.send.await_args
    assert args[0] == bot.i18n.t(expected_key, "en-US")
    assert kwargs["ephemeral"] is True or kwargs["ephemeral"] is False
    assert kwargs["ephemeral"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_date", ["2026/06/02", "2026-6-2", "2026-02-30", "not-a-date", ""])
@pytest.mark.parametrize("public", [False, True])
async def test_daily_extra_invalid_date_rejected_locally_without_api_call(bad_date, public):
    bot = _make_bot("en-US")
    cog = SlashCommandsCog(bot)
    interaction = _make_interaction()

    await cog.daily_extra_command.callback(cog, interaction, source="sheep", date=bad_date, public=public)

    interaction.response.send_message.assert_awaited_once_with(
        bot.i18n.t("errors.validation.date_format", "en-US"),
        ephemeral=not public,
    )
    interaction.response.defer.assert_not_awaited()
    bot.api.get_daily_by_source.assert_not_awaited()


def _flatten_locale_keys(data: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten_locale_keys(value, full_key))
        else:
            flat[full_key] = value
    return flat


@pytest.mark.asyncio
async def test_three_locale_key_parity_and_discord_metadata_limits():
    locales = ("zh-TW", "en-US", "zh-CN")
    raw = {loc: json.loads((_LOCALES_DIR / f"{loc}.json").read_text(encoding="utf-8")) for loc in locales}
    flattened = {loc: _flatten_locale_keys(raw[loc]) for loc in locales}

    base_keys = set(flattened["zh-TW"])
    for loc in locales:
        assert set(flattened[loc]) == base_keys, f"Key mismatch for {loc}"

    for loc in locales:
        flat = flattened[loc]
        assert flat["errors.api.ingestion_required"] != flat["errors.api.processing"]
        for key, value in flat.items():
            assert isinstance(value, str) and value.strip(), f"Empty value for {loc}:{key}"
            if key.startswith("commands.daily_extra."):
                assert 1 <= len(value) <= 100, f"Command metadata too long for {loc}:{key}"
            elif key.startswith("daily_extra.") or key == "errors.api.ingestion_required":
                assert len(value) <= 2000, f"Message exceeds Discord limit for {loc}:{key}"

    i18n = I18nService(locales_dir=_LOCALES_DIR)
    translator = BotTranslator(i18n)
    ctx = MagicMock(spec=app_commands.TranslationContext)
    for discord_loc in (discord.Locale.taiwan_chinese, discord.Locale.american_english, discord.Locale.chinese):
        for key in ("daily_extra.description", "daily_extra.source", "daily_extra.date", "daily_extra.public"):
            translated = await translator.translate(app_commands.locale_str(key), discord_loc, ctx)
            assert translated and 1 <= len(translated) <= 100
