# SaaS integration

The SaaS stays the system of record for accounts, subscriptions, exchange connections, strategies and trading. Growth OS
reads it through a signed contract and cannot change anything in it.

The full contract is `docs/GROWTH_SERVICE_CONTRACT.md` in `vyomquant-saas`, on branch `claude/charming-clarke-c8x4x3`.

## State

| Part | State |
|---|---|
| Growth client and tools (`tools/saas_client.py`, `tools/saas.py`) | Built and tested |
| SaaS routes, signature check and migration 096 | Built and tested. **Not merged or deployed** |
| Both together | Tested over HTTP on one machine, with a test database |
| Production | Not connected. Pages and agents show "not available" |

## Connecting them

1. Merge the SaaS branch and apply migration `096_growth_service_contract.sql`.
2. Create one secret: `openssl rand -hex 32`.
3. Set it as `GROWTH_API_READ_SECRET` in the SaaS and `SAAS_API_READ_SECRET` in Growth OS.
4. Set `SAAS_API_BASE_URL` in Growth OS to the SaaS API's https address.
5. Restart whatever you changed in an environment file, then open the SaaS operations page. The four cards should show figures.

## Events

With `AGENT_SCHEDULES_ENABLED=true`, Growth reads the event feed.

| Event | Starts | At most |
|---|---|---|
| `support_ticket.created` | Customer defect | Once a ticket |
| `deployment.failed`, live only | Trading incident | Once a day for each exchange |
| `payment_event.stuck` | Payment discrepancy | Once a day |

The SaaS has no event emitter. The feed is read from its stored rows, starts from the moment it is first read, and can
repeat an event. Growth ignores repeats. A deployment that fails while starting may be missed; the summary still counts
it.

## What is never shared

Exchange keys, balances, passwords, e-mail addresses in replies, and payment references. To look up an account, Growth
sends the SaaS an address the SaaS already holds and gets an id back. Agents see only a reference.
