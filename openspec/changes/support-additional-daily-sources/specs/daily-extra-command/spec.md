## ADDED Requirements

### Requirement: Additional daily challenge command
The system SHALL provide a `/daily_extra` slash command accepting a required `source` choice (`sheep` or `0x3f`), an optional `date` (`YYYY-MM-DD`), and an optional `public` boolean (default `False`).

#### Scenario: Query Sheep daily source for today
- **WHEN** a user runs `/daily_extra source:sheep` without `date`
- **THEN** the bot SHALL request `GET /api/v1/daily?source=sheep` via `OjApiClient.get_daily_by_source("sheep", None)`
- **AND** render the returned problem(s) in the user's resolved locale

#### Scenario: Query 0x3f daily source for a specific date
- **WHEN** a user runs `/daily_extra source:0x3f date:2026-06-02`
- **THEN** the bot SHALL request `GET /api/v1/daily?source=0x3f&date=2026-06-02`
- **AND** render the returned problem(s) using the resolved date

### Requirement: Single and ordered multi-problem presentation
The `/daily_extra` command SHALL preserve the complete ordered `problems` list returned in the upstream `{date, source, problems}` envelope and select presentation by problem count.

#### Scenario: Single returned problem renders full card
- **WHEN** `GET /api/v1/daily` returns exactly 1 problem for `sheep` or `0x3f`
- **THEN** the command SHALL render a single full problem embed and its standard interactive problem view (`create_problem_embed` / `create_problem_view`)

#### Scenario: Multiple returned problems render ordered overview
- **WHEN** `GET /api/v1/daily` returns between 2 and 25 valid problems
- **THEN** the command SHALL render an ordered overview embed preserving the upstream problem order
- **AND** attach an overview view containing one `problem|{source}|{id}|view` button per problem in the exact same order

### Requirement: Private detail isolation from overview
Opening a problem detail from a `/daily_extra` overview SHALL always remain private to the clicking user.

#### Scenario: Detail clicked from public overview
- **WHEN** a user runs `/daily_extra source:sheep public:true` and any user clicks one of the overview problem buttons
- **THEN** the bot SHALL send the selected problem card as an ephemeral follow-up (`ephemeral=True`)
- **AND** SHALL NOT edit or replace the original public overview message

### Requirement: All-or-nothing overview safety validation
The `/daily_extra` command SHALL reject payloads that cannot be represented completely and safely within Discord UI constraints instead of sending a partial overview or dropping buttons.

#### Scenario: Exact 25-problem boundary
- **WHEN** an additional daily payload contains exactly 25 button-safe problems and fits within Discord embed limits
- **THEN** the overview SHALL contain all 25 buttons arranged with at most 5 buttons per row and at most 5 rows

#### Scenario: More than 25 problems or empty list
- **WHEN** an additional daily payload contains 0 problems or more than 25 problems
- **THEN** the command SHALL send a localized payload-limit/empty error
- **AND** SHALL NOT send a partial overview with only the first 25 buttons

#### Scenario: Missing or unsafe routing segments
- **WHEN** any problem in a `/daily_extra` multi-problem payload lacks a non-empty `source` or `id`, contains the custom-id delimiter `|`, or exceeds Discord button label (`80`) or custom-id (`100`) limits
- **THEN** the command SHALL send a localized payload error
- **AND** SHALL NOT fall back to `"leetcode"` or send a partial overview

#### Scenario: Oversized overview embed
- **WHEN** the generated overview embed exceeds Discord's field length (`1024`) or total embed length (`6000`) limit
- **THEN** the command SHALL send a localized payload error
- **AND** SHALL NOT send the invalid embed

### Requirement: Visibility, localization, and upstream error mapping
Initial `/daily_extra` responses SHALL be ephemeral by default and public only when `public=True`. All command metadata and user-facing messages SHALL have complete key parity across `zh-TW`, `en-US`, and `zh-CN`.

#### Scenario: Invalid date format rejected locally
- **WHEN** a user supplies a `date` not matching `YYYY-MM-DD`
- **THEN** the command SHALL return the localized invalid-date message with the requested visibility
- **AND** SHALL NOT call the upstream API

#### Scenario: Unavailable source or date returns 404
- **WHEN** `oj-api-rs` returns HTTP `404` for an additional source and date (such as weekend/pre-launch dates)
- **THEN** the command SHALL send a localized not-found message referencing the requested source and date context

#### Scenario: Transient fetching state (`202 fetching`)
- **WHEN** `oj-api-rs` returns HTTP `202` with `status: "fetching"`
- **THEN** the command SHALL send the localized processing/retry message (`ApiProcessingError`)

#### Scenario: Missing server ingestion configuration (`202 ingestion_required`)
- **WHEN** `oj-api-rs` returns HTTP `202` with `status: "ingestion_required"` (`job_started: false`, e.g., `0x3f` without a configured Tencent Docs token)
- **THEN** the command SHALL send a distinct localized ingestion-required message informing the user that server-side configuration or manual ingestion is required rather than telling them a background fetch is in progress

#### Scenario: Locale parity across supported languages
- **WHEN** `/daily_extra` locale entries are added
- **THEN** `zh-TW.json`, `en-US.json`, and `zh-CN.json` SHALL define identical key sets within Discord metadata and message length limits

### Requirement: Phase 1 manual-only scope boundary
In Phase 1, additional daily sources SHALL only be accessible via `/daily_extra` and SHALL NOT alter existing scheduled deliveries, guild configuration, or SQLite schema.

#### Scenario: Existing LeetCode schedules and commands unchanged
- **WHEN** Phase 1 `/daily_extra` support is deployed
- **THEN** `/daily`, `/daily_cn`, existing scheduled LeetCode jobs, and the database schema SHALL remain unchanged
