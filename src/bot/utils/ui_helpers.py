"""UI Helper Functions for Discord Bot

統一的 Discord UI 創建函數，包含所有 embed 和 view 的創建邏輯
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import discord
import pytz

from bot.api_client import (
    ApiDailyNotFoundError,
    ApiError,
    ApiIngestionRequiredError,
    ApiNetworkError,
    ApiProcessingError,
    ApiRateLimitError,
    OjApiClient,
)
from bot.i18n import I18nService
from bot.leetcode import generate_history_dates

from .config import DEFAULT_POST_TIME, DEFAULT_TIMEZONE
from .daily_sources import DAILY_PUSH_SOURCE_LABELS
from .database import SettingsDatabaseManager
from .ui_constants import (
    BUTTON_EMOJIS,
    DEFAULT_COLOR,
    DIFFICULTY_COLORS,
    DIFFICULTY_EMOJIS,
    DOMAIN_MAPPING,
    FIELD_EMOJIS,
    GEMINI_LOGO_URL,
    INSPIRATION_COLOR,
    LEETCODE_LOGO_URL,
    LUOGU_DIFFICULTY_COLORS,
    LUOGU_DIFFICULTY_EMOJIS,
    MAX_BUTTON_CUSTOM_ID_LENGTH,
    MAX_BUTTON_LABEL_LENGTH,
    MAX_DAILY_SIMILAR_FIELD_LENGTH,
    MAX_EMBED_LENGTH,
    MAX_FIELD_LENGTH,
    MAX_PROBLEMS_PER_OVERVIEW,
    MAX_SIMILAR_RESULT_DETAIL_BUTTONS,
    NON_DIFFICULTY_EMOJI,
    PROBLEMS_PER_FIELD,
    SOURCE_LABELS,
    SOURCE_LOGOS,
)

# Module-level logger
logger = logging.getLogger("ui")


def get_source_label(source: str | None) -> str:
    if not source:
        return "Unknown"
    return SOURCE_LABELS.get(source, source.replace("_", " ").title())


def get_source_logo_url(source: str | None) -> str | None:
    return SOURCE_LOGOS.get(source) if source else None


def _get_locale(bot: Any, interaction: discord.Interaction | None = None) -> str:
    """Resolve locale for the current context."""
    if not hasattr(bot, "i18n"):
        return "zh-TW"
    i18n: I18nService = bot.i18n
    guild_id = interaction.guild.id if interaction and interaction.guild else None
    guild_locale = str(interaction.guild_locale) if interaction and interaction.guild_locale else None
    interaction_locale = str(interaction.locale) if interaction else None
    config_default = getattr(bot.config, "default_locale", None) if hasattr(bot, "config") else None
    return i18n.resolve_locale(
        guild_id=guild_id,
        guild_locale=guild_locale,
        interaction_locale=interaction_locale,
        config_default=config_default,
    )


async def send_api_error(
    interaction: discord.Interaction,
    error_kind: str,
    bot: Any,
    *,
    ephemeral: bool = True,
) -> None:
    """Send a localized API error message.

    Args:
        interaction: The Discord interaction
        error_kind: One of 'processing', 'ingestion_required', 'network', 'rate_limit', 'generic'
        bot: Bot instance with i18n service
        ephemeral: Whether the message should be ephemeral
    """
    locale = _get_locale(bot, interaction)
    i18n: I18nService = bot.i18n
    msg = i18n.t(f"errors.api.{error_kind}", locale)
    try:
        await interaction.followup.send(msg, ephemeral=ephemeral)
    except Exception:
        logger.debug("Failed to send API error message for kind=%s", error_kind, exc_info=True)


def get_user_color(user: discord.User) -> int:
    """根據使用者頭像URL產生顏色"""
    # 取得使用者頭像URL的hash值
    avatar_id = re.match(
        r"https://cdn\.discordapp\.com/avatars/\d+/(.*)\.png\?size=\d+",
        str(user.display_avatar.url),
    )
    if avatar_id:
        avatar_id = avatar_id.group(1)
    else:
        avatar_id = str(user.id)

    hash_value = hashlib.md5(avatar_id.encode()).hexdigest()
    # 取前6位作為顏色代碼
    color_hex = hash_value[:6]
    return int(color_hex, 16)


def get_difficulty_color(difficulty: str, source: str = "leetcode") -> int:
    """獲取難度對應的顏色"""
    if source == "luogu":
        normalized = difficulty.replace("\u2212", "-")
        return LUOGU_DIFFICULTY_COLORS.get(normalized, DEFAULT_COLOR)
    return DIFFICULTY_COLORS.get(difficulty, DEFAULT_COLOR)


def get_difficulty_emoji(difficulty: str) -> str:
    """獲取難度對應的表情符號"""
    return DIFFICULTY_EMOJIS.get(difficulty, NON_DIFFICULTY_EMOJI)


def get_source_difficulty_emoji(source: str, difficulty: str | None) -> str:
    """依題庫來源和難度取得對應表情符號"""
    if not difficulty:
        return NON_DIFFICULTY_EMOJI
    if source == "leetcode":
        return DIFFICULTY_EMOJIS.get(difficulty, NON_DIFFICULTY_EMOJI)
    if source == "luogu":
        normalized = difficulty.replace("\u2212", "-")
        return LUOGU_DIFFICULTY_EMOJIS.get(normalized, NON_DIFFICULTY_EMOJI)
    return NON_DIFFICULTY_EMOJI


def get_problem_emoji(problem_info: Dict[str, Any]) -> str:
    """依題目來源選擇對應表情符號"""
    source = problem_info.get("source", "leetcode")
    difficulty = problem_info.get("difficulty")
    return get_source_difficulty_emoji(source, difficulty)


def _normalize_similar_result_segment(value: Any, fallback: str) -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    return text or fallback


def _format_similarity(value: Any) -> str:
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "?"


def _format_problem_rating(value: Any) -> str | None:
    try:
        rating = round(float(value))
    except (TypeError, ValueError):
        return None
    return str(int(rating)) if rating > 0 else None


def _build_daily_similar_question_line(question: Dict[str, Any]) -> str | None:
    if not isinstance(question, dict):
        return None

    title = _normalize_similar_result_segment(question.get("title"), "")
    problem_id = _normalize_similar_result_segment(question.get("id"), "")
    difficulty = question.get("difficulty", "")
    emoji = get_difficulty_emoji(difficulty)

    if problem_id and title:
        display_text = f"{problem_id}. {title}"
    else:
        display_text = problem_id or title

    if not display_text:
        return None

    link = question.get("link")
    if not link:
        slug = question.get("titleSlug") or question.get("slug", "")
        if slug:
            link = f"https://leetcode.com/problems/{slug}/"

    line_text = f"[{display_text}]({link})" if link else display_text
    rating = _format_problem_rating(question.get("rating"))
    if rating:
        line_text += f" *{rating}*"

    return f"- {emoji} {line_text}"


def _join_lines_with_ellipsis(lines: List[str], *, max_length: int) -> tuple[str, int, bool]:
    if not lines:
        return "", 0, False

    rendered_lines: List[str] = []
    current_length = 0
    for line in lines:
        needed_length = len(line) + (1 if rendered_lines else 0)
        if current_length + needed_length <= max_length:
            rendered_lines.append(line)
            current_length += needed_length
            continue

        if not rendered_lines:
            return line[: max_length - 3] + "...", 1, True

        ellipsis_suffix = "\n..."
        joined = "\n".join(rendered_lines)
        if current_length + len(ellipsis_suffix) <= max_length:
            return joined + ellipsis_suffix, len(rendered_lines), True
        return joined[: max_length - 3] + "...", len(rendered_lines), True

    return "\n".join(rendered_lines), len(rendered_lines), False


def _build_similar_result_line(
    index: int, result_item: Dict[str, Any], *, locale: str = "zh-TW", bot: Any = None
) -> str:
    i18n = bot.i18n if bot else None
    unknown_source = i18n.t("ui.embed.source_label", locale) if i18n else "unknown"
    source = _normalize_similar_result_segment(result_item.get("source"), unknown_source)
    source_label = get_source_label(source)
    problem_id = _normalize_similar_result_segment(result_item.get("id"), "?")
    title = _normalize_similar_result_segment(result_item.get("title"), "")
    emoji = get_source_difficulty_emoji(source, result_item.get("difficulty"))
    separator = ". " if source == "leetcode" else ": "
    problem_text = f"{problem_id}{separator}{title}"
    link = result_item.get("link")
    if link:
        problem_text = f"[{problem_text}]({link})"
    return f"{index}. {emoji} {problem_text} [{source_label}] · {_format_similarity(result_item.get('similarity'))}"


def _build_similar_results_embed(
    result: Dict[str, Any],
    *,
    base_source: str | None = None,
    base_id: str | None = None,
    bot: Any = None,
    locale: str = "zh-TW",
) -> tuple[discord.Embed, bool]:
    i18n = bot.i18n if bot else None
    title = i18n.t("ui.embed.similar_title", locale) if i18n else "Similar Problems"
    embed = discord.Embed(title=title, color=0x3498DB)

    if result.get("rewritten_query"):
        field_name = i18n.t("ui.embed.rewritten_search", locale) if i18n else "Rewritten Search"
        embed.add_field(name=field_name, value=result["rewritten_query"], inline=False)
    elif base_source and base_id:
        field_name = i18n.t("ui.embed.base_problem", locale) if i18n else "Base Problem"
        embed.add_field(name=field_name, value=f"{base_source}:{base_id}", inline=False)

    lines = [
        _build_similar_result_line(index, item, locale=locale, bot=bot)
        for index, item in enumerate(result.get("results") or [], 1)
    ]
    was_truncated = False

    for i in range(0, len(lines), PROBLEMS_PER_FIELD):
        chunk = lines[i : i + PROBLEMS_PER_FIELD]
        value = "\n".join(chunk)
        if len(value) > MAX_FIELD_LENGTH:
            value = value[: MAX_FIELD_LENGTH - 3] + "..."
            was_truncated = True
        results_label = i18n.t("ui.embed.results", locale) if i18n else "Results"
        problems_emoji = FIELD_EMOJIS["problems"]
        if i == 0:
            field_name = f"{problems_emoji} {results_label}"
        else:
            field_name = f"{problems_emoji} {results_label} (cont.)"
        embed.add_field(name=field_name, value=value, inline=False)

    footer_text = i18n.t("ui.embed.similar_footer", locale) if i18n else "🔍 Similar Problems"
    embed.set_footer(text=footer_text)

    return embed, was_truncated


def create_similar_results_embed(
    result: Dict[str, Any],
    *,
    base_source: str | None = None,
    base_id: str | None = None,
    bot: Any = None,
    locale: str = "zh-TW",
) -> discord.Embed:
    """建立相似題目搜尋結果 embed"""
    embed, _ = _build_similar_results_embed(result, base_source=base_source, base_id=base_id, bot=bot, locale=locale)
    return embed


def _is_safe_problem_button_segment(value: Any, *, max_length: int | None = None) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text or "|" in text:
        return False
    if max_length is not None and len(text) > max_length:
        return False
    return True


# Custom ID formats
PROBLEM_CUSTOM_ID_FMT = "problem|{source}|{pid}|{action}"
PROBLEM_DETAIL_ACTIONS = ("view", "desc", "translate", "inspire", "similar")


def _normalize_problem_button_segments(source: Any, problem_id: Any) -> tuple[str, str]:
    return str(source).strip(), str(problem_id).strip()


def _build_problem_custom_id(source: Any, problem_id: Any, action: str) -> str:
    """Safe builder that normalizes segments and formats the custom_id."""
    normalized_source, normalized_problem_id = _normalize_problem_button_segments(source, problem_id)
    return PROBLEM_CUSTOM_ID_FMT.format(source=normalized_source, pid=normalized_problem_id, action=action)


def is_embed_within_limits(embed: discord.Embed) -> bool:
    """Check whether an embed fits within Discord total and per-element length limits."""
    footer_text = (embed.footer.text if embed.footer else None) or ""
    author_name = (embed.author.name if embed.author else None) or ""
    return (
        len(embed) <= MAX_EMBED_LENGTH
        and len(embed.title or "") <= 256
        and len(embed.description or "") <= 4096
        and len(embed.fields) <= 25
        and len(footer_text) <= 2048
        and len(author_name) <= 256
        and all(len(field.name or "") <= 256 and len(field.value or "") <= MAX_FIELD_LENGTH for field in embed.fields)
    )


def _can_create_problem_detail_view(
    problems: List[Dict[str, Any]],
    *,
    max_items: int,
    was_truncated: bool = False,
    default_source: str | None = None,
) -> bool:
    if was_truncated or not isinstance(problems, (list, tuple)) or not (1 <= len(problems) <= max_items):
        return False

    for item in problems:
        if not isinstance(item, dict):
            return False
        source = item.get("source", default_source) if default_source is not None else item.get("source")
        problem_id = item.get("id")
        if not (
            _is_safe_problem_button_segment(source)
            and _is_safe_problem_button_segment(problem_id, max_length=MAX_BUTTON_LABEL_LENGTH)
            and all(
                len(_build_problem_custom_id(source, problem_id, action)) <= MAX_BUTTON_CUSTOM_ID_LENGTH
                for action in PROBLEM_DETAIL_ACTIONS
            )
        ):
            return False
    return True


def _can_create_similar_result_view(results: List[Dict[str, Any]], *, was_truncated: bool) -> bool:
    return _can_create_problem_detail_view(
        results,
        max_items=MAX_SIMILAR_RESULT_DETAIL_BUTTONS,
        was_truncated=was_truncated,
    )


def _create_similar_results_view(results: List[Dict[str, Any]]) -> discord.ui.View:
    view = discord.ui.View()
    for index, item in enumerate(results):
        # Normalize once for label, emoji, and custom_id
        source, pid = _normalize_problem_button_segments(item["source"], item["id"])
        emoji = get_source_difficulty_emoji(source, item.get("difficulty"))
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label=pid,
                emoji=emoji,
                custom_id=PROBLEM_CUSTOM_ID_FMT.format(source=source, pid=pid, action="view"),
                row=index // 5,
            )
        )
    return view


def create_similar_results_message(
    result: Dict[str, Any],
    *,
    base_source: str | None = None,
    base_id: str | None = None,
    bot: Any = None,
    locale: str = "zh-TW",
) -> tuple[discord.Embed, discord.ui.View | None]:
    embed, was_truncated = _build_similar_results_embed(
        result, base_source=base_source, base_id=base_id, bot=bot, locale=locale
    )
    results = result.get("results") or []
    view = (
        _create_similar_results_view(results)
        if _can_create_similar_result_view(results, was_truncated=was_truncated)
        else None
    )
    return embed, view


async def create_problem_embed(
    problem_info: Dict[str, Any],
    bot: Any,
    domain: str = "com",
    is_daily: bool = False,
    date_str: Optional[str] = None,
    user: Optional[discord.User] = None,
    title: Optional[str] = None,
    message: Optional[str] = None,
    history_problems: Optional[List[Dict[str, Any]]] = None,
    locale: str = "zh-TW",
    footer_text: Optional[str] = None,
) -> discord.Embed:
    """Create an embed for a LeetCode problem"""
    i18n = bot.i18n
    source = problem_info.get("source", "leetcode")
    if source != "leetcode":
        source_label = get_source_label(source)
        difficulty = problem_info.get("difficulty")
        title_emoji = get_source_difficulty_emoji(source, difficulty) if source == "luogu" else FIELD_EMOJIS["link"]
        embed_color = get_difficulty_color(difficulty, source) if difficulty else DEFAULT_COLOR
        embed = discord.Embed(
            title=f"{title_emoji} {problem_info['id']}: {problem_info['title']}",
            color=embed_color,
            url=problem_info.get("link"),
        )
        if (title or message) and user:
            embed.set_author(name=f"{user.display_name}", icon_url=user.display_avatar.url)
        if message:
            embed.description = message
        embed.add_field(name=i18n.t("ui.embed.source", locale), value=source_label, inline=False)
        if problem_info.get("difficulty"):
            embed.add_field(
                name=f"{FIELD_EMOJIS['difficulty']} {i18n.t('ui.embed.difficulty', locale)}",
                value=f"**{problem_info['difficulty']}**",
                inline=True,
            )
        if problem_info.get("rating") and round(problem_info["rating"]) > 0:
            embed.add_field(
                name=f"{FIELD_EMOJIS['rating']} {i18n.t('ui.embed.rating', locale)}",
                value=f"**{round(problem_info['rating'])}**",
                inline=True,
            )
        if problem_info.get("tags"):
            tags = problem_info["tags"]
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except (json.JSONDecodeError, TypeError):
                    tags = [tags] if tags else []
            if tags:
                tags_str = ", ".join([f"||`{tag}`||" for tag in tags])
                embed.add_field(
                    name=f"{FIELD_EMOJIS['tags']} {i18n.t('ui.embed.tags', locale)}",
                    value=tags_str,
                    inline=False,
                )
        footer_icon_url = get_source_logo_url(source)
        resolved_footer_text = footer_text or f"📖 {source_label} Problem"
        if footer_icon_url:
            embed.set_footer(text=resolved_footer_text, icon_url=footer_icon_url)
        else:
            embed.set_footer(text=resolved_footer_text)
        return embed

    embed_color = get_difficulty_color(problem_info["difficulty"])

    embed = discord.Embed(
        title=f"{FIELD_EMOJIS['link']} {problem_info['id']}. {problem_info['title']}",
        color=embed_color,
        url=problem_info["link"],
    )

    if (title or message) and user:
        embed.set_author(name=f"{user.display_name}", icon_url=user.display_avatar.url)

    domain_info = DOMAIN_MAPPING[domain]
    alt_link = problem_info["link"].replace(domain_info["full_name"], domain_info["alt_full_name"])
    embed.description = i18n.t(
        "ui.embed.solve_on",
        locale,
        alt_name=domain_info["alt_name"],
        alt_full_name=domain_info["alt_full_name"],
        link=alt_link,
    )

    if message:
        embed.description += f"\n{message}"

    embed.add_field(
        name=f"{FIELD_EMOJIS['difficulty']} {i18n.t('ui.embed.difficulty', locale)}",
        value=f"**{problem_info['difficulty']}**",
        inline=True,
    )

    if problem_info.get("rating") and round(problem_info["rating"]) > 0:
        embed.add_field(
            name=f"{FIELD_EMOJIS['rating']} {i18n.t('ui.embed.rating', locale)}",
            value=f"**{round(problem_info['rating'])}**",
            inline=True,
        )

    if problem_info.get("ac_rate"):
        embed.add_field(
            name=f"{FIELD_EMOJIS['ac_rate']} {i18n.t('ui.embed.ac_rate', locale)}",
            value=f"**{round(problem_info['ac_rate'], 2)}%**",
            inline=True,
        )

    if problem_info.get("tags"):
        tags_str = ", ".join([f"||`{tag}`||" for tag in problem_info["tags"]])
        embed.add_field(
            name=f"{FIELD_EMOJIS['tags']} {i18n.t('ui.embed.tags', locale)}",
            value=tags_str if tags_str else "N/A",
            inline=False,
        )

    if problem_info.get("similar_questions"):
        similar_q_list = []
        for sq in problem_info["similar_questions"]:
            line = _build_daily_similar_question_line(sq)
            if line:
                similar_q_list.append(line)
        if similar_q_list:
            similar_value, rendered_count, was_truncated = _join_lines_with_ellipsis(
                similar_q_list, max_length=MAX_DAILY_SIMILAR_FIELD_LENGTH
            )
            count_suffix = "+" if was_truncated else ""
            embed.add_field(
                name=i18n.t("ui.embed.similar_questions", locale, count=rendered_count, suffix=count_suffix),
                value=similar_value,
                inline=False,
            )

    if history_problems:
        history_lines = []
        for item in history_problems[:5]:
            date_value = item.get("date", "")
            if not date_value:
                continue
            year = date_value.split("-")[0]
            emoji = get_difficulty_emoji(item.get("difficulty", ""))
            problem_id = item.get("id")
            problem_title = item.get("title")
            if not problem_id or not problem_title:
                continue
            link = item.get("link")
            problem_text = f"[{problem_id}. {problem_title}]({link})" if link else f"{problem_id}. {problem_title}"
            line = f"- [`{year}`] {emoji} {problem_text}"
            rating = item.get("rating")
            if rating is not None and round(rating) > 0:
                line += f" *{int(round(rating))}*"
            history_lines.append(line)
        if history_lines:
            embed.add_field(
                name=f"{FIELD_EMOJIS['history']} {i18n.t('ui.embed.history_problems', locale)}",
                value="\n".join(history_lines),
                inline=False,
            )

    if footer_text:
        embed.set_footer(text=footer_text, icon_url=LEETCODE_LOGO_URL)
    elif is_daily:
        display_date = date_str or problem_info.get("date", "Today")
        embed.set_footer(
            text=i18n.t("ui.embed.daily_footer", locale, date=display_date),
            icon_url=LEETCODE_LOGO_URL,
        )
    else:
        embed.set_footer(text=i18n.t("ui.embed.problem_footer", locale), icon_url=LEETCODE_LOGO_URL)

    return embed


async def create_problem_view(
    problem_info: Dict[str, Any], bot: Any, domain: str = "com", locale: str = "zh-TW"
) -> discord.ui.View:
    """Create a view with buttons for a problem"""
    i18n = bot.i18n
    view = discord.ui.View()
    source = problem_info.get("source", "leetcode")
    pid = problem_info["id"]

    view.add_item(
        discord.ui.Button(
            style=discord.ButtonStyle.primary,
            label=i18n.t("ui.buttons.description", locale),
            emoji=BUTTON_EMOJIS["description"],
            custom_id=_build_problem_custom_id(source, pid, "desc"),
        )
    )

    if bot.llm:
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label=i18n.t("ui.buttons.translate", locale),
                emoji=BUTTON_EMOJIS["translate"],
                custom_id=_build_problem_custom_id(source, pid, "translate"),
            )
        )

    if bot.llm_pro:
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.danger,
                label=i18n.t("ui.buttons.inspire", locale),
                emoji=BUTTON_EMOJIS["inspire"],
                custom_id=_build_problem_custom_id(source, pid, "inspire"),
            )
        )

    view.add_item(
        discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            label=i18n.t("ui.buttons.similar", locale),
            emoji=BUTTON_EMOJIS["similar"],
            custom_id=_build_problem_custom_id(source, pid, "similar"),
        )
    )

    return view


def create_submission_embed(
    submission: Dict[str, Any], page: int, total: int, username: str, bot: Any = None, locale: str = "zh-TW"
) -> discord.Embed:
    """Create an embed for a user submission"""
    i18n = bot.i18n if bot else None
    embed_color = get_difficulty_color(submission["difficulty"])

    embed = discord.Embed(
        title=f"{FIELD_EMOJIS['link']} {submission['id']}. {submission['title']}",
        color=embed_color,
        url=submission["link"],
    )

    embed.add_field(
        name=f"{FIELD_EMOJIS['difficulty']} {i18n.t('ui.embed.difficulty', locale) if i18n else 'Difficulty'}",
        value=f"**{submission['difficulty']}**",
        inline=True,
    )

    if submission.get("rating") and round(submission["rating"]) > 0:
        embed.add_field(
            name=f"{FIELD_EMOJIS['rating']} {i18n.t('ui.embed.rating', locale) if i18n else 'Rating'}",
            value=f"**{round(submission['rating'])}**",
            inline=True,
        )

    if submission.get("ac_rate"):
        embed.add_field(
            name=f"{FIELD_EMOJIS['ac_rate']} {i18n.t('ui.embed.ac_rate', locale) if i18n else 'AC Rate'}",
            value=f"**{round(submission['ac_rate'], 2)}%**",
            inline=True,
        )

    if submission.get("tags"):
        tags_str = ", ".join([f"||`{tag}`||" for tag in submission["tags"]])
        embed.add_field(
            name=f"{FIELD_EMOJIS['tags']} {i18n.t('ui.embed.tags', locale) if i18n else 'Tags'}",
            value=tags_str,
            inline=False,
        )

    author_name = (
        i18n.t("ui.embed.submission_author", locale, username=username) if i18n else f"{username}'s Recent Submissions"
    )
    embed.set_author(name=author_name, icon_url=LEETCODE_LOGO_URL)
    footer_text = (
        i18n.t("ui.embed.submission_footer", locale, current=page + 1, total=total)
        if i18n
        else f"Problem {page + 1} of {total}"
    )
    embed.set_footer(text=footer_text)

    return embed


def create_submission_view(
    submission: Dict[str, Any],
    bot: Any,
    current_page: int,
    username: str,
    total_submissions: Optional[int] = None,
) -> discord.ui.View:
    """Create a view for submission navigation"""
    view = discord.ui.View()
    show_nav = total_submissions is not None
    source = submission.get("source", "leetcode")
    pid = submission["id"]

    if show_nav and total_submissions:
        prev_button = discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            emoji=BUTTON_EMOJIS["previous"],
            custom_id=f"user_sub_prev_{username}_{current_page}",
            disabled=(current_page <= 0),
            row=0,
        )
        view.add_item(prev_button)

    view.add_item(
        discord.ui.Button(
            style=discord.ButtonStyle.primary,
            emoji=BUTTON_EMOJIS["description"],
            custom_id=_build_problem_custom_id(source, pid, "desc"),
            row=0,
        )
    )

    if bot.llm:
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                emoji=BUTTON_EMOJIS["translate"],
                custom_id=_build_problem_custom_id(source, pid, "translate"),
                row=0,
            )
        )

    if bot.llm_pro:
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.danger,
                emoji=BUTTON_EMOJIS["inspire"],
                custom_id=_build_problem_custom_id(source, pid, "inspire"),
                row=0,
            )
        )

    if show_nav and total_submissions:
        next_button = discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            emoji=BUTTON_EMOJIS["next"],
            custom_id=f"user_sub_next_{username}_{current_page}",
            disabled=(current_page >= total_submissions - 1),
            row=0,
        )
        view.add_item(next_button)

    return view


def _format_overview_problem_line(problem: Dict[str, Any], max_length: int = MAX_FIELD_LENGTH) -> str:
    """Format one problem entry for an overview embed field within Discord's field length limit."""
    emoji = get_problem_emoji(problem)
    source = problem.get("source", "leetcode")
    sep = "." if source == "leetcode" else ":"
    prefix = f"- {emoji} **[{problem['id']}{sep} "
    rating_suffix = (
        f" {FIELD_EMOJIS['rating']}{round(problem['rating'])}"
        if problem.get("rating") and problem["rating"] > 0
        else ""
    )
    suffix = f"]({problem['link']})**{rating_suffix}"
    title = str(problem["title"])
    line = f"{prefix}{title}{suffix}"
    if len(line) <= max_length:
        return line

    title_budget = max_length - len(prefix) - len(suffix) - 3
    if title_budget >= 1:
        line = f"{prefix}{title[:title_budget]}...{suffix}"
        if len(line) <= max_length:
            return line
    return line[: max(0, max_length - 3)] + "..."


