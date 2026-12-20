# Crypto News Intelligence Engine — Configuration

All settings are read dynamically from environment variables via `growth_api/app/crypto_news/config.py`. Core flags and intervals are also editable at runtime from `/admin/pipeline/setup` via `growth_api/app/settings.py`.

## Environment Variables

| Variable | Default | Description |
|---|---:|---|
| `CRYPTO_NEWS_ENABLED` | `true` | Master toggle for ingestion, background sweep, and autopilot hook |
| `CRYPTO_NEWS_INGEST_INTERVAL_SECONDS` | `600` | Interval between scheduled source ingestion passes (10 min) |
| `CRYPTO_NEWS_SCORING_INTERVAL_SECONDS` | `900` | Interval between trend/relevance scoring and verification checks (15 min) |
| `CRYPTO_NEWS_SNAPSHOT_INTERVAL_SECONDS` | `1800` | Interval between historical trend snapshot captures (30 min) |
| `CRYPTO_NEWS_HEALTH_INTERVAL_SECONDS` | `1800` | Interval for source health monitoring (30 min) |
| `CRYPTO_NEWS_MAX_CONCURRENT_FETCHES` | `5` | Bounded thread pool concurrency for HTTP feed fetches |
| `CRYPTO_NEWS_HTTP_TIMEOUT_SECONDS` | `15` | Connection/read timeout per HTTP request |
| `CRYPTO_NEWS_MAX_RESPONSE_BYTES` | `2000000` | Hard maximum feed body size (2 MB) |
| `CRYPTO_NEWS_MAX_RETRIES` | `3` | Retry count with exponential backoff for 5xx/network errors |
| `CRYPTO_NEWS_MIN_TREND_SCORE` | `50` | Minimum Trend Score (0–100) for autopilot selection |
| `CRYPTO_NEWS_MIN_RELEVANCE_SCORE` | `60` | Minimum VyomQuant Relevance Score (0–100) for autopilot selection |
| `CRYPTO_NEWS_REQUIRE_REVIEW` | `true` | Require editorial review/corroboration before publishing or video creation |
| `CRYPTO_NEWS_AI_ENRICHMENT_ENABLED` | `false` | Optional AI enrichment flag (disabled by default; no mandatory AI dependency) |
| `CRYPTO_NEWS_AUTOPILOT_ENABLED` | `false` | Global opt-in for autopilot plans to pick approved crypto news stories |
| `CRYPTO_NEWS_AUTOPILOT_COOLDOWN_HOURS` | `24` | Cooldown before reusing the same story in autopilot |
| `CRYPTO_NEWS_DUPLICATE_TITLE_THRESHOLD` | `0.78` | Fuzzy title similarity threshold for duplicate detection |
| `CRYPTO_NEWS_CLUSTER_SIMILARITY_THRESHOLD` | `0.45` | Minimum similarity for multi-source story clustering |
| `CRYPTO_NEWS_CLUSTER_WINDOW_HOURS` | `48` | Time window for matching new articles into active stories |
| `CRYPTO_NEWS_MAX_EXCERPT_CHARS` | `600` | Maximum stored excerpt length (prevents storing full copyrighted articles) |

## Scoring Weights (Optional Overrides)

### Trend Score (renormalized when engagement is unavailable)
- `CRYPTO_NEWS_W_TREND_RECENCY=0.25`
- `CRYPTO_NEWS_W_TREND_VELOCITY=0.25`
- `CRYPTO_NEWS_W_TREND_SOURCES=0.20`
- `CRYPTO_NEWS_W_TREND_IMPORTANCE=0.15`
- `CRYPTO_NEWS_W_TREND_RELIABILITY=0.10`
- `CRYPTO_NEWS_W_TREND_ENGAGEMENT=0.05`

### VyomQuant Relevance Score
- `CRYPTO_NEWS_W_REL_TRADING=0.25`
- `CRYPTO_NEWS_W_REL_MARKET=0.20`
- `CRYPTO_NEWS_W_REL_AUDIENCE=0.20`
- `CRYPTO_NEWS_W_REL_PRODUCT=0.15`
- `CRYPTO_NEWS_W_REL_EDUCATIONAL=0.10`
- `CRYPTO_NEWS_W_REL_IMPORTANCE=0.10`

## Safe Production Defaults
- `CRYPTO_NEWS_REQUIRE_REVIEW=true`
- `CRYPTO_NEWS_AI_ENRICHMENT_ENABLED=false`
- `CRYPTO_NEWS_AUTOPILOT_ENABLED=false` (enable only after verifying sources and editorial workflow)
- No API keys or secrets are required for core discovery, clustering, categorization, or scoring.
