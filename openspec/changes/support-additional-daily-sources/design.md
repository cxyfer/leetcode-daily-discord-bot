## Context

`oj-api-rs` (`dev`) exposes `sheep` and `0x3f` via `GET /api/v1/daily?source={sheep|0x3f}[&date=YYYY-MM-DD]`. Earlier exploratory work on remote branches (`origin/chore/sync-upstream` and `origin/feat/redesign-push-mechanism`) drafted `/daily_extra` and scheduled multi-source push designs, but left one critical upstream contract gap unresolved: `oj-api-rs` returns HTTP `202 Accepted` for two fundamentally different situations:

1. `{"status": "fetching", "retry_after": 30}` — a crawler is actively running or cooling down; retrying shortly will succeed.
2. `{"status": "ingestion_required", "retry_after": 30, "job_started": false, "message": "additional daily source requires scheduled or manual ingestion"}` — `0x3f` has no Tencent Docs token configured on the server, so **no** background job was started and retrying later will not produce data until an administrator configures the token or manually ingests data.

Additionally, `OjApiClient._parse_detail()` currently inspects only `detail` and `title`, missing `message` in the `202` payload. This design formalizes the complete Phase 1 specification with explicit contract alignment and cleanly scopes scheduled multi-source delivery to Phase 2.

## Goals / Non-Goals

**Goals:**
- Align `OjApiClient` with the full `oj-api-rs` `/api/v1/daily` contract (`200`, `202 fetching`, `202 ingestion_required`, `400`, `404`, `429`, `500`).
- Expose `sheep` and `0x3f` through `/daily_extra source:<sheep|0x3f> [date] [public]` with full `zh-TW`, `en-US`, and `zh-CN` localization.
- Preserve every problem and its upstream order from `{date, source, problems}`.
- Render 1 problem as a direct card and 2–25 problems as an ordered overview reusing `problem|{source}|{problem_id}|view` (ephemeral detail follow-ups).
- Enforce all-or-nothing payload validation (button count, routing segment safety, `custom_id`/label bounds, embed limits) so partial overviews are never sent.
- Keep `get_daily_payload()` cache/in-flight keys collision-free across `domain:com`, `domain:cn`, `source:sheep`, and `source:0x3f`, with UTC+8 (`Asia/Taipei`) fallback dates for additional sources.

**Non-Goals (Phase 1):**
- Modifying APScheduler daily schedules, guild configuration, or SQLite schema (tracked as Phase 2).
- Replicating `oj-api-rs` start-date or weekday availability calendars in the bot (`oj-api-rs` remains the single source of truth via `404`).
- Adding message-editing pagination or stateful per-user overview navigation.
- Supporting additional sources beyond `sheep` and `0x3f`, or adding `v0.4` legacy normalization for non-LeetCode sources.

## Decisions

### 1. Upstream `/api/v1/daily` Contract Mapping

| Upstream HTTP Response | Payload Shape | Bot Client Outcome | User-Facing Behavior (`/daily_extra`) |
| :--- | :--- | :--- | :--- |
| `200 OK` | `{"date": "...", "source": "sheep\|0x3f", "problems": [...]}` | Returns normalized envelope dict | 1 problem → full card; 2–25 → overview + buttons; 0 or >25/unsafe → localized error |
| `202 Accepted` (`fetching`) | `{"status": "fetching", "retry_after": N}` | Raises `ApiProcessingError(detail)` | Localized processing/retry message (`errors.api.processing` or equivalent) |
| `202 Accepted` (`ingestion_required`) | `{"status": "ingestion_required", "retry_after": 30, "job_started": false, "message": "..."}` | Raises `ApiIngestionRequiredError(detail)` | Localized ingestion-required message explaining server token / manual ingestion is needed (not a transient retry) |
| `404 Not Found` | `ProblemDetail` (`application/problem+json`) | Returns `None` | Localized unavailable source/date not-found message |
| `400 Bad Request` | `ProblemDetail` | Raises `ApiError(400, detail)` | Localized API error |
| `429` / `5xx` / Network | Rate limit / Server error / Timeout | Raises `ApiRateLimitError` / `ApiError` / `ApiNetworkError` | Existing localized error mapping via `send_api_error` |