def create_problems_overview_embed(
    problems: List[Dict[str, Any]],
    domain: str,
    user: Optional[discord.User] = None,
    message: Optional[str] = None,
    title: Optional[str] = None,
    source_label: str = "LeetCode",
    show_instructions: bool = True,
    footer_icon_url: Optional[str] = LEETCODE_LOGO_URL,
    bot: Any = None,
    locale: str = "zh-TW",
    footer_text: Optional[str] = None,
) -> discord.Embed:
    """Create an overview embed showing all problems with basic info in user-provided order"""
    i18n = bot.i18n if bot else None
    if title:
        embed_title = title
    elif i18n:
        embed_title = i18n.t("ui.embed.problems_found", locale, source_label=source_label, count=len(problems))
    else:
        embed_title = f"{FIELD_EMOJIS['search']} {source_label} Problems ({len(problems)} found)"

    embed = discord.Embed(
        title=embed_title,
        color=get_user_color(user) if user else DEFAULT_COLOR,
        description=message,
    )

    if (title or message) and user:
        embed.set_author(name=f"{user.display_name}", icon_url=user.display_avatar.url)

    formatted_lines = [_format_overview_problem_line(problem) for problem in problems]
    chunks: list[list[str]] = []
    current_chunk: list[str] = []
    for line in formatted_lines:
        candidate = "\n".join([*current_chunk, line])
        if current_chunk and (len(current_chunk) >= PROBLEMS_PER_FIELD or len(candidate) > MAX_FIELD_LENGTH):
            chunks.append(current_chunk)
            current_chunk = [line]
        else:
            current_chunk.append(line)
    if current_chunk:
        chunks.append(current_chunk)

    problems_emoji = FIELD_EMOJIS["problems"]
    for field_number, problem_lines in enumerate(chunks, start=1):
        if len(chunks) == 1:
            problems_label = i18n.t("ui.embed.problems", locale) if i18n else "Problems"
            field_name = f"{problems_emoji} {problems_label}"
        else:
            part_label = (
                i18n.t("ui.embed.problems_part", locale, number=field_number) if i18n else f"Part {field_number}"
            )
            field_name = f"{problems_emoji} {part_label}"

        embed.add_field(name=field_name, value="\n".join(problem_lines), inline=False)

    if show_instructions:
        instructions_emoji = FIELD_EMOJIS["instructions"]
        instructions_label = i18n.t("ui.embed.instructions", locale) if i18n else "Instructions"
        instructions_text = (
            i18n.t("ui.embed.instructions_text", locale)
            if i18n
            else "Click the buttons below to view detailed information for each problem."
        )
        embed.add_field(
            name=f"{instructions_emoji} {instructions_label}",
            value=instructions_text,
            inline=False,
        )

    resolved_footer_text = footer_text or (
        i18n.t("ui.embed.problems_overview", locale, source_label=source_label)
        if i18n
        else f"📋 {source_label} Problems Overview"
    )
    if footer_icon_url:
        embed.set_footer(text=resolved_footer_text, icon_url=footer_icon_url)
    else:
        embed.set_footer(text=resolved_footer_text)
    embed.timestamp = datetime.now(timezone.utc)

    return embed


