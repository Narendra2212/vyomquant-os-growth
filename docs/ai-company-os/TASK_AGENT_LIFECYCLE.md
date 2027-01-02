# Tasks and agents

## Four things with different names

| Thing | What it is | Example |
|---|---|---|
| Definition | A kind of agent, with a mission, tools and limits | Billing Support |
| Task | One piece of work, on the shared task board | Explain invoice 1042 |
| Instance | The one agent made for that task. It has its own id and keeps the definition version it started with | `42cc0f96…` |
| Run | One attempt by that instance | Attempt 2 |

Two tasks never share an instance, even when the same definition does both. When a task is split, each part that can
be acted on separately becomes a child task with its own instance. Database indexes enforce one current instance a
task and one live run an instance.

Reassigning a task ends the old instance and creates a new one. The old one, its runs and the reason stay on record.

## States

| State | Meaning | Status on the board |
|---|---|---|
| `created`, `classified` | Being set up | Draft |
| `assigned`, `queued` | Has an owner and waits for a worker | Accepted |
| `planning`, `executing`, `verifying` | Being worked on, then checked | In progress |
| `awaiting_approval` | A person must decide on one action | On hold |
| `retry_wait` | Will try again by itself | On hold |
| `blocked` | Waits for another task or a child task | Blocked |
| `needs_human` | The agent asked a question, ran out of budget or steps, or something needs checking | Blocked |
| `completed` | Passed its check | Approved |
| `partially_completed` | Some criteria were not met | Submitted for review |
| `failed` | Gave up | Rejected |
| `expired`, `cancelled` | Ended without a result | Cancelled |

`lifecycle.py` holds the allowed moves. Each move, its event and the board status are saved together.

## How a result is checked

Code checks every result first:

- It has the required shape and answers every acceptance criterion.
- Each fact names a source, and cited evidence matches a tool call, document or child task that really happened.
- No child task is open, and no outside action has an unknown outcome.

A second agent then reviews work that is high risk, or whose definition asks for it. It runs on the other provider when
that one is available and may receive the data. If no reviewer can answer, the result is not passed.

An agent that fails the check gets the problems back and may try again within its limits. A person can also complete a
waiting task by writing what they checked; the record names them.

## When something goes wrong

| What happens | What the system does |
|---|---|
| The worker stops mid-run | The lease ends after 12 minutes and the run continues from its last saved step |
| A provider fails | It retries, then uses the other provider if the data may go there |
| A run fails for a passing reason | It waits and retries, up to `AGENT_MAX_ATTEMPTS` |
| An outside action has an unknown outcome | The task goes to a person. It can be retried only with a note saying what they found |
| The deadline passes | The task expires |
| A budget runs out | The task goes to a person, who can retry it. That adds one run's budget to a task that used up its own |
| The same request arrives twice | The second returns the first task |

## Limits

`AGENT_MAX_CHILD_DEPTH` and `AGENT_MAX_CHILDREN_PER_TASK` stop runaway delegation. A parent's budget covers its
children. Each run has limits on turns, tool calls, time and money.
