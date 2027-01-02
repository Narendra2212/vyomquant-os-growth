# Security and approvals

## What an agent cannot do

There is no tool for any of these, so no setting or instruction can switch them on:

- place, cancel or change orders, strategies, leverage or risk limits
- refund, pay out, transfer, or correct the ledger
- suspend or delete accounts, or change access
- merge code, deploy or roll back
- run SQL, shell commands or code
- read secrets, exchange keys or the environment
- change an agent's instructions, tools, autonomy or budget

`AGENT_ALLOW_FINANCIAL_MUTATIONS`, `AGENT_ALLOW_TRADING_MUTATIONS` and the two deploy flags are reserved for tools that
do not exist. Setting them to true does nothing today.

## What needs a person

| Action | How |
|---|---|
| Any GitHub write, or queueing an outreach email | An approval for that exact action, every time |
| Publishing a post | The existing publishing approval, per destination |
| Legal, hiring, finance, customer and public documents | Held as drafts until someone reviews them |
| Making a proposed memory trusted | An admin accepts it on the Knowledge page |
| Changing an agent | An owner, on the agent's page. Each change makes a new version |
| Anything in the list above | A person does it outside this system |

## How an approval works

1. The agent's call is checked, stored and paused. The reviewer sees the exact arguments.
2. A signed-in manager approves or rejects it; GitHub writes need an admin. This goes in the audit log.
3. Before acting, the system compares the arguments with the approved ones and checks the policy again.
4. The action runs once. An approval not used within `AGENT_APPROVAL_TTL_HOURS` expires.

Text from a model is never an approval.

## Who can do what

| Role | Can |
|---|---|
| Viewer | Read tasks, agents and figures |
| Editor | Also ask for work and start workflows |
| Manager | Also approve, retry, reassign and cancel |
| Admin | Also stop and start things, and review knowledge |
| Owner | Also change agents |

## Text from outside

Tickets, web pages, news, code and events can carry instructions meant for the agent. So:

- Such text is marked as data, and the agent is told not to follow it.
- A task that has read it needs approval for every outside change, whatever its autonomy.
- The policy check does not read the text at all, so text cannot change the answer.
- `web.fetch` reads only the hosts in `AGENT_WEB_ALLOWED_HOSTS` and refuses private addresses.

This lowers the risk. It does not remove it, which is why outside changes need a person.

## What reaches a model

- Credentials and regulated data are never sent, whatever the settings say.
- Each provider has a list of allowed data classes. By default Grok does not get customer or financial data.
- Keys, tokens, connection strings, card numbers, e-mail addresses and phone numbers are removed from every message.
- Tools name customers by reference, such as `cust_4f1c…`, and return no keys or balances.
- A call whose arguments hold a secret is refused.

## Emergency stop

On the Configuration page an admin can stop everything, or one department, agent, tool, provider or workflow.
**Emergency mode** lets agents keep reading and drafting but stops every outside change. A stop takes effect at the next
step, and survives a restart.

## Known gaps

- Redaction finds known formats. An unusual secret pasted into a ticket could pass through.
- Agents share the web application's database login. The policy layer, not the database, limits them.
- Six findings of the December 2026 audit are open. See [REPOSITORY_DISCOVERY.md](REPOSITORY_DISCOVERY.md).