def create_problems_overview_view(
    problems: List[Dict[str, Any]],
    domain: str,
    *,
    default_source: str | None = "leetcode",
) -> discord.ui.View | None:
    """Create a view with buttons for each problem"""
    if not _can_create_problem_detail_view(
        problems,
        max_items=MAX_PROBLEMS_PER_OVERVIEW,
        default_source=default_source,
    ):
        return None

    view = discord.ui.View()

    for i, problem in enumerate(problems):
        raw_source = problem.get("source", default_source) if default_source is not None else problem.get("source")
        source, pid = _normalize_problem_button_segments(raw_source, problem["id"])
        emoji = get_source_difficulty_emoji(source, problem.get("difficulty"))

        button = discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            label=pid,
            emoji=emoji,
            custom_id=PROBLEM_CUSTOM_ID_FMT.format(source=source, pid=pid, action="view"),
            row=i // 5,
        )
        view.add_item(button)

    return view


def create_settings_embed(
    guild_name: str,
    pushes: list[dict[str, Any]],
    language: str = "zh-TW",
    bot: Any = None,
    locale: str = "zh-TW",
) -> discord.Embed:
    """Create an embed for guild language and source-specific push settings."""
    i18n = bot.i18n if bot else None
    title = i18n.t("ui.settings.title", locale, guild_name=guild_name) if i18n else f"{guild_name} Settings"
    embed = discord.Embed(title=title, color=DEFAULT_COLOR)

    channel_label = i18n.t("ui.settings.channel", locale) if i18n else "Channel"
    role_label = i18n.t("ui.settings.role", locale) if i18n else "Role"
    time_label = i18n.t("ui.settings.time", locale) if i18n else "Post Time"
    language_label = i18n.t("ui.settings.language", locale) if i18n else "Language"

    language_display = i18n.t(f"locale.{language}", locale) if i18n else language
    embed.add_field(name=language_label, value=language_display, inline=False)

    if not pushes:
        pushes_label = i18n.t("ui.settings.daily_pushes", locale) if i18n else "Daily Pushes"
        no_pushes = i18n.t("ui.settings.no_pushes", locale) if i18n else "No daily pushes configured"
        embed.add_field(name=pushes_label, value=no_pushes, inline=False)
        return embed

    for push in pushes:
        source = push.get("source", "")
        source_label = DAILY_PUSH_SOURCE_LABELS.get(source, source)
        channel_mention = push.get("channel_mention", str(push.get("channel_id", "")))
        role_mention = push.get("role_mention", i18n.t("ui.settings.not_set", locale) if i18n else "Not set")
        post_time = push.get("post_time", DEFAULT_POST_TIME)
        timezone_name = push.get("timezone", DEFAULT_TIMEZONE)
        value = "\n".join(
            [
                f"**{channel_label}**: {channel_mention}",
                f"**{role_label}**: {role_mention}",
                f"**{time_label}**: {post_time} ({timezone_name})",
            ]
        )
        embed.add_field(name=source_label, value=value, inline=False)

    return embed


