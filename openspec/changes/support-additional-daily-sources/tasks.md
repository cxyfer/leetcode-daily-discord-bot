## Tasks (Phase 1: Manual `/daily_extra` & Upstream Contract Alignment)

- [ ] **1. API Client & Error Differentiation (`src/bot/api_client.py`)**
  - [ ] Add `ApiIngestionRequiredError(detail: str)` exception class.
  - [ ] Update `_parse_detail()` to check `detail`, then `title`, then `message`, before falling back to `str(body)`.
  - [ ] Update `_handle_error_response()` for HTTP `202`: inspect JSON `status` / `job_started`; raise `ApiIngestionRequiredError` for `status == "ingestion_required"` (or `job_started is False` when `status != "fetching"`), and keep `ApiProcessingError` for `"fetching"` and legacy `202` responses.
  - [ ] Add `OjApiClient.get_daily_by_source(source: str, date: str | None = None) -> dict | None` targeting `GET /api/v1/daily?source=...`.

- [ ] **2. Payload Deduplication & Envelope Extraction (`src/bot/utils/ui_helpers.py`)**
  - [ ] Add `_get_daily_problems(response)` returning all problem dicts with `date` injected without mutating cached inputs, and keep `_get_primary_daily_problem(response)` for existing LeetCode `/daily` & `/daily_cn`.
  - [ ] Generalize `get_daily_payload(..., *, source: str | None = None)` and `_fetch_daily_payload(...)` to key cache/in-flight entries by `(target_key, date)` (`domain:com`, `domain:cn`, `source:sheep`, `source:0x3f`).
  - [ ] Compute fallback current-date keys in `Asia/Taipei` (UTC+8) when `source is not None`, and skip `_fetch_daily_history()` for additional sources.

- [ ] **3. Overview Safety Guards & Presentation (`src/bot/utils/ui_helpers.py`, `src/bot/utils/ui_constants.py`)**
  - [ ] Add all-or-nothing validation helpers checking problem count (`1..=25` for `/daily_extra`), explicit non-empty `source` and `id`, safe `|`-free routing segments, button label/custom-id bounds (`80`/`100`), and Discord embed limits (`len(embed) <= 6000`, field values `<= 1024`).
  - [ ] Ensure `create_problems_overview_view(..., default_source=...)` preserves `"leetcode"` default only for existing generic `/problem` flows while enforcing explicit per-problem `source` for `/daily_extra`.

- [ ] **4. `/daily_extra` Slash Command & Localization (`src/bot/cogs/slash_commands_cog.py`, `src/bot/i18n/locales/*.json`)**
  - [ ] Register `/daily_extra` with `source` choices (`sheep`, `0x3f`), optional `date` (`YYYY-MM-DD`), and optional `public` (`False` default).
  - [ ] Handle `404` unavailable date, `ApiProcessingError`, `ApiIngestionRequiredError`, and standard API errors with distinct localized responses.
  - [ ] Add all command metadata and UI/error locale keys with 100% parity across `zh-TW.json`, `en-US.json`, and `zh-CN.json`, and update `README.md`.

- [ ] **5. Verification & Regression Tests**
  - [ ] Add unit tests for `get_daily_by_source`, `_parse_detail` (`message` fallback), `202` `fetching` vs. `ingestion_required`, and `404` handling.
  - [ ] Expand `tests/test_daily_payload_reuse.py` for cross-target cache isolation and UTC+8 fallback date keys.
  - [ ] Add `/daily_extra` command, 1-problem vs. 2–25 overview, >25/unsafe/oversized rejection, private `view` follow-up isolation, and 3-locale parity tests.
  - [ ] Run full `pytest` suite and verify existing `/daily`, `/daily_cn`, and `v0.4` compatibility tests remain green.

## Phase 2 Follow-up (Out of Scope for Phase 1)

- [ ] Normalize guild vs. per-source daily push settings (`leetcode.com`, `sheep`, `0x3f`) with safe SQLite backup/migration, independent APScheduler jobs, and `/config` source selector (to be tracked in a dedicated schema/scheduler change after Phase 1 lands).
