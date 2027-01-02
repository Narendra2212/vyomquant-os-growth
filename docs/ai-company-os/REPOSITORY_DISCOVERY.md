# Repository discovery

What was found before the build, on 1 January 2027, and how the two systems connect.

## Repositories

| | Growth OS (`vyomquant-os-growth`) | SaaS (`vyomquant-saas`) |
|---|---|---|
| Starting commit | `87614dc` on `main`, clean tree | `1e58528` on `main`, clean tree |
| Work branch | `claude/charming-clarke-c8x4x3` | `claude/charming-clarke-c8x4x3` |
| Language | Python 3.12 in CI | Python 3.11 in CI |
| Stack | FastAPI, psycopg 3, PostgreSQL 16, server-rendered HTML | FastAPI `backend_app`, Supabase (PostgREST), React and Tauri clients |
| Entry point | `growth_api/app/main.py` | `backend_app/main.py` |
| Migrations | Every file in `growth_api/app/sql/` runs at each start, so each must be repeatable | Numbered files in `backend_app/migrations/`, each with a rollback |
| Tests | `pytest` against a real PostgreSQL | `pytest`; some need `AERORA_TEST_DATABASE_URL` |
| Deployment | A push to `main` runs `.github/workflows/deploy.yml`, which deploys to production | Pipelines in `.github/workflows/` |

## Reused, not replaced

| Existing part | Used for |
|---|---|
| `tasks` and its history | The one task system. `agent_tasks` adds a row beside a task; it is not a second board |
| `jobs.py` | Runs agents, retries them and recovers lost leases |
| `auth.py` | Sessions, the five roles and the audit log |
| `llm.py` | Known Grok rates |
| `publishing.py`, `compliance.py` | Every post still passes the same gate and approval |
| CRM, outreach, product events, ledger, reconciliation, crypto news, blog | Read through tools, with their own rules kept |
| n8n | Unchanged. It schedules the jobs it already had |

## What was missing

- No agent runtime, tool policy, approval record or model budget.
- No Claude integration. Grok was used for content only.
- No authenticated API between the two systems. The SaaS sent product events and offered read-only ledger views.
- The SaaS has no event emitter, so there was nothing to subscribe to.
- `n8nio/n8n` ran as `latest`, so a redeploy could change its version silently.

## What connects the two systems

| Contract | Direction | State |
|---|---|---|
| Product events, signed with `PRODUCT_WEBHOOK_SECRET` | SaaS to Growth | Existed. Unchanged |
| Read-only ledger views | Growth reads | Existed. Used by `finance.compare_saas` |
| Growth contract v1, signed, read only | Growth reads | New on both sides. See [SAAS_INTEGRATION.md](SAAS_INTEGRATION.md) |

## Limits of this work

- No provider key was available, so no real Claude or Grok call was made.
- `docs.x.ai` could not be reached. The Grok request format follows the code already used here; it was not checked
  against xAI's current documentation.
- No production system, cloud account, payment gateway or exchange was accessed.
- Six findings of the [December 2026 security audit](../security-audit-2026-12.md) are still open: 4b, 5, 6, 8, 9
  and 10. They need changes in AWS, IAM and the Dockerfiles. The Engineering page tracks them.