def create_problem_description_embed(
    problem_info: Dict[str, Any], domain: str, source: str = "leetcode", bot: Any = None, locale: str = "zh-TW"
) -> discord.Embed:
    """Create an embed for problem description"""
    i18n = bot.i18n if bot else None
    if source == "leetcode":
        emoji = get_difficulty_emoji(problem_info["difficulty"])
        embed_color = get_difficulty_color(problem_info["difficulty"], source)
        embed = discord.Embed(
            title=f"{emoji} {problem_info['id']}. {problem_info['title']}",
            description=problem_info["description"],
            color=embed_color,
            url=problem_info["link"],
        )
        author_label = i18n.t("ui.embed.description_author", locale) if i18n else "LeetCode Problem"
        embed.set_author(name=author_label, icon_url=LEETCODE_LOGO_URL)
        return embed

    source_label = get_source_label(source)
    difficulty = problem_info.get("difficulty")
    emoji = get_source_difficulty_emoji(source, difficulty)
    embed_color = get_difficulty_color(difficulty, source) if difficulty else DEFAULT_COLOR
    embed = discord.Embed(
        title=f"{emoji} {problem_info['id']}: {problem_info['title']}",
        description=problem_info["description"],
        color=embed_color,
        url=problem_info["link"],
    )
    footer_icon_url = get_source_logo_url(source)
    footer_text = f"📖 {source_label} Problem"
    if footer_icon_url:
        embed.set_footer(text=footer_text, icon_url=footer_icon_url)
    else:
        embed.set_footer(text=footer_text)
    return embed


