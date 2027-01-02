# Architecture

The AI company runs inside Growth OS: same process, database, sign-in and job queue.

```
 person / schedule / SaaS event / alert
                 |
        service.py, workflows/        classify, choose the agent, create tasks
                 |
        tasks + agent_tasks           one task, one current agent instance
                 |
        jobs.py -> runtime.py         one leased run, saved after every step
            |                 |
   model_router.py     tool_executor.py
   Claude or Grok      policy -> approval -> tool -> record
            |                 |
        evaluator.py          checks the result
                 |
   completed / partially completed / needs a person
```

## Main parts

All paths are under `growth_api/app/agents/`.

| Part | Job |
|---|---|
| `definitions.py`, `registry.py` | The 52 agents as shipped, and their saved, versioned settings |
| `task_instances.py`, `lifecycle.py` | Create tasks and owners; the only place a task's state changes |
| `orchestrator.py`, `worker.py` | Queue runs, wake parents, time out, recover, schedule |
| `runtime.py` | One run: ask the model, run tools, save a checkpoint, repeat |
| `model_router.py`, `providers/` | Choose a provider, fall back, pause one that keeps failing |
| `policy_engine.py`, `tool_registry.py`, `tool_executor.py`, `tools/` | What may run, and a record of everything that did |
| `approvals.py` | A person's decision, tied to one exact action |
| `evaluator.py`, `evaluations/` | Check results; test the agents themselves |
| `privacy.py`, `cost_manager.py`, `memory.py` | Redaction and data classes; budgets; reviewed knowledge |
| `workflows/`, `feed.py` | The 18 workflows, what starts them, and the SaaS event feed |
| `observability.py`, `api/` | Figures with their sources; JSON API and pages |

## Rules the code enforces

1. A task has one current agent instance, and an instance has at most one live run. Unique indexes hold both.
2. A task is `completed` only after a passing check, or when a named person vouches for it.
3. A tool runs only if the policy allows it at that moment. The model is never asked whether it may.
4. An approval covers one action with exact arguments. If they change, it no longer applies.
5. An outside change whose outcome is unknown is not repeated. A person settles it first.
6. Agents have no tool that changes their own instructions, tools, autonomy or budget.

## Data

`050_agent_os.sql` adds 19 tables, all starting with `agent_`. It adds only; it can run any number of times.

| Group | Tables |
|---|---|
| Agents and policy | `agent_definitions`, `agent_definition_versions`, `agent_policy_versions`, `agent_kill_switches` |
| Work | `agent_workflow_runs`, `agent_tasks`, `agent_instances`, `agent_assignments`, `agent_runs`, `agent_run_steps`, `agent_events` |
| Control | `agent_approvals`, `agent_tool_calls`, `agent_evaluations` |
| Knowledge and output | `agent_memory_items`, `agent_artifacts` |
| Providers and feed | `agent_provider_usage`, `agent_provider_health`, `agent_feed_cursors` |

## API

Every route needs a signed-in person. Writes check the role and the request's origin.

| Route | Lowest role |
|---|---|
| `GET /api/agents`, `/api/agents/{key}`, `/api/agent-runs`, `/api/agent-tasks`, `/api/agent-tools`, `/api/agent-metrics`, `/api/company/overview`, `/api/company/workflows` | Viewer |
| `POST /api/agent-tasks`, `/api/company/command`, `/api/company/workflows/{key}` | Editor |
| `GET /api/approvals`, `/api/agent-usage`; `POST /api/agent-tasks/{id}/cancel`, `/retry`, `/reassign` | Manager |
| `POST /api/approvals/{id}/decision` | Manager, or higher if the approval says so |
| `POST /api/company/switches` | Admin |
| `PATCH /api/agents/{key}` | Owner |
