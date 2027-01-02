# Claude and Grok

Set a key in Content pipeline, **Setup**, where it is stored encrypted and works within a minute, or in the server's
environment, followed by a restart. A key is never shown again, logged or returned.

## Settings

| Setting | Meaning |
|---|---|
| `ANTHROPIC_API_KEY` | Claude |
| `XAI_API_KEY` | Grok. Already used for content |
| `ANTHROPIC_DEFAULT_*_MODEL`, `XAI_DEFAULT_*_MODEL` | The model for each tier |
| `AGENT_ANTHROPIC_DATA_CLASSES`, `AGENT_XAI_DATA_CLASSES` | Which data each may receive |
| `AGENT_DAILY_BUDGET_USD`, `AGENT_MONTHLY_BUDGET_USD` | Company limits. The daily one also caps each department |
| `AGENT_DEFAULT_RUN_BUDGET_USD` | Limit for one run without its own |

One key is enough. With one provider, reviews use the same provider as the work.

| Tier | Claude | Grok |
|---|---|---|
| Fast | `claude-haiku-5-5` | `grok-4.20-0309-non-reasoning` |
| Balanced | `claude-sonnet-5-6` | `grok-4.3` |
| Reasoning, and independent review | `claude-opus-5-6` | `grok-4.7` |

## Before you use Claude

- **Data retention.** Claude Opus 5.6 needs 30-day data retention at Anthropic. An organisation with zero retention
  gets an error; set `ANTHROPIC_DEFAULT_REASONING_MODEL=claude-opus-5-5` instead.
- **Refusals.** If a model declines a request on safety grounds, Anthropic may answer with another Claude model. This is
  on where the model supports it. The usage record shows the model that answered.

## How a provider is chosen

1. The agent's definition lists its providers in order.
2. One is skipped if it is switched off, has no key, keeps failing, or may not receive the task's data.
3. If a call fails in a way the other provider could survive, the next one is tried.
4. If none is left, the task waits or fails with the reason. No text is made up in its place.

A provider that fails four times in a row is paused for five minutes.

## Cost

Cost is the provider's own figure when it gives one. Otherwise it is estimated from published rates read in December
2026, and marked as estimated. A model with no known rate counts at the highest known rate, so it cannot slip past a
budget. Budgets are checked before each call, so the last call can pass a limit by its own cost.

## What was tested

Both adapters were tested through their real SDKs against recorded-shape replies. **No live call has been made.** xAI's
documentation site could not be reached, so check Grok with one small task before relying on it.

## Testing the agents

List and check the cases, free:

```bash
python scripts/eval_agents.py
```

Play them on the real model. This costs money and stops at the limit:

```bash
python scripts/eval_agents.py --live --max-usd 1
```

Add `--provider xai`, `--suite safety` or `--agent KEY` to narrow it. Run it before changing a model or an agent's
instructions.