def create_inspiration_embed(
    inspiration_data: Dict[str, Any], problem_info: Dict[str, Any], bot: Any = None, locale: str = "zh-TW"
) -> discord.Embed:
    """Create an embed for LLM inspiration"""
    i18n = bot.i18n if bot else None
    title = i18n.t("ui.inspire.title", locale) if i18n else "Inspiration"
    embed = discord.Embed(title=title, color=INSPIRATION_COLOR)

    field_keys = ["thinking", "traps", "algorithms", "inspiration"]
    for field_key in field_keys:
        if field_key in inspiration_data and inspiration_data[field_key]:
            field_name = i18n.t(f"ui.inspire.{field_key}", locale) if i18n else field_key.capitalize()
            content = inspiration_data[field_key]
            val_formatted = content.replace("\n\n", "\n").strip()
            embed.add_field(name=field_name, value=val_formatted, inline=False)

    footer_text = inspiration_data.get("footer")
    if not footer_text:
        footer_text = (
            i18n.t("ui.inspire.default_footer", locale, id=problem_info["id"])
            if i18n
            else f"Problem {problem_info['id']} Inspiration"
        )
    embed.set_footer(text=footer_text, icon_url=GEMINI_LOGO_URL)

    return embed


_DAILY_PAYLOAD_CACHE_TTL_SECONDS = 60
_CURRENT_DAILY_PAYLOAD_KEY = "__current__"


