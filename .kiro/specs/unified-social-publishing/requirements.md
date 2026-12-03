# Unified Social Publishing — Requirements

Extends the existing VyomQuant Growth OS publishing path so one reviewable content item can be
published to **many destinations on many platforms**: Reddit, X, Discord and Telegram.

## Scope boundary

This feature adds platform adapters, a destination model and an operator surface. It adds no
second backend, no second database, no second scheduler, no second approval queue and no second
publishing gate. Specifically it reuses:

| Concern | Existing module | Rule |
|---|---|---|
| Approval gate | `growth_api/app/publishing.py` | the only writer of `social_approvals`; nothing publishes without a row |
| Compliance | `growth_api/app/compliance.py` | mandatory, run at creation and again at approval, never bypassed |
| Durable jobs | `growth_api/app/jobs.py` | PostgreSQL queue, `@jobs.handler`, no Redis/Celery/APScheduler/Temporal |
| Scheduling | n8n → `POST /jobs/run`, plus `app/worker.py` | n8n remains the only scheduler |
| Platform limits | `growth_api/app/media.py` `PLATFORM_SPECS` | one table of limits, read never hard-coded |
| Media | `growth_api/app/media.py` + `media_assets` | one library, one source of truth |
| Binary storage | `growth_api/app/storage.py` | keys are derived, never supplied |
| Existing adapters | `growth_api/app/connectors.py` | Telegram, Reddit and X keep working unchanged |
| Identity | `auth.py` roles, `orgs.require_org()` | org id from the session, never a parameter |
| Secret hygiene | `safe.py` redaction | no credential in a log, a page or an error |

### What this feature does *not* do

- It does not install Postiz or Post4U, in whole or in part.
- It does not replace PostgreSQL, the job queue, n8n or the approval workflow.
- It does not create duplicate account records or a second approval system.
- It does not open a Discord gateway connection or request privileged gateway intents.
- It does not use browser automation to work around an API limit, a CAPTCHA or a platform rule.

## 1. The destination model

1.1 A **social account** is a credential and an identity: a bot, an authorised user, an app
registration. It is a row in the existing `social_accounts` table.

1.2 A **destination** is a place that account can publish to: a channel, a group, a subreddit, a
webhook. One account has many destinations.

1.3 The split exists because permission is a property of the place, not of the credential: one
bot token may be an administrator of one channel and a muted member of the next.

1.4 One content item may reach several destinations on one platform, and must reach no destination
twice. The duplicate-publication guard is enforced by a unique index, not by caller discipline.

1.5 Every destination row carries `org_id`, and every query reading one carries an `org_id`
predicate taken from the authenticated session.

1.6 A destination created before this feature existed carries no destination id and continues to
publish through the single-account path in `connectors.py`, unchanged.

## 2. Credential storage

2.1 A credential that cannot be an environment variable — a per-channel Discord webhook URL, a
per-organisation bot token, an OAuth refresh token — is stored encrypted at rest.

2.2 Encryption is authenticated, so a tampered value fails to decrypt rather than decrypting to
something else.

2.3 The key lives in the environment, sourced from AWS SSM Parameter Store as a SecureString. It
is never stored in the database, never logged and never defaulted.

2.4 With no key configured, storing a credential is **refused**. Nothing falls back to plaintext,
and no caller may treat the refusal as a reason to store the secret another way.

2.5 Key rotation is supported through a two-key window: a previous key continues to decrypt while
a new key encrypts, so no row has to be re-encrypted before the restart that rotates the key.

2.6 Stored ciphertext declares its scheme, so a later scheme change does not have to infer the
format of existing rows.

2.7 A stored credential is never rendered back to a page in full. An operator distinguishes two
stored webhooks by a non-reversible fingerprint.

## 3. Provider adapters

3.1 Each platform has an adapter that reports: whether it is configured, which integration mode
is actually active, whether a given destination can be posted to, and the result of a publish.

3.2 An adapter is only ever reached from `publishing.publish_target`, which has already
established that the target is approved, compliant and claimed.

3.3 A publish is recorded as successful **only** when the platform returns an identifier for the
created post. An adapter that cannot confirm returns no identifier and an error explaining why;
it never invents one.

3.4 An adapter distinguishes a **permanent** failure, which must not be retried automatically,
from a **transient** one, which may be. Text over a platform's limit is permanent; a 500 is not.

3.5 Where a platform returns rate-limit timing, the adapter carries that timing rather than
guessing at it. A rate limit never results in an immediate retry.

3.6 Every failure produces a sentence naming the platform, the cause and the operator's next
step, and containing no credential.

3.7 Each platform is disabled by default. Installing this feature changes no publishing
behaviour until a platform is explicitly switched on.

## 4. Reddit

4.1 The adapter reports which integration mode is genuinely active and never implies a capability
it does not have. It must not claim that Devvit provides general cross-subreddit posting.

4.2 Reddit publishing stays disabled until the organisation's Data API access and commercial-use
position have been verified against current official terms at implementation time. Prior working
integrations are not evidence of current permission.

4.3 Where no authorised publishing route exists, Reddit is marked unavailable and the content is
offered as a manual-ready export. It is never silently dropped.

4.4 A subreddit destination records the community's rules: rules URL, allowed content types,
posting frequency, whether promotional posts are permitted, whether moderator approval is
required, the guidelines text and when they were last reviewed.

4.5 Before a promotional post reaches a community, a **named person** has confirmed that the
account is permitted to post there. Membership is not permission; the confirmation is a stored
who-and-when, not a boolean.

