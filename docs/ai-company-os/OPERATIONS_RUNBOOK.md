# Operations runbook

Everything here is in the admin under **AI Company** (`/admin/company`).

## Each day

1. Overview: decide waiting approvals, and answer tasks that need a person.
2. Overview also shows stops and settings that need fixing.
3. Intelligence shows spend, Engineering shows provider health, and SaaS operations shows when the event feed was
   last read.

## Common problems

| You see | Likely cause | Do this |
|---|---|---|
| "The AI Company is switched off" | `AGENT_RUNTIME_ENABLED` is false | Expected until you turn it on |
| Tasks stay `queued` | `AGENT_EXECUTION_ENABLED` is false, a stop is on, or no worker is running | Check Configuration, then the job queue |
| "No model provider is configured" | No key is set | Add one in Content pipeline, Setup |
| A provider is paused | Four failures in a row | It retries after five minutes. If it repeats, read the error on Engineering |
| A task stopped on a budget | The run, task, agent, department or company limit | Raise the limit or wait for the next day or month, then retry |
| "An outside action may have happened" | The connection dropped mid-action | Look at GitHub or the send queue, then retry with a note saying what you found |
| An approval expired | Nobody decided in time | Retry the task; it asks again |
| A figure says "not available" | The source is not connected or has no data | Read the reason beside it. It does not mean zero |
| SaaS cards say 401 | The two secrets differ, or a clock is more than 5 minutes off | Set both secrets to the same value |
| A task failed its check | The result lacked evidence or a criterion | Open it, read All checks, then retry with a note |

## Stop something

Use **Stop work** on the Configuration page: all agents, emergency mode, or one department, agent, tool, provider or
workflow. Give a reason. You can also turn off "Let agents run" in Setup. Work waits and continues later.

## Rotate a secret

- **Claude, xAI, GitHub, Razorpay:** create the new key, set it, check one task, then revoke the old one.
- **SaaS contract:** change both sides together. Requests fail in between and recover by themselves.

If a key may have leaked, revoke it first. Then look for its use in the provider's own log.

## Suspected misuse

1. Turn on emergency mode, or stop everything.
2. Open the task. The timeline, tool calls and approvals show what happened and who allowed it.
3. Keep the records. Do not delete rows.
4. Revoke the key of any tool involved.

## Data kept

| Data | Kept |
|---|---|
| Tasks, approvals, owners, checks and spend | Always |
| Tool arguments, tool results and step detail | `AGENT_RETENTION_DAYS`, 180 by default |
| A run's working conversation | Until the daily clean-up after it ends |
| Memory | Until it expires or is rejected |

## n8n

n8n is pinned to `2.44.7` in `docker-compose.lean.yml`. It ran as `latest` before, so the deployment of 2 January 2027
recreated it, possibly with an older version than the one that was running. Check it once on the server:

```bash
docker logs --tail 50 app-n8n-1
```

It is healthy if the log ends with the editor address and has no migration error. If it reports a database newer than
the program, set the image to the version that ran before; do not restore the database first. The deployment saved a dump
of every database in `/srv/vq/app/backups`.
