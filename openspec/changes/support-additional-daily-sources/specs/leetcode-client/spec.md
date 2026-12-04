## ADDED Requirements

### Requirement: Daily challenge retrieval by canonical source
`OjApiClient` SHALL provide `get_daily_by_source(source: str, date: str | None = None) -> dict | None` to query `GET /api/v1/daily` with `source={source}` and optional `date={YYYY-MM-DD}`.

#### Scenario: Fetch current additional daily source without date
- **WHEN** `get_daily_by_source("sheep")` is called
- **THEN** the client SHALL send `GET daily` with `params={"source": "sheep"}`
- **AND** return the `{date, source, problems}` response on HTTP `200`

#### Scenario: Fetch historical additional daily source with date
- **WHEN** `get_daily_by_source("0x3f", "2026-06-02")` is called
- **THEN** the client SHALL send `GET daily` with `params={"source": "0x3f", "date": "2026-06-02"}`

#### Scenario: Unavailable source or date returns None on 404
- **WHEN** `GET /api/v1/daily?source=0x3f&date=2026-06-06` returns HTTP `404`
- **THEN** `get_daily_by_source` SHALL return `None` without raising an error

### Requirement: Differentiated HTTP 202 and message field parsing
`OjApiClient` SHALL parse the `message` field as a fallback after `detail` and `title` in `_parse_detail()`, and SHALL distinguish HTTP `202` `ingestion_required` responses from transient `fetching` responses.

#### Scenario: Parse message field when detail and title are absent
- **WHEN** an error or `202` JSON response contains `{"status": "ingestion_required", "message": "additional daily source requires scheduled or manual ingestion"}` without `detail` or `title`
- **THEN** `_parse_detail` SHALL extract `"additional daily source requires scheduled or manual ingestion"`

#### Scenario: HTTP 202 fetching raises ApiProcessingError
- **WHEN** `GET /api/v1/daily` returns HTTP `202` with `{"status": "fetching", "retry_after": 30}` or omits `status`
- **THEN** `OjApiClient` SHALL raise `ApiProcessingError`

#### Scenario: HTTP 202 ingestion_required raises ApiIngestionRequiredError
- **WHEN** `GET /api/v1/daily` returns HTTP `202` with `status == "ingestion_required"` (or `job_started is False` while `status != "fetching"`)
- **THEN** `OjApiClient` SHALL raise `ApiIngestionRequiredError` carrying the parsed `message`/`detail`
