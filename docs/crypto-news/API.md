# Crypto News Intelligence Engine — API Reference

All JSON API endpoints live under `/crypto-news/*` and enforce existing Growth OS authentication, CSRF (via `_same_origin` for session mutations), and organization isolation (`orgs.require_org()`).

## Source Management

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/crypto-news/sources` | `viewer` | List sources with computed `health` state (`healthy\|degraded\|error\|disabled\|pending`) |
| `POST` | `/crypto-news/sources` | `admin` | Add a new RSS/Atom/JSON feed (validates URL & SSRF rules) |
| `PATCH` | `/crypto-news/sources/{source_id}` | `admin` | Update source config or enable/disable |
| `POST` | `/crypto-news/sources/{source_id}/test` | `admin` | Probe feed URL and return up to 5 sample entries without storing |
| `POST` | `/crypto-news/sources/{source_id}/ingest` | `admin` | Manually trigger ingestion for one source |

## Stories & Discovery

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/crypto-news/stories` | `viewer` | Paginated, filtered stories (`category`, `asset`, `verification_status`, `trend_label`, `status`, `q`, `sort`, `limit`, `offset`) |
| `GET` | `/crypto-news/stories/{story_id}` | `viewer` | Full story detail including `sources` provenance and `history` snapshots |
| `GET` | `/crypto-news/trending` | `viewer` | Top stories sorted by `trend_score` |
| `GET` | `/crypto-news/breaking` | `viewer` | Active stories flagged `breaking = true` |
| `GET` | `/crypto-news/categories` | `viewer` | All 20 canonical categories plus story counts |
| `GET` | `/crypto-news/assets` | `viewer` | Detected crypto asset symbols and counts |
| `GET` | `/crypto-news/stories/{story_id}/history` | `viewer` | Historical trend snapshots for charting |

## Editorial & Pipeline Actions

| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/crypto-news/stories/{story_id}/verify` | `editor` | Set verification status (`unverified\|needs_review\|corroborated\|disputed\|verified\|archived`), notes, evidence URLs, claims |
| `POST` | `/crypto-news/stories/{story_id}/review` | `editor` | Save editorial notes and optionally update verification status |
| `POST` | `/crypto-news/stories/{story_id}/archive` | `editor` | Archive a story |
| `POST` | `/crypto-news/stories/{story_id}/create-content` | `editor` | Create compliance-checked content via `autopilot.run_once` or `common.save_draft` (supports `async_job=true`) |
| `POST` | `/crypto-news/stories/{story_id}/create-video` | `editor` | Create a video project via the existing `video.create_project()` pipeline (supports `async_job=true`) |

## Machine Trigger & Health

| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/crypto-news/ingest` | `x-api-key` | Run full deterministic pipeline (`ingest -> cluster -> categorize -> score -> verify`); called by n8n workflow 17 |
| `GET` | `/crypto-news/health` | `viewer` | Aggregated dashboard stats and source health breakdown |

## Admin HTML Pages

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/admin/crypto-news` | `viewer` | Main Crypto News dashboard (KPIs, Breaking News, Trending Now, category/asset filters, search, pagination) |
| `GET` | `/admin/crypto-news/stories/{story_id}` | `viewer` | Story detail page (scores breakdown, SVG trend chart, provenance table, evidence links, editorial & content/video actions) |
| `GET` | `/admin/crypto-news/sources` | `viewer` | Source list, health diagnostics, and admin controls (add, toggle, test, ingest) |

## Error Handling
- Invalid/private/SSRF feed URLs return HTTP `400`.
- Missing or cross-organization IDs return HTTP `404`.
- Attempts to generate content or video from `disputed` or `archived` stories return HTTP `400`.
- Internal stack traces and credentials are never returned in API responses.
