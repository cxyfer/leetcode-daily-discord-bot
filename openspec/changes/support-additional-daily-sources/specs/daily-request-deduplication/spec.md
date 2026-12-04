## MODIFIED Requirements

### Requirement: In-flight daily payload reuse
The system SHALL reuse in-flight or short-lived cached daily challenge payload data using collision-free `(target_key, date)` keys within one bot process, isolating LeetCode domains (`domain:com`, `domain:cn`) from additional daily sources (`source:sheep`, `source:0x3f`). For additional sources, fallback date resolution without an explicit `date` parameter SHALL use UTC+8 (`Asia/Taipei`) to align with `oj-api-rs`, and LeetCode historical yearly lookups SHALL be skipped.

#### Scenario: Concurrent current daily payload requests for the same source
- **WHEN** multiple `/daily_extra` requests target `source="sheep"` with the same date (or current date) while the first request is in flight
- **THEN** the system SHALL await the same in-flight payload task instead of issuing duplicate upstream API calls

#### Scenario: Cross-target isolation between LeetCode and additional sources
- **WHEN** `/daily` (`domain:com`), `/daily_cn` (`domain:cn`), `/daily_extra source:sheep` (`source:sheep`), and `/daily_extra source:0x3f` (`source:0x3f`) are queried on the same date
- **THEN** each target SHALL maintain an independent cache entry and in-flight key without cross-source collisions

#### Scenario: Additional source uses UTC+8 fallback date and skips LeetCode history
- **WHEN** `get_daily_payload(bot, source="sheep")` is called without `date_str`
- **THEN** the fallback date key SHALL be computed in `Asia/Taipei` (UTC+8)
- **AND** `_fetch_daily_history` SHALL NOT be called

#### Scenario: Short burst after payload completion
- **WHEN** a daily challenge flow requests the same `(target_key, date)` shortly after a successful payload fetch
- **THEN** the system SHALL reuse the cached payload without calling the upstream API again

#### Scenario: Locale-specific rendering remains independent
- **WHEN** two guilds or users render the same cached daily payload using different resolved locales
- **THEN** the system SHALL build separate localized Discord embeds and views from the shared payload
