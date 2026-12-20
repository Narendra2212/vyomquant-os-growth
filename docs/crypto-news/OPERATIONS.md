# Crypto News Intelligence Engine — Operations Guide

## Background Jobs

All background jobs run on the existing PostgreSQL `jobs` queue (no Redis, Celery, or Kafka).

| Job Kind | Trigger | Purpose |
|---|---|---|
| `crypto_news_ingest` | Sweep (10 min) / n8n workflow 17 | Fetch due enabled feeds, persist normalized articles |
| `crypto_news_cluster` | Chained from ingest + sweep (10 min) | Deduplicate & cluster articles into stories |
| `crypto_news_categorize` | Chained from cluster + sweep (10 min) | Assign 20 categories, assets, entities, sentiment |
| `crypto_news_score` | Chained from categorize + sweep (15 min) | Recompute Trend & VyomQuant Relevance scores |
| `crypto_news_verify` | Sweep (15 min) | Run deterministic corroboration & conflict checks |
| `crypto_news_snapshot` | Sweep (30 min) | Record time-series snapshots for velocity & charts |
| `crypto_news_create_content` | API (`async_job=true`) | Build evidence package & invoke content pipeline |
| `crypto_news_create_video` | API (`async_job=true`) | Build evidence package & invoke `video.create_project()` |

## n8n Integration

- **Existing workflow `16_background_work.json`** (every 15 minutes): calls `POST /jobs/run`, which runs `crypto_news.jobs.sweep()` alongside all existing sweeps and drains queued crypto news jobs.
- **New workflow `17_crypto_news.json`** (every 10 minutes): calls `POST /crypto-news/ingest` with `x-api-key: {{$env.GROWTH_API_KEY}}` for fresh 10-minute ingestion and immediate processing.

Import `n8n/workflows/17_crypto_news.json` into n8n and activate it when ready.

## Monitoring & Troubleshooting

- **Source health:** Visit `/admin/crypto-news/sources` or `GET /crypto-news/health`. Sources show `healthy`, `degraded`, `error`, `disabled`, or `pending`, plus `last_http_status`, `failed_fetches`, `retry_after_until`, and `last_error`.
- **Job queue:** Visit `/admin/jobs` and filter by `kind` starting with `crypto_news_`.
- **HTTP 429 handling:** When a publisher returns HTTP 429, `Retry-After` is stored in `crypto_news_sources.retry_after_until`, and subsequent runs skip that source until the backoff expires.
- **Malformed/unreachable feeds:** Failures are isolated per source and logged cleanly without interrupting other publishers.
- **Manual run:** Admins can click **Ingest & Refresh Now** on `/admin/crypto-news` or call `POST /crypto-news/ingest?force=true` with `x-api-key`.
- **Disabling instantly:** Set `CRYPTO_NEWS_ENABLED=false` (env var or `/admin/pipeline/setup`). Existing autopilot and video workflows continue unaffected.

## Production Rollout Checklist
1. Deploy updated code (migration `043_crypto_news.sql` runs automatically on startup via `migrate.run()`).
2. Confirm 24 default sources appear on `/admin/crypto-news/sources`.
3. Trigger a manual **Ingest & Refresh Now** and verify stories render on `/admin/crypto-news`.
4. Import and activate `n8n/workflows/17_crypto_news.json`.
5. Keep `CRYPTO_NEWS_REQUIRE_REVIEW=true` and `CRYPTO_NEWS_AUTOPILOT_ENABLED=false` until editorial workflow is validated.
6. Enable `CRYPTO_NEWS_AUTOPILOT_ENABLED=true` (or per-plan `use_crypto_news`) when ready.
