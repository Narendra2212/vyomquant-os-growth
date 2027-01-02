# Implementation checklist

Last updated 2 January 2027. "Done" means built and tested here, not used in production.

## By phase

- [x] **0. Discovery.** Both repositories read, baseline tests recorded
- [x] **1. Foundation.** Tables, lifecycle, runs, leases, policy, approvals, budgets, redaction, both providers
- [x] **2. Workforce and command centre.** 52 agents, routing, 15 pages, JSON API
- [x] **3. Engineering and SaaS.** GitHub tools, defect, incident, feature and bug workflows, SaaS contract on both sides
- [x] **4. Growth, sales, finance, marketing.** Tools over the existing modules, six workflows
- [x] **5. Legal, HR, BI, executive rhythm.** Drafts held for review, briefings, reports
- [x] **6. Hardening.** Migration, permission, injection, crash and budget tests; evaluations; these documents

## Connections

| Connection | State |
|---|---|
| Growth OS's own data | Working |
| Claude, Grok | Adapters tested with simulated replies. Never called for real |
| SaaS contract | Tested between both programs locally. SaaS side not merged or deployed |
| GitHub, Razorpay, web pages | Tested with simulated replies. Need settings |
| AWS | Declared only. No adapter |
| Email sending, social publishing | Existing modules, behind their existing approvals |

## Not done

| Item | Needs |
|---|---|
| A real model call and a played evaluation | A provider key and permission to spend |
| Check of xAI's current API documentation | Access to `docs.x.ai` |
| SaaS contract live | Merge, migration 096 and a shared secret |
| AWS status, alarms, costs, logs | A read-only role and an adapter |
| An actual staging rollout | A staging environment |
| Audit findings 4b, 5, 6, 8, 9, 10 | Changes in AWS, IAM and Dockerfiles by someone with access |
| A database login for agents alone | A new role and a second connection pool |
| Load test with many agents at once | A staging environment |

## Older test problems

Both were there before this work and were left alone:

- `test_crypto_news_integration.py` fails now and then, in one of three runs on the original code. The first test counts
  one independent source instead of two, and four others then fail. Run it again before looking for a new cause.
- `test_blog_answer_first.py` fails when it is the first file to use an empty database. It passes in the full suite.
