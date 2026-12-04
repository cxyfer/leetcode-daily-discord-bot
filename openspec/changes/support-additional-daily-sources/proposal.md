## Why

`oj-api-rs` (`dev`) now supports additional daily challenge sources (`sheep` and `0x3f`) through `GET /api/v1/daily?source={sheep|0x3f}[&date=YYYY-MM-DD]`, returning the unified `{date, source, problems}` envelope that can contain multiple ordered problems, authoritative `404` responses for unavailable source/date combinations, and two distinct `202 Accepted` payloads (`status: "fetching"` when a crawler is running vs. `status: "ingestion_required"` with `job_started: false` when `0x3f` has no configured Tencent Docs token).

Currently, `leetcode-daily-discord-bot` (`dev`) only exposes LeetCode `/daily` and `/daily_cn`, collapses daily responses to `problems[0]`, keys daily cache/in-flight state solely by `(domain, date)`, and treats every HTTP `202` as `ApiProcessingError` while ignoring the `message` field in error/status payloads. A complete OpenSpec change is needed to align the bot cleanly with `oj-api-rs` `dev` before implementation.

## What Changes

### Phase 1: Manual Additional-Source Support & API Contract Alignment (Primary Scope)
- **API client (`src/bot/api_client.py`)**:
  - Add `OjApiClient.get_daily_by_source(source, date=None)` calling `GET /api/v1/daily?source={source}[&date=YYYY-MM-DD]`.
  - Update `_parse_detail()` fallback order to `detail` → `title` → `message` → `str(body)`.
  - Differentiate HTTP `202 Accepted` payloads: raise a dedicated `ApiIngestionRequiredError` when `status == "ingestion_required"` (or `job_started is False` without `"fetching"`), and preserve `ApiProcessingError` for `status == "fetching"` (and legacy `202` responses without `status`).
- **Daily payload deduplication & cache scoping (`src/bot/utils/ui_helpers.py`)**:
  - Generalize `get_daily_payload()` cache and in-flight keys from `(domain, date)` to collision-free `(target_key, date)` (`domain:com`, `domain:cn`, `source:sheep`, `source:0x3f`).
  - Preserve full ordered `problems` in payload output, skip LeetCode historical lookups for additional sources, and compute the fallback date using `Asia/Taipei` (UTC+8) for additional sources to match `oj-api-rs`.
- **Slash command & overview rendering (`src/bot/cogs/slash_commands_cog.py`, `src/bot/utils/ui_helpers.py`, `src/bot/utils/ui_constants.py`)**:
  - Add `/daily_extra source:<sheep|0x3f> [date] [public]` (ephemeral by default).
  - Render a 1-problem response directly as a full problem card; render 2–25 problems as an ordered overview with one `problem|{source}|{problem_id}|view` button per problem.
  - Ensure every clicked detail view opens ephemerally without editing the initial message, regardless of `public`.
  - Enforce all-or-nothing validation against Discord's 25-button limit, `custom_id` / label limits, explicit non-empty routing segments, and embed length limits—rejecting invalid payloads rather than sending partial views.
  - Handle `404` unavailable dates and `202 ingestion_required` vs `202 fetching` with distinct localized user messages, relying on `oj-api-rs` as the authority for source availability calendars.
  - Add full i18n parity across `zh-TW`, `en-US`, and `zh-CN`.
- **Zero persistence/scheduler risk in Phase 1**:
  - Existing `/daily`, `/daily_cn`, `oj-api-rs` `v0.4.0` LeetCode compatibility, guild settings, database schema, and scheduled LeetCode posting remain untouched.

### Phase 2: Source-Specific Scheduled Daily Push (Planned Follow-up)
- Extending automated guild schedules (`/config`, APScheduler jobs, and normalized `server_settings` / `daily_pushes` persistence) to support per-source scheduling for `leetcode.com`, `sheep`, and `0x3f` is explicitly deferred to Phase 2 (aligning with the separate `redesign-daily-push-mechanism` effort) so Phase 1 delivers immediate manual access without database migration risk.

## Capabilities

### New Capabilities
- `daily-extra-command`: Manual `/daily_extra` command for `sheep` and `0x3f`, covering parameters, single/multi-problem presentation, all-or-nothing Discord UI safety guards, private detail routing, localized `404` / `202` error handling, and Phase 1 scope boundaries.

### Modified Capabilities
- `leetcode-client`: Add `get_daily_by_source(source, date=None)` and differentiate HTTP `202` (`fetching` vs. `ingestion_required`) plus `message` field parsing.
- `daily-request-deduplication`: Generalize daily payload in-flight/cache keys to `(target_key, date)` across LeetCode domains and additional daily sources, using UTC+8 fallback dates for additional sources.

## Impact

- **Affected modules**: `src/bot/api_client.py`, `src/bot/cogs/slash_commands_cog.py`, `src/bot/utils/ui_helpers.py`, `src/bot/utils/ui_constants.py`, `src/bot/i18n/locales/{zh-TW,en-US,zh-CN}.json`, and `README.md`.
- **Reused interaction contract**: `problem|{source}|{problem_id}|view` in `src/bot/cogs/interaction_handler_cog.py` (no new interaction state or custom-id protocol).
- **Affected tests**: `tests/test_daily_payload_reuse.py`, new/updated API client `202`/`404` tests, `/daily_extra` command and overview boundary tests, and locale key-parity tests.
- **Upstream contract**: `oj-api-rs` `GET /api/v1/daily` (`dev` branch).
