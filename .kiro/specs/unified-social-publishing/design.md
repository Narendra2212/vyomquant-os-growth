# Unified Social Publishing — Design

## 1. Where this sits

```
 media library ──┐
 content studio ─┼──► social_content_items ──► social_platform_targets ──► provider adapter ──► platform
 Veo / creative ─┘        (one item)              (one per destination)
                              │                        │
                       compliance.check()        social_destinations
                              │                   (the place + its rules)
                       social_approvals
                       (immutable decisions)
```

`publishing.py` owns the middle of that diagram and is unchanged by this feature except for one
line. Its docstring states the governing rule — "the gate is the product" — and this design does
not weaken it. An adapter is reachable only from `publishing.publish_target`, which has already:

1. refused any target whose status is not `approved` or `scheduled`;
2. run `compliance.check()` at creation and again at approval;
3. claimed the target row in the same `UPDATE` that moves it to `publishing`, which is the
   duplicate-publication guard.

Adapters cannot publish. They carry out a publication the gate already authorised.

### The one line that changed in `publishing.py`

`create_item` inserted with `ON CONFLICT (item_id, platform) DO NOTHING`. That clause infers a
unique index by matching its definition, and the index it matched no longer exists (§3). It now
reads `ON CONFLICT (item_id, platform, COALESCE(destination_id, 0)) DO NOTHING`. Without the
change, every call raises `InvalidColumnReference: there is no unique or exclusion constraint
matching the ON CONFLICT specification` — which is how this was found, rather than by reasoning.

## 2. Account versus destination

| | `social_accounts` | `social_destinations` |
|---|---|---|
| Answers | *who* publishes | *where* it goes |
| Holds | credential, identity, brand positioning | place id, permissions, community rules |
| Cardinality | one per platform identity | many per account |
| Example | the VyomQuant Algo bot | `#announcements` in the VyomQuant guild |

The split is not normalisation for its own sake. Permission is a property of the place: one Discord
bot token is an administrator of one channel and a muted member of the next; one Reddit account is
welcome in one subreddit and banned from another. A model with only accounts has to answer "can
this publish here" with a guess.

It also carries the three-identity marketing structure. `social_accounts` gains `identity_key`,
`audience`, `content_pillars`, `tone` and `posting_days`, so `vyomquant`, `vyomquant_tech` and
`vyomquant_algo` are three accounts with recorded positioning rather than three names in a
comment. `identity_key` is free text rather than a CHECK over the three current values: the set is
a marketing decision that will change, and a schema needing migration to add a fourth brand is a
schema that gets worked around.

## 3. The index change, and why it was not additive

015 established `UNIQUE (item_id, platform)`. That made the unit of destination the *platform*, so
one item could reach exactly one Telegram channel, one subreddit and one Discord channel. Four
things made that wrong at once: Telegram and Discord both fan out to many channels, Reddit fans out
to many subreddits with different rules, and the marketing structure uses three identities per
platform.

Modelling a four-channel campaign as four items was rejected: it would duplicate the review and
destroy the fact that one person approved one piece of content, which is exactly what
`social_approvals` exists to record.

The replacement is:

```sql
DROP INDEX IF EXISTS uq_social_targets_platform;
CREATE UNIQUE INDEX uq_social_targets_destination
  ON social_platform_targets (item_id, platform, COALESCE(destination_id, 0));
```

Three properties worth stating:

**`COALESCE(..., 0)` is load-bearing.** NULLs do not compare equal in a unique index. A plain
three-column index would let two targets both carry a NULL `destination_id` for one platform, and
the guard 015 was built around would be silently gone for every pre-existing row.

**`destination_id` is nullable, and that is the compatibility story.** Every target created before
this feature carries NULL and behaves exactly as before: `connectors.resolve_target_account`
resolves the platform's single connected account at publish time. `creative.py` and `veostudio.py`
keep calling `create_item` unchanged.

**015 had to be edited.** `migrate.run()` re-executes every file in `app/sql/` on every startup.
Once a second destination exists for one item and platform, a re-run of
`CREATE UNIQUE INDEX IF NOT EXISTS uq_social_targets_platform` raises on a duplicate key and takes
the application down at boot. The migrations in that directory are declarative and re-executed, not
a historical log, so the file stating the old rule is the place the rule is changed. The removed
line is replaced by a comment pointing at 023, so the next reader finds the rule rather than its
absence. This is the one deviation from "later files never change what an applied file means", and
it is a deliberate, documented one.

## 4. Credential encryption

`crypto.py`, Fernet (AES-128-CBC plus HMAC-SHA256) through `cryptography`.