def _get_daily_problems(response: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    if not response or not isinstance(response, dict):
        return None
    raw_problems = response.get("problems")
    if not isinstance(raw_problems, list) or not raw_problems:
        return None
    if not all(isinstance(item, dict) for item in raw_problems):
        return None

    date_value = response.get("date")
    problems: list[dict[str, Any]] = []
    for item in raw_problems:
        problem = dict(item)
        if date_value:
            problem["date"] = date_value
        problems.append(problem)
    return problems


def _get_primary_daily_problem(response: dict[str, Any] | None) -> dict[str, Any] | None:
    problems = _get_daily_problems(response)
    if not problems:
        return None
    return problems[0]


def _get_daily_payload_state(
    bot: Any,
) -> tuple[dict[tuple[str, str], tuple[float, dict[str, Any]]], dict[tuple[str, str], asyncio.Task], asyncio.Lock]:
    cache = getattr(bot, "_daily_payload_cache", None)
    if cache is None:
        cache = {}
        setattr(bot, "_daily_payload_cache", cache)

    in_flight = getattr(bot, "_daily_payload_in_flight", None)
    if in_flight is None:
        in_flight = {}
        setattr(bot, "_daily_payload_in_flight", in_flight)

    lock = getattr(bot, "_daily_payload_lock", None)
    running_loop = asyncio.get_running_loop()
    if lock is None or getattr(bot, "_daily_payload_lock_loop", None) is not running_loop:
        lock = asyncio.Lock()
        setattr(bot, "_daily_payload_lock", lock)
        setattr(bot, "_daily_payload_lock_loop", running_loop)

    return cache, in_flight, lock


def _prune_expired_daily_payloads(
    cache: dict[tuple[str, str], tuple[float, dict[str, Any]]],
    now: float,
) -> None:
    expired_keys = [
        key for key, (created_at, _) in cache.items() if now - created_at >= _DAILY_PAYLOAD_CACHE_TTL_SECONDS
    ]
    for key in expired_keys:
        cache.pop(key, None)


def _get_daily_history_state(
    bot: Any,
) -> tuple[
    dict[tuple[str, str], tuple[float, List[Dict[str, Any]]]], dict[tuple[str, str], asyncio.Task], asyncio.Lock
]:
    cache = getattr(bot, "_daily_history_cache", None)
    if cache is None:
        cache = {}
        setattr(bot, "_daily_history_cache", cache)

    in_flight = getattr(bot, "_daily_history_in_flight", None)
    if in_flight is None:
        in_flight = {}
        setattr(bot, "_daily_history_in_flight", in_flight)

    lock = getattr(bot, "_daily_history_lock", None)
    running_loop = asyncio.get_running_loop()
    if lock is None or getattr(bot, "_daily_history_lock_loop", None) is not running_loop:
        lock = asyncio.Lock()
        setattr(bot, "_daily_history_lock", lock)
        setattr(bot, "_daily_history_lock_loop", running_loop)

    return cache, in_flight, lock


async def _fetch_daily_history(bot: Any, domain: str, anchor_date: str) -> List[Dict[str, Any]]:
    """Fetch daily challenge history for the same day in previous years, deduplicated per (domain, anchor_date)."""
    try:
        history_dates = generate_history_dates(anchor_date)
    except Exception:
        return []
    if not history_dates:
        return []

    history_key = (domain, anchor_date)
    cache, in_flight, lock = _get_daily_history_state(bot)

    async def fetch_history_work() -> tuple[List[Dict[str, Any]], bool]:
        sem = asyncio.Semaphore(5)

        async def fetch_one(d: str) -> tuple[Any, bool]:
            async with sem:
                try:
                    return await bot.api.get_daily(domain, d), False
                except ApiDailyNotFoundError:
                    return None, False
                except Exception:
                    return None, True

        try:
            results = await asyncio.gather(*[fetch_one(d) for d in history_dates])
            history_problems = []
            had_transient_error = False
            for requested_date, (response, failed) in zip(history_dates, results):
                if failed:
                    had_transient_error = True
                    continue
                problem = _get_primary_daily_problem(response)
                if problem:
                    problem.setdefault("date", requested_date)
                    history_problems.append(problem)
            return history_problems, not had_transient_error
        finally:
            current_task = asyncio.current_task()
            async with lock:
                if in_flight.get(history_key) is current_task:
                    in_flight.pop(history_key, None)

    async with lock:
        now = time.monotonic()
        _prune_expired_daily_payloads(cache, now)

        cached = cache.get(history_key)
        if cached:
            return cached[1]

        task = in_flight.get(history_key)
        if task is not None and task.done():
            in_flight.pop(history_key, None)
            task = None
        if task is None:
            task = asyncio.create_task(fetch_history_work())
            in_flight[history_key] = task

    history_problems, cacheable = await asyncio.shield(task)
    if cacheable:
        async with lock:
            inserted_at = time.monotonic()
            _prune_expired_daily_payloads(cache, inserted_at)
            cache[history_key] = (inserted_at, history_problems)
    return history_problems


async def _fetch_daily_payload(
    bot: Any,
    domain: str,
    date_str: str | None,
    fallback_date: str,
    *,
    source: str | None = None,
    prefer_get_daily: bool = False,
    request_timeout: float | None = None,
) -> dict[str, Any] | None:
    is_leetcode_source = source is None or source in {"leetcode.com", "leetcode.cn"}
    effective_domain = "cn" if source == "leetcode.cn" else domain

    try:
        if source is not None:
            timeout_kwargs = {"timeout": request_timeout} if request_timeout is not None else {}
            if prefer_get_daily or getattr(bot.api, "get_daily_by_source", None) is None:
                if date_str:
                    daily_response = await bot.api.get_daily(date=date_str, source=source, **timeout_kwargs)
                else:
                    daily_response = await bot.api.get_daily(source=source, **timeout_kwargs)
            else:
                daily_response = await bot.api.get_daily_by_source(source, date_str, **timeout_kwargs)
        elif date_str:
            daily_response = await bot.api.get_daily(domain, date_str)
        else:
            daily_response = await bot.api.get_daily(domain)
    except ApiDailyNotFoundError:
        return None

    problems = _get_daily_problems(daily_response)
    if not problems:
        if (
            source is not None
            and isinstance(daily_response, dict)
            and isinstance(daily_response.get("problems"), list)
            and len(daily_response["problems"]) == 0
        ):
            resolved_date = daily_response.get("date") or date_str or fallback_date
            return {
                "challenge_info": None,
                "problems": [],
                "history_problems": [],
                "resolved_date": resolved_date,
                "daily_source": daily_response.get("source") or source,
            }
        return None

    resolved_date = daily_response.get("date") or date_str or fallback_date
    if not is_leetcode_source:
        return {
            "challenge_info": problems[0],
            "problems": problems,
            "history_problems": [],
            "resolved_date": resolved_date,
            "daily_source": daily_response.get("source") or source,
        }

    history_problems = await _fetch_daily_history(bot, effective_domain, resolved_date)
    return {
        "challenge_info": problems[0],
        "problems": problems,
        "history_problems": history_problems,
        "resolved_date": resolved_date,
        "daily_source": daily_response.get("source") or f"leetcode.{effective_domain}",
    }


async def get_daily_payload(
    bot: Any,
    domain: str = "com",
    date_str: str | None = None,
    *,
    source: str | None = None,
    prefer_get_daily: bool = False,
    request_timeout: float | None = None,
) -> dict[str, Any] | None:
    is_leetcode_source = source is None or source in {"leetcode.com", "leetcode.cn"}
    effective_domain = "cn" if source == "leetcode.cn" else domain
    target_key = f"domain:{effective_domain}" if is_leetcode_source else f"source:{source}"
    fallback_timezone = pytz.timezone("Asia/Taipei") if not is_leetcode_source else pytz.UTC
    fallback_date = datetime.now(fallback_timezone).strftime("%Y-%m-%d")
    cache_key = (target_key, date_str or f"{_CURRENT_DAILY_PAYLOAD_KEY}:{fallback_date}")
    request_mode = "source" if (prefer_get_daily or not is_leetcode_source) else "domain"
    inflight_key = (cache_key, request_mode, request_timeout)
    cache, in_flight, lock = _get_daily_payload_state(bot)

    async def fetch_and_cleanup() -> dict[str, Any] | None:
        try:
            return await _fetch_daily_payload(
                bot,
                domain,
                date_str,
                fallback_date,
                source=source,
                prefer_get_daily=prefer_get_daily,
                request_timeout=request_timeout,
            )
        finally:
            current_task = asyncio.current_task()
            async with lock:
                if in_flight.get(inflight_key) is current_task:
                    in_flight.pop(inflight_key, None)

    async with lock:
        now = time.monotonic()
        _prune_expired_daily_payloads(cache, now)

        cached = cache.get(cache_key)
        if cached:
            return cached[1]

        task = in_flight.get(inflight_key)
        if task is not None and task.done():
            in_flight.pop(inflight_key, None)
            task = None
        if task is None:
            task = asyncio.create_task(fetch_and_cleanup())
            in_flight[inflight_key] = task

    payload = await asyncio.shield(task)

    if payload:
        async with lock:
            inserted_at = time.monotonic()
            _prune_expired_daily_payloads(cache, inserted_at)
            cache[cache_key] = (inserted_at, payload)
            actual_date = payload.get("resolved_date")
            if actual_date and (date_str or (payload.get("challenge_info") or {}).get("date")):
                cache[(target_key, actual_date)] = (inserted_at, payload)
    return payload


async def send_daily_challenge(
    bot: Any,
    channel_id: int = None,
    role_id: int = None,
    interaction: discord.Interaction = None,
    domain: str = "com",
    ephemeral: bool = True,
    guild_locale: str = None,
    date_str: str | None = None,
    daily_source: str | None = None,
    expected_push_version: str | None = None,
    expected_schedule: tuple[str, str] | None = None,
):
    """Fetches and sends the daily challenge via API."""
    if interaction:
        locale = _get_locale(bot, interaction)
    elif guild_locale:
        locale = guild_locale
    else:
        locale = getattr(bot.config, "default_locale", None) or "zh-TW"
    i18n = bot.i18n

    try:
        logger.info(
            "Attempting to send daily challenge. Domain: %s, Source: %s, Channel: %s",
            domain,
            daily_source,
            channel_id,
        )

        request_timeout: float | None = None
        if daily_source and not interaction and isinstance(getattr(bot, "api", None), OjApiClient):
            request_timeout = max(getattr(bot.api, "_timeout", 10), 25)

        payload = await get_daily_payload(
            bot,
            domain,
            date_str,
            source=daily_source,
            prefer_get_daily=bool(daily_source),
            request_timeout=request_timeout,
        )
        if payload is None:
            if daily_source and not interaction:
                raise ApiDailyNotFoundError(daily_source, date_str)
            logger.error("No daily challenge for domain %s, source %s", domain, daily_source)
            if interaction:
                await interaction.followup.send(i18n.t("ui.embed.not_found", locale), ephemeral=ephemeral)
            return None
        if not payload.get("challenge_info"):
            logger.error("Empty daily challenge payload for domain %s, source %s", domain, daily_source)
            if interaction:
                await interaction.followup.send(i18n.t("ui.embed.not_found", locale), ephemeral=ephemeral)
            return None

        challenge_info = payload["challenge_info"]
        problems = payload.get("problems") or [challenge_info]
        logger.info(
            "Got daily challenge with %s problem(s) for domain %s, source %s",
            len(problems),
            domain,
            daily_source,
        )

        if len(problems) > 1:
            source_label = DAILY_PUSH_SOURCE_LABELS.get(
                daily_source or payload.get("daily_source"),
                daily_source or payload.get("daily_source") or "Daily",
            )
            embed = create_problems_overview_embed(
                problems,
                domain,
                source_label=source_label,
                footer_icon_url=get_source_logo_url(problems[0].get("source")),
                bot=bot,
                locale=locale,
            )
            view = create_problems_overview_view(problems, domain)
            if view is None or not is_embed_within_limits(embed):
                logger.error(
                    "Daily overview payload exceeded Discord limits for domain %s, source %s",
                    domain,
                    daily_source,
                )
                if interaction:
                    await interaction.followup.send(
                        i18n.t("daily_extra.payload_too_large", locale),
                        ephemeral=ephemeral,
                    )
                return None
        else:
            footer_text = None
            resolved_date = date_str or payload.get("resolved_date")
            if daily_source and daily_source not in {"leetcode.com", "leetcode.cn"}:
                resolved_source_label = DAILY_PUSH_SOURCE_LABELS.get(daily_source, daily_source)
                footer_text = i18n.t(
                    "daily_extra.daily_footer",
                    locale,
                    source_label=resolved_source_label,
                    date=resolved_date or "",
                )
            embed = await create_problem_embed(
                problem_info=challenge_info,
                bot=bot,
                domain=domain,
                is_daily=True,
                date_str=resolved_date,
                history_problems=payload["history_problems"],
                locale=locale,
                footer_text=footer_text,
            )
            view = await create_problem_view(problem_info=challenge_info, bot=bot, domain=domain, locale=locale)

        if interaction:
            await interaction.followup.send(embed=embed, view=view, ephemeral=ephemeral)
        elif channel_id:
            target_channel = bot.get_channel(channel_id)
            if target_channel:
                db = getattr(bot, "db", None)
                guild_id = getattr(getattr(target_channel, "guild", None), "id", None)
                active_source = daily_source or f"leetcode.{domain}"
                if (
                    db is not None
                    and isinstance(guild_id, int)
                    and active_source in DAILY_PUSH_SOURCE_LABELS
                    and (isinstance(db, SettingsDatabaseManager) or callable(getattr(db, "get_daily_push", None)))
                ):
                    live_version = None
                    if isinstance(db, SettingsDatabaseManager):
                        current_push, live_version = db.get_daily_push_with_version(guild_id, active_source)
                    else:
                        current_push = db.get_daily_push(guild_id, active_source)
                        if callable(getattr(db, "get_daily_push_version", None)):
                            live_version = db.get_daily_push_version(guild_id, active_source)

                    if current_push is None or (isinstance(current_push, dict) and not current_push.get("channel_id")):
                        logger.info(
                            "Skipping daily delivery for guild %s, source %s: push was removed",
                            guild_id,
                            active_source,
                        )
                        return None

                    if expected_schedule is not None and isinstance(current_push, dict):
                        live_schedule = (
                            current_push.get("post_time", DEFAULT_POST_TIME),
                            current_push.get("timezone", DEFAULT_TIMEZONE),
                        )
                        if live_schedule != expected_schedule:
                            logger.info(
                                "Skipping stale daily delivery for guild %s, source %s: schedule timing changed",
                                guild_id,
                                active_source,
                            )
                            return None
                        live_channel_id = current_push["channel_id"]
                        role_id = current_push.get("role_id")
                        if live_channel_id != channel_id:
                            channel_id = live_channel_id
                            target_channel = bot.get_channel(channel_id)
                            if not target_channel:
                                logger.error("Could not find updated channel %s", channel_id)
                                return None
                    else:
                        if isinstance(current_push, dict) and (
                            current_push.get("channel_id") != channel_id or current_push.get("role_id") != role_id
                        ):
                            logger.info(
                                "Skipping daily delivery for guild %s, source %s: push was removed or changed",
                                guild_id,
                                active_source,
                            )
                            return None
                        if expected_push_version is not None and (
                            live_version is None
                            or (isinstance(live_version, str) and live_version != expected_push_version)
                        ):
                            logger.info(
                                "Skipping stale daily delivery for guild %s, source %s: push version changed",
                                guild_id,
                                active_source,
                            )
                            return None
                content_msg = ""
                if role_id:
                    role = target_channel.guild.get_role(role_id)
                    if role:
                        content_msg = f"{role.mention}"
                    else:
                        logger.warning("Role ID %s not found in guild for channel %s", role_id, channel_id)
                await target_channel.send(
                    content=content_msg or None,
                    embed=embed,
                    view=view,
                )
                logger.info("Sent daily challenge to channel %s", channel_id)
            else:
                logger.error("Could not find channel %s", channel_id)
        else:
            logger.error("send_daily_challenge called without channel_id or interaction.")

        return challenge_info

    except ApiDailyNotFoundError:
        logger.info("No daily challenge available for source %s", daily_source)
        if interaction:
            await interaction.followup.send(i18n.t("ui.embed.not_found", locale), ephemeral=ephemeral)
            return None
        raise
    except ApiIngestionRequiredError:
        logger.warning("Upstream requires ingestion for domain %s, source %s", domain, daily_source)
        if interaction:
            await send_api_error(interaction, "ingestion_required", bot, ephemeral=ephemeral)
            return None
        raise
    except (ApiProcessingError, ApiRateLimitError) as e:
        logger.warning("API error in send_daily_challenge: %s", e)
        if interaction:
            error_kind = "processing" if isinstance(e, ApiProcessingError) else "rate_limit"
            await send_api_error(interaction, error_kind, bot, ephemeral=ephemeral)
            return None
        raise
    except ApiNetworkError as e:
        logger.error("Network error in send_daily_challenge: %s", e)
        if interaction:
            await send_api_error(interaction, "network", bot, ephemeral=ephemeral)
    except ApiError as e:
        logger.error("API error in send_daily_challenge: %s", e)
        if interaction:
            await send_api_error(interaction, "generic", bot, ephemeral=ephemeral)
        return None
    except Exception as e:
        logger.error("Error in send_daily_challenge: %s", e, exc_info=True)
        if interaction:
            try:
                await interaction.followup.send(i18n.t("daily.error", locale, error=e), ephemeral=ephemeral)
            except Exception:
                pass
        return None
