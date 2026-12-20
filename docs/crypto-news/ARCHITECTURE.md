# Crypto News Intelligence Engine — Architecture

## Overview

The Crypto News Intelligence Engine is an integrated subsystem inside VyomQuant Growth OS (`growth_api/app/crypto_news/`). It reuses the existing FastAPI server, PostgreSQL database, durable `jobs` queue, `ui.admin_page` server-rendered admin UI, `compliance.check()` gate, `autopilot.py`, and `video.py` pipeline.

```text
External Crypto News Sources (RSS 2.0 / Atom / JSON Feed)
                     |
                     v
      ingestion.py (urllib, SSRF-safe redirects,
                    ETag/Last-Modified, 429/Retry-After)
                     |
                     v
      rss_parser.py (DTD/ENTITY rejection, malformed-safe)
                     |
                     v
      normalization.py (canonical URL, excerpt cap,
                        HTML strip, syndication hints)
                     |
                     v
      deduplication.py + clustering.py
      (primary / independent / syndicated / update)
                     |
                     v
      categorization.py (20 categories, anti-FP assets,
                         entities, event type, sentiment)
                     |
                     v
      trend_scoring.py (time decay, velocity, coverage)
      relevance_scoring.py (trading/audience/product fit)
                     |
                     v
      verification.py (corroborated / disputed / needs_review;
                       never auto-verified)
                     |
                     v
      PostgreSQL (043_crypto_news.sql, org_id isolated)
                     |
         +-----------+-----------+
         |                       |
         v                       v
  /admin/crypto-news     /crypto-news/* JSON API
         |
         v
  content_bridge.py (sanitized attributed evidence package)
         |
    +----+--------------------+
    |                         |
    v                         v
  autopilot / drafts       video.create_project()
  (compliance + review)    (research -> script -> compliance ->
                            storyboard -> voiceover -> broll ->
                            render -> seo -> review -> done)
```

## Module Map

| Module | Responsibility |
|---|---|
| `config.py` | Dynamic `os.environ` configuration accessors (works with `settings.py` live updates) |
| `schemas.py` | Pydantic validation models for all API payloads |
| `utils.py` | SSRF URL validation, DNS IP filtering, URL canonicalization, HTML stripping, prompt-injection sanitization |
| `sources.py` | Default 24-source registry (Tier 1, Tier 2, topic-specific), DB seeding, CRUD, health state |
| `rss_parser.py` | Safe RSS 2.0, RSS 1.0/RDF, Atom 1.0, and JSON Feed parser |
| `normalization.py` | Headline/excerpt cleanup, language heuristic, syndication detection, content hashing |
| `ingestion.py` | Bounded-concurrency HTTP fetcher with exponential backoff, 304/429 handling, idempotent storage |
| `deduplication.py` | Deterministic + fuzzy matching with anti-false-merge rules and syndication identification |
| `clustering.py` | Transactional story assignment, provenance tracking, independent source counting |
| `categorization.py` | 20 crypto categories, anti-false-positive asset extraction, entities, keywords, event types, sentiment |
| `trend_scoring.py` | 0–100 Trend Score with exponential time decay, snapshot velocity, dynamic weight renormalization |
| `relevance_scoring.py` | Separate 0–100 VyomQuant Relevance Score (trading, market impact, audience, product, education) |
| `verification.py` | Verification state machine, primary-source preference, conflict detection, audit trail |
| `content_bridge.py` | Evidence package builder, autopilot topic selector, draft/video pipeline integration |
| `service.py` | Org-scoped queries, KPI aggregations, pagination, history, health summary |
| `jobs.py` | 8 PostgreSQL job handlers + interval-gated `sweep()` hooked into `jobs.tick()` |
| `routes.py` | `/crypto-news/*` JSON API + `/admin/crypto-news/*` server-rendered admin UI |

## Key Design Decisions

1. **Zero new runtime dependencies:** Reuses stdlib `urllib.request`, `xml.etree.ElementTree`, and `html.parser` to preserve the lean 2 GB Lightsail API image.
2. **Deterministic-first intelligence:** Ingestion, clustering, categorization, asset extraction, scoring, and verification run deterministically with zero mandatory paid AI dependency.
3. **Separate Trend vs. Relevance scores:** Globally trending fluff cannot crowd out high-relevance trading/exchange/regulatory stories.
4. **Strict editorial safety:** Syndicated copies never inflate independent source count or trigger corroboration. Automated checks never set `verified=true`. Disputed stories cannot generate content or video.
5. **Single content & video pipeline:** Reuses `autopilot.run_once()`, `common.save_draft()`, `compliance.check()`, and `video.create_project()` verbatim.