```
plaintext ──encrypt──► "v1:<fernet token>" ──► social_destinations.secret_ciphertext
                                                social_accounts.token_ciphertext
```

| Decision | Choice | Why |
|---|---|---|
| Key location | `SOCIAL_SECRET_KEY` env, from SSM SecureString | how every other credential already arrives; never in the DB beside the ciphertext |
| No key | `encrypt()` raises, destination not created | a plaintext fallback is a column nobody can safely decrypt |
| Rotation | `SOCIAL_SECRET_KEY_PREVIOUS` also decrypts | no row must be re-encrypted before the restart |
| Scheme marker | `v1:` prefix | a later change need not infer the format of existing rows |
| Key build | per call, not cached at import | import must not fail on a host with no key; rotation without restart works |
| UI identity | SHA-256 of the *ciphertext*, 8 hex chars | identifies a row without the plaintext and without needing a key |

**Threat model, stated plainly.** This raises the cost of a database-only compromise: a stolen
dump, a backup on the wrong bucket. It is not a defence against a compromised application host,
which holds both the ciphertext and the key, and no key ceremony inside this process would make it
one.

`cryptography` moved from `requirements-worker.txt` to `requirements.txt`, because encryption runs
in the request path: a webhook URL is encrypted when an operator submits the connect form and
decrypted when a publish runs, both in the API process.

## 5. The provider contract

```python
Provider(key, label, publish, verify, readiness, modes, many_destinations)

publish(target, destination) -> {"external_post_id", "external_url", "draft_kind", "error"}
verify(destination)          -> Verdict(status, detail, permissions, metadata)
readiness()                  -> Readiness(ok, detail, mode)
```

`readiness().mode` exists because of Reddit: requirement 4.1 needs an adapter to report which
integration route is genuinely live, and a string the dashboard prints is harder to get wrong than
a comment nobody reads.

Two registries are written at startup, and the difference matters:

- `social.PROVIDERS` gets **every** provider, so the dashboard can say what a disabled platform
  still needs.
- `publishing.CONNECTORS` gets only the **enabled** ones, so `_dispatch_publish` renders a missing
  key as "no connector is configured" with that platform's own setup note — a better message for an
  unconfigured platform than a refusal from inside the provider.

This mirrors `connectors.register()`, which was previously never called from anywhere; both are now
wired into the FastAPI lifespan after `migrate.run()`, since a provider reads tables 023 adds.

### Permanent versus transient

The distinction decides whether a job retries, so it is structural rather than conventional:

| Failure | Shape | Outcome |
|---|---|---|
| Text over the limit, oversized attachment, missing bot token, wrong connection mode, unreadable stored credential | `return {"error": ...}` | target `failed`, **no retry** |
| HTTP 5xx, timeout, unreachable host, rate limit | `raise ConnectorError` | target `failed`, re-raised, job backoff retries |

`publishing.publish_target` already implements both halves: it records a returned error without
re-raising, and re-raises an exception after recording it.

## 6. Discord

Written against Discord's own documentation. **Not** adapted from Postiz, which is AGPL-3.0 and
therefore not a lawful source for a proprietary module; the endpoints, field names and limits are
facts stated in that documentation rather than expression copied from an implementation.

```
webhook mode:  POST <stored webhook URL>?wait=true
bot mode:      POST /api/v10/channels/{id}/messages   Authorization: Bot <token>
```

**`?wait=true` is the single most important detail.** A webhook POST returns `204 No Content` by
default: the message is created and Discord says nothing about it. `publish_target` records a
publication only when an adapter returns a post id, so without `wait=true` every Discord publish
would be recorded as a failure despite the message having been sent.

Both modes are REST. No gateway connection is opened and no privileged intents are requested,
because publishing only ever sends; the gateway exists to receive.

The two modes are matched **explicitly**, not with an `else`. An earlier version treated anything
that was not `webhook` as bot mode, so a destination left on the model-wide default of `api`
complained about a missing bot token and sent the operator to provision a credential they did not
need. Both `publish` and `verify` now name the real problem.

Media uses Discord's documented multipart shape: `payload_json` as its own part plus `files[n]`.

Rate limits: `retry_after` from the response body, falling back to `X-RateLimit-Reset-After`, then
to a floor of one second and a ceiling of 900. Never zero — a 429 answered instantly is how an
application earns a longer ban. Carried on `RateLimited`, a subclass of `ConnectorError` so
existing handling catches it without knowing about the subclass.

## 7. Reddit

Three capabilities kept separate so none implies another:

1. **Authorised Data API publishing**, where current terms permit it. Disabled by default and
   gated on `REDDIT_PUBLISH_ENABLED` plus a recorded commercial-approval status.