- **`_parse_detail` fallback chain**: `body.get("detail") or body.get("title") or body.get("message") or str(body)` (using explicit `None`/empty checks so valid messages are preserved).
- **Backward compatibility for `202`**: If a `202` response has `status == "ingestion_required"` (or `job_started is False` and `status != "fetching"`), raise `ApiIngestionRequiredError`; otherwise raise `ApiProcessingError` so existing `/daily` and `v0.4` behavior is unchanged.

### 2. Dedicated `get_daily_by_source` Client Method
- Keep `get_daily(domain="com", date=None)` focused on LeetCode (`domain` query param + `v0.4` flat-envelope normalization).
- Add `get_daily_by_source(source: str, date: str | None = None)` sending `GET daily` with `params={"source": source}` (and optional `date`).
- Do **not** run `_normalize_daily_response()` on `get_daily_by_source()`, since additional sources always originate from `oj-api-rs` `dev`+ envelope contracts.

### 3. Multi-Problem Overview & All-or-Nothing Safety Validation
- `_get_daily_problems(response)` returns the full ordered list of problem dicts, injecting `response["date"]` when present without mutating the cached response dict.
- **Single problem (`len == 1`)**: Render `create_problem_embed(..., is_daily=True, domain="com")` and `create_problem_view(...)` using the problem's own `source` (typically `"codeforces"`). Note that `ui_constants.SOURCE_LABELS` and `SOURCE_LOGOS` already map `"codeforces"` appropriately.
- **Multiple problems (`2 <= len <= 25`)**:
  - Require every problem in the list to carry a non-empty `source` and `id` (do **not** silently fall back to `"leetcode"` for `/daily_extra`, unlike legacy `/problem` overviews).
  - Verify all segments pass `_is_safe_problem_button_segment()` (non-empty, no `|`, within `MAX_BUTTON_LABEL_LENGTH = 80`) and all `problem|{source}|{id}|view` (and related detail action IDs) fit within `MAX_BUTTON_CUSTOM_ID_LENGTH = 100`.
  - Build `create_problems_overview_embed()` and verify `len(embed) <= MAX_EMBED_LENGTH (6000)` and every field value `<= MAX_FIELD_LENGTH (1024)`.
  - Attach `create_problems_overview_view(..., default_source=None)` with one `problem|{source}|{id}|view` button per problem in exact upstream order.
  - If any validation fails (0 problems, >25 problems, missing/unsafe routing segment, oversized embed), send a localized payload error instead of sending a truncated or buttonless overview.
- **Detail button isolation**: Clicking any overview button routes through `interaction_handler_cog.py`'s existing `problem|{source}|{pid}|view` handler, which always replies with `ephemeral=True` and never edits the original overview message.

### 4. Collision-Free Cache Keys & UTC+8 Fallback Date
- `get_daily_payload(bot, domain="com", date_str=None, *, source=None)` builds:
  - `target_key = f"source:{source}" if source is not None else f"domain:{domain}"`
  - `fallback_timezone = pytz.timezone("Asia/Taipei") if source is not None else pytz.UTC` (matching `oj-api-rs` `utc8_today()` for additional daily sources).
  - `cache_key = (target_key, date_str or f"{_CURRENT_DAILY_PAYLOAD_KEY}:{fallback_date}")`
- When `source is not None`, `_fetch_daily_payload()` skips `_fetch_daily_history()` because additional sources do not share LeetCode's yearly history convention.

### 5. Phase 2 Boundary (Scheduled Multi-Source Delivery)
- Once Phase 1 is merged and validated, Phase 2 can introduce normalized `daily_pushes` persistence, `(server_id, source)` APScheduler jobs, and `/config` source selectors (leveraging `get_daily_by_source` and the multi-problem overview renderer established in Phase 1).
