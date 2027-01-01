# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- Reserve RPM, TPM and RPD atomically across synchronous and async callers.
- Expire entries exactly at the window boundary and reject impossible estimates.
- Share 429 cooldowns per provider and model even when the last retry fails.

### Added
- Reservation tickets with `reserve`, `reserve_async`, `refund`, `settle` and `reject`.
- Remaining provider cooldown in `status()["retry_after"]` for configured plans.

### Changed
- Legacy `release` matches the calling task or thread and original token estimate.
- Retry attempts share one waiting budget. Invalid estimates propagate, and
  uncertain transport failures retain their charge. See [migration notes](references/api.md).

## [0.1.0] - 2026-06-14

### Added
- Initial release
- `RateLimiter` core class with sliding window RPM/TPM/RPD
- `PlanRegistry` with YAML loader and glob wildcards
- `ProviderLimits` dataclass (`rpm`, `tpm`, `rpd`, `burst`, `tier`, `notes`)
- `call_with_retry` wrapper with auto 429 backoff + exponential jitter
- `parse_rate_limit_headers` — reads `X-RateLimit-*` and `Retry-After`
- `is_http_429` — detects 429s from urllib / requests / httpx / generic
- `make_retry_decorator` — decorator factory
- Sync (`acquire`) + async (`acquire_async`) APIs
- 20 unit tests using `FakeClock` (run in <0.5s)
- Integration test against live tokenrouter/MiniMax-M3 (verified 300 RPM limit)
- Default `plans.yaml` for tokenrouter, openrouter, minimax, nvidia, zai,
  opencode-go, lmstudio
- Documentation: `README.md` + `references/api.md` + `references/tokenrouter.md`
- CI workflow: GitHub Actions matrix on Python 3.9–3.13

### Empirical findings (2026-06-14)
- tokenrouter/MiniMax-M3 (free tier): **300 RPM**, sliding 60s window
- **No rate limit headers** on either 200 or 429 responses
- 429 body: `{"error":{"message":"You have reached the request limit: Maximum 300 requests within 1 minutes."}}`
- Limit is per API key, shared across all processes
