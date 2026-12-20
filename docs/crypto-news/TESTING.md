# Crypto News Intelligence Engine — Testing Guide

## Test Suites

- `tests/test_crypto_news_unit.py` — Pure unit tests (no DB or live network required):
  - RSS 2.0, Atom 1.0, and JSON Feed parsing
  - Malformed XML, empty feed, and XXE/DOCTYPE rejection
  - SSRF validation (localhost, private IPs, link-local, metadata endpoints, embedded creds, DNS rebinding)
  - URL canonicalization and tracking parameter stripping
  - HTML/script stripping and prompt-injection sanitization
  - Duplicate detection, anti-false-merge across unrelated BTC stories, syndication attribution detection
  - 20-category classification, sentiment analysis, and anti-false-positive asset extraction
  - Trend score exponential time decay, weight renormalization without engagement, breaking threshold discipline
  - VyomQuant relevance scoring separation
  - Verification rules (syndication never corroborates, conflict detection -> disputed, auto-publish gating)
  - `Retry-After` parsing and HTTP 429 handling
- `tests/test_crypto_news_integration.py` — PostgreSQL + FastAPI `TestClient` integration tests:
  - Idempotent ingestion (same article fetched twice)
  - Multi-publisher clustering & syndication exclusion from `independent_source_count`
  - Story updates from same publisher
  - Failure isolation (unavailable feed, HTTP 429, malformed XML)
  - Categorization, scoring, historical snapshot capture, deterministic verification (never auto-verified)
  - Job handler & sweep registration
  - Tenant/organization isolation across two separate organisations
  - Disputed story enforcement (blocked from content/video creation)
  - Reuse of existing `common.save_draft` (+ ASCI compliance gate) and `video.create_project()` pipeline
  - Server-rendered admin UI rendering and XSS escaping
  - SSRF rejection via API
  - Autopilot fallback when crypto news raises errors
- Existing repository regression & property suites:
  - `tests/test_prop_route_roles.py`
  - `tests/test_prop_nav_regression.py`
  - `tests/test_prop_sidebar_roles.py`
  - `tests/test_repo_state.py`
  - `tests/test_autopilot.py`
  - `tests/test_video_pipeline.py`

## Running Tests

```bash
export GROWTH_DB_URL=postgresql://growth:growth@127.0.0.1:5439/vqtest
.venv/bin/pytest tests/test_crypto_news_unit.py tests/test_crypto_news_integration.py -v
.venv/bin/python scripts/check_migrations.py
.venv/bin/python scripts/sync_env_example.py --check
.venv/bin/python scripts/sync_readme_products.py --check
```

## External Mocking Policy

No test hits live RSS feeds or paid AI APIs. All feeds are provided as in-memory XML/JSON fixtures via injected `fetch_fn` / fake openers.