2. **Manual export**, when no authorised route exists. The content is prepared and offered, not
   dropped.
3. **Community configuration**, which is independent of either and always available.

`REDDIT_COMMERCIAL_APPROVAL_STATUS` is free text recording where the question actually stands
("not_requested", "pending", "approved_2026-01-31"). It is read and displayed, never inferred.

The adapter must never claim Devvit provides general cross-subreddit posting; Devvit has its own
application model, permissions and per-community installation requirements.

### The community gates

`social.destination_block()` answers "may this be published here, right now" in four parts, each
returning a sentence an operator can act on rather than a boolean:

1. the destination is verified;
2. a **named person** confirmed posting is permitted — stored as who-and-when, because "somebody
   ticked a box" is not an audit record, and because joining a subreddit is not permission to
   promote in it;
3. a promotional post is allowed in this community;
4. the frequency window since `last_posted_at` has elapsed.

`social.duplicate_block()` adds two anti-spam rules that fail for different reasons: the same text
already went *here* (re-posting), and the same text already went *elsewhere on this platform*
(mass cross-posting).

**Similarity is exact-match on the normalised body, deliberately.** That is a floor, not an
approximation of the real rule. A cheap exact check never produces a false accusation and is
therefore enforceable; the genuine judgement about "substantially similar" belongs to the human
reviewer the gate already requires. A fuzzy threshold here would block legitimate posts and give
false confidence about the ones it let through.

## 8. X threads

`social_platform_post_data` carries one row per post, keyed `(target_id, sequence)` with
`sequence` 0 for a single post or a thread head.

```
target ──┬── sequence 0 ── head post id
         ├── sequence 1 ── reply to 0
         └── sequence 2 ── reply to 1
```

The unique index on `(target_id, sequence)` is what makes a thread resumable without duplicating.
`social.record_post()` returns `None` instead of raising when the row exists, so a retry walks the
same sequence numbers, the posts already sent come back `None`, and only the missing ones are sent.
Requirement 5.4 is then a property of the schema rather than of the caller's care.

## 9. Database model

New in `023_social_destinations.sql`, all additive except the index swap in §3:

| Table | Purpose | Notes |
|---|---|---|
| `social_destinations` | one place an account can publish to | encrypted per-destination secret; community rules as columns, not JSONB, because each one gates a publish |
| `social_platform_post_data` | one row per published post | thread support and the provider's own response |
| `social_account_health` | append-only connection-check history | answers "when did this token start failing", which an overwritten column cannot |

Community rules are columns rather than keys in `metadata` because a gate that reads an optional
key out of a blob passes silently when the key is misspelled. Defaults are the restrictive answer:
`promotional_allowed` is false, so a promotional post is refused until somebody records otherwise.

`social_account_health.health_status` distinguishes `unconfigured` from `unreachable`: the first is
a missing credential and the operator's job, the second is the platform being down and nobody's.
Requirement 12.2's rule that an unavailable metric must not read as a zero applies to health too.

## 10. Publishing state machine

```
 draft ──► awaiting_review ──► approved ──► scheduled ──► publishing ──┬─► published
            ▲        │                                                 └─► failed ──┐
            └── changes_requested                                                   │
                                                                      retry ◄───────┘
                                                                   (transient only)
```

Per destination, never per item. The item's rollup — published, partially published, failed — is
**derived** from its targets by `publishing.rollup()` and never stored: a stored rollup needs a
writer, and a writer that marks an item published while a target is still retrying is lying about
something a reviewer is about to act on.

## 11. Security boundaries

| Boundary | Enforcement |
|---|---|
| Organisation | `orgs.require_org()` from the session; `org_id` in the SQL predicate, not checked afterwards |
| Account ownership | the account is re-read under the caller's `org_id` before a destination is attached to it |
| Role | `publishing.REVIEWER_ROLE` = `manager` for approval; write endpoints gated by `common.require_*` |
| Credentials at rest | `crypto.py`; no plaintext column exists to be written to by accident |
| Credentials in logs | `safe.FIRST_PARTY_SECRET_ENVS` gains both keys and every platform secret |
| Public client ids | deliberately **not** declared as secrets — they are browser-visible, and declaring one would scrub it from the log lines that explain a misconfigured redirect URI |

## 12. Deployment model

No new service, no new container, no new scheduler. One additive migration, one new dependency in
the API image, and `DISCORD_ENABLED=false` by default so deploying changes no behaviour.

Rollback is `git revert` of the application commit plus `DROP INDEX uq_social_targets_destination`
and recreation of `uq_social_targets_platform` — which is only safe while no item has two
destinations on one platform, and that is the condition the runbook checks before offering it.