4.6 Posting the same or substantially similar promotional text to several communities is refused
as mass cross-posting. Per-community copy is the supported path.

4.7 Re-posting text already published to one community is refused as duplicate content.

4.8 No browser login, CAPTCHA solving, anti-bot evasion or private endpoint is used.

## 5. X

5.1 OAuth 2.0 with PKCE, with tokens stored under requirement 2.

5.2 Text, image and video posts within the platform's current documented limits.

5.3 Thread publishing splits content into valid posts, preserves order, publishes the head, then
replies to it in sequence, recording every post identifier.

5.4 A partially published thread resumes by publishing **only** the missing posts. A retry never
duplicates a post that already exists.

5.5 Per-post cost is tracked against a configured rate. An unpriced post is refused rather than
sent, so the application never spends money it cannot report. The rate is configuration, never a
hardcoded claim about current pricing.

## 6. Discord

6.1 Two connection modes, both over REST: an incoming webhook, and an authorised bot.

6.2 A webhook posts to exactly one channel, which is what makes it the safer credential. Its URL
is stored under requirement 2 and never rendered in full after configuration.

6.3 A webhook publish requests the created message from Discord, because a webhook post otherwise
returns no content and no publication could honestly be confirmed.

6.4 Bot mode checks the channel and reports a permission refusal distinctly from a credential
refusal, because those are different jobs for the operator.

6.5 The two modes are matched explicitly. A destination left on the generic default is reported as
misconfigured rather than being treated as either mode.

6.6 Rate-limit timing comes from Discord's own response body or headers.

6.7 Different campaign content is supported per server and per channel.

## 7. Telegram

7.1 Bot API, with connection verified through `getMe`.

7.2 Several authorised destinations per bot: channels, groups and communities.

7.3 For a channel, the bot's permission to post is verified rather than assumed.

7.4 Text, photo, video and media-group messages, with correct MarkdownV2 or HTML escaping.

7.5 Bot tokens are stored under requirement 2 and never exposed through the frontend.

## 8. Composition and validation

8.1 One master brief produces per-destination content: text, title, link, media, call to action.

8.2 An identical cross-post is not the default. Per-destination copy is.

8.3 Each destination's content is validated against that platform's character limits, link rules,
media rules, formatting rules and required disclosures before it can be approved.

8.4 Every destination has its own preview, and every per-destination version is editable.

8.5 Copying a master post into destinations is offered, and still requires per-platform validation
and approval.

## 9. Scheduling and jobs

9.1 The PostgreSQL job queue remains the source of truth. Job types cover publishing, thread
publishing, media upload, retry, account health and analytics sync.

9.2 A multi-platform campaign is one parent content item with one record per destination.

9.3 One destination failing does not undo, re-publish or hide a sibling's success.

9.4 Jobs carry idempotency keys. Before publishing, the system checks that the content exists, the
actor has permission, compliance passed, the required approval exists, the account is connected,
the destination is valid and permitted, the schedule is due, and the item has not already been
published.

9.5 Rescheduling updates the existing job or enqueues a new idempotent one. It never leaves a
duplicate job scheduled.

9.6 Times are handled in the configured organisation timezone.

## 10. Approval and compliance

10.1 Every destination passes through the existing approval gate. There is no second gate and no
path that bypasses the first.

10.2 The existing compliance module runs over the shared body and over per-destination text.
Guaranteed-profit claims, guaranteed returns, risk-free claims, fabricated win rates, fabricated
testimonials and fabricated statistics are refused. Required crypto-risk disclosures are retained.

10.3 Per-platform anti-spam rules are enforced: Reddit per requirement 4, X's automation and spam
policies, and for Discord and Telegram, restriction to explicitly authorised destinations with
frequency and permission rules.

10.4 A configurable campaign frequency policy applies per destination.

## 11. Status and error handling

11.1 A unified status vocabulary across destinations, preserving each platform's own response
metadata.

11.2 Each destination records platform, account, destination, provider request id, platform post
id, published URL, status, retry count, last error, published timestamp and scheduled timestamp.

11.3 On partial failure, successful destinations stay successful, only failed destinations are
retried, and the full campaign history is preserved.

## 12. Analytics

12.1 Platform metrics are collected only where the platform's API and the granted permissions
support them.

12.2 An unavailable metric is rendered as unavailable and never as zero. No metric is fabricated.

12.3 First-party funnel metrics — link clicks, sessions, registrations, trial starts, paid
subscriptions — are tracked through the existing campaign attribution.

12.4 UTM parameters carry the origin platform and account into attribution.

## 13. Organisation isolation and access

13.1 Every account, destination, item, target and analytics row is scoped to an organisation.

13.2 The organisation is read from the authenticated session. A request field naming an
organisation is never the authority for access.

13.3 Write endpoints require the appropriate role. Publishing to a public channel is gated at a
higher rank than approving an outreach email.

13.4 OAuth callbacks verify state and are protected against CSRF.

## 14. Honesty of reporting

14.1 A placeholder integration is never described as complete.

14.2 A platform that has not been exercised against its live API is reported as unverified rather
than working.

14.3 The dashboard's "not connected" and "not configured" states are read from live configuration,
not hard-coded.

## 15. Deployment

15.1 Migrations are additive, idempotent, numbered in the existing convention and safe to rerun,
because `migrate.run()` executes every file on every startup.

15.2 Where a previously stated schema rule must change, the file stating it is updated rather than
left to contradict the new one — a re-executed migration that asserts a dropped constraint takes
the application down at boot.

15.3 No production deployment proceeds without a verified, non-empty database backup and a tested
rollback path.
