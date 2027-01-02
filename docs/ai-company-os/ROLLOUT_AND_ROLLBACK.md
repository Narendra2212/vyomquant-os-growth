# Rollout and rollback

Everything is off by default. Each step below is a separate decision, and the earlier steps keep working without the
later ones. Set them in Content pipeline, **Setup**, where they work within a minute. A setting that is not there goes in
the server's environment, followed by a restart.

**A push to `main` deploys Growth OS to production.** Try each step on staging or a local copy first.

## Steps

| Step | Set | Then check |
|---|---|---|
| 0. Code only | Nothing | The AI Company pages open and say it is off. The rest of the app is unchanged |
| 1. Planning | `AGENT_RUNTIME_ENABLED=true` | A request becomes a task with the right agent, and waits |
| 2. Agents run | `ANTHROPIC_API_KEY`, `AGENT_EXECUTION_ENABLED=true`, a small `AGENT_DAILY_BUDGET_USD` | Run the safety evaluations, then one low-risk task. Read its evidence and cost |
| 3. SaaS reads | See [SAAS_INTEGRATION.md](SAAS_INTEGRATION.md) | SaaS operations shows figures that match the SaaS |
| 4. GitHub | `GITHUB_AGENT_TOKEN`, `GITHUB_AGENT_REPOSITORIES` | A test issue waits for approval, then appears once |
| 5. Payments, read only | `RAZORPAY_READ_KEY_ID`, `RAZORPAY_READ_KEY_SECRET` | The comparison matches the dashboard |
| 6. Schedules and events | `AGENT_SCHEDULES_ENABLED=true` | The daily briefing arrives at 03:00 UTC |

Spend a week at each of steps 2 and 6 before going on. Keep `AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS=true`.

For GitHub, create a fine-grained token for the chosen repositories with contents, issues and pull requests only. Protect
the default branch, so that a person must merge.

**Razorpay keys are not read-only.** Razorpay may not offer a key limited to reading. The code sends only GET requests,
but the key itself could do more, so leave step 5 out unless you accept that.

## Rollback

| To undo | Do |
|---|---|
| One agent, tool, provider or workflow | Stop it on the Configuration page |
| All agent work | `AGENT_EXECUTION_ENABLED=false` |
| The whole feature | `AGENT_RUNTIME_ENABLED=false` |
| The code | Revert the merge on `main`, which deploys again |
| The SaaS connection | Unset `GROWTH_API_READ_SECRET`. To remove it, run `rollback/096_growth_service_contract_rollback.sql` |

Leave the `agent_*` tables in place when you revert the code: older code ignores them, and they hold the record of
approvals. Nothing else in the database was changed.
