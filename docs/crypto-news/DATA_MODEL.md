# Crypto News Intelligence Engine — Data Model

All tables are created idempotently by `growth_api/app/sql/043_crypto_news.sql`. Every table includes `org_id BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id)` for tenant isolation consistent with `growth_api/app/orgs.py`.

## Tables

### 1. `crypto_news_sources`
Stores configurable feed definitions and ingestion health metrics.

- **Keys/Indexes:** PK `id`; unique `(org_id, slug)`; unique `(org_id, feed_url)`; index `(org_id, enabled, last_fetched_at)`.
- **Key columns:** `name`, `slug`, `feed_url`, `feed_type` (`rss|atom|json`), `publisher`, `category`, `tier` (`1|2|3`), `reliability_weight` (`0.000..1.000`), `enabled`, `is_primary_source`, `fetch_interval_seconds` (`60..86400`), `etag`, `last_modified`, `last_fetched_at`, `last_success_at`, `last_error`, `last_http_status`, `total_articles`, `failed_fetches`, `retry_after_until`.
- **Seeded defaults (org_id = 1):** 10 Tier 1 primary sources, 9 Tier 2 sources, and 5 topic-specific Cointelegraph feeds (24 total).

### 2. `crypto_news_items`
Stores normalized individual articles (headlines and permitted short excerpts only — never full copyrighted article bodies).

- **Keys/Indexes:** PK `id`; FK `source_id -> crypto_news_sources(id) ON DELETE CASCADE`; unique `(org_id, canonical_url)`; partial unique `(source_id, external_id) WHERE external_id IS NOT NULL`; indexes on `content_hash`, `normalized_title`, `published_at DESC`, and GIN index on `asset_symbols`.
- **Key columns:** `title`, `description` (bounded excerpt), `canonical_url`, `author`, `image_url`, `published_at`, `discovered_at`, `content_hash`, `normalized_title`, `language`, `category`, `categories[]`, `asset_symbols[]`, `metadata` (JSONB: `original_url`, `publisher`, `feed_categories`, `syndicated_from`).

### 3. `crypto_news_stories`
Represents a clustered underlying event backed by one or more articles.

- **Keys/Indexes:** PK `id`; indexes on `(org_id, status, trend_score DESC, latest_seen_at DESC)`, `(org_id, status, relevance_score DESC, trend_score DESC)`, `(org_id, status, breaking, trend_score DESC)`, `(org_id, verification_status, trend_score DESC)`, `(org_id, status, category, trend_score DESC)`, plus GIN indexes on `asset_symbols` and `categories`.
- **Key columns:**
  - Content & taxonomy: `primary_title`, `summary`, `category`, `categories[]`, `subcategory`, `primary_asset`, `asset_symbols[]`, `keywords[]`, `entities[]`, `event_type`, `sentiment`, `sentiment_confidence`, `classification_provenance`.
  - Coverage & timestamps: `first_seen_at`, `latest_seen_at`, `article_count`, `independent_source_count`.
  - Scoring: `trend_score` (`0..100`), `trend_label` (`breaking|trending|hot|rising|developing|normal`), `trend_direction` (`rising|stable|declining`), `trend_components` (JSONB), `relevance_score` (`0..100`), `relevance_components` (JSONB), `importance_score`, `confidence_score`.
  - Editorial & verification: `status` (`active|archived`), `breaking`, `verified`, `verification_status` (`unverified|needs_review|corroborated|disputed|verified|archived`), `evidence_urls[]`, `supporting_claims` (JSONB), `contradictory_claims` (JSONB), `verification_notes`, `editorial_notes`, `reviewed_by`, `reviewed_at`, `verified_by`, `verified_at`.
  - Pipeline linkage: `content_item_ids[]`, `video_project_ids[]`, `last_used_in_autopilot_at`.

### 4. `crypto_news_story_items`
Provenance join table linking stories and articles.

- **Keys/Indexes:** PK `(story_id, item_id)`; unique `(item_id)`; index `(org_id, story_id)`.
- **Key columns:** `publisher_relationship` (`primary|independent|syndicated|update`), `similarity_score` (`0..1`), `added_at`.
- **Invariant:** Only rows with `publisher_relationship IN ('primary', 'independent')` count toward `independent_source_count` and corroboration.

### 5. `crypto_news_snapshots`
Time-series snapshots for velocity tracking and trend history charts.

- **Keys/Indexes:** PK `id`; FK `story_id -> crypto_news_stories(id) ON DELETE CASCADE`; index `(org_id, story_id, captured_at DESC)`.
- **Key columns:** `captured_at`, `article_count`, `independent_source_count`, `new_articles_since_last_snapshot`, `trend_score`, `relevance_score`, `engagement_signals` (JSONB).

### 6. Additive Columns on Existing Tables
- `autopilot_runs.crypto_news_story_id BIGINT REFERENCES crypto_news_stories(id) ON DELETE SET NULL`
- `autopilot_plans.use_crypto_news BOOLEAN NOT NULL DEFAULT false`
