# Engagement, communities, API and client workspaces

## Comments inbox — Results → Comments (`/admin/social/inbox`)

Every 30 minutes (`INBOX_INTERVAL_MINUTES`) the app reads the comments on everything it published
in the last 14 days (`INBOX_DAYS`). You can reply from the inbox. The reply goes out from the
account that made the post, and it passes the same compliance check as a post.

Which platforms are read:

- **X:** reading replies uses recent search, which needs the paid Basic tier or higher. On the
  free tier the post shows an error and nothing breaks.
- **Bluesky, Mastodon, Threads, YouTube:** read and reply.
- **Facebook, Instagram:** read and reply. This needs the comment permissions on the Meta app.
- **Reddit:** read and reply. Reddit must be in API mode.
- **Telegram:** reply only.

## Plugs — Publish → Plugs (`/admin/social/plugs`)

A plug reads: "When a post reaches N likes, reposts, comments, views or score within D days, then
do one of these":

- **Repost it:** X, Bluesky, Mastodon and Threads.
- **Reply under it:** for example with a link.
- **Crosspost it to other destinations:** the new post waits in Review unless the owner ticked
  auto-approve.

How plugs run:

- Plugs use the metrics the analytics sync already collects, so they cost no extra API calls.
- A plug fires at most once per post.
- If an action fails, the failure is recorded on the run. The plug does not retry it.

## Communities — Setup → Communities (`/admin/social/communities`)

- **Reddit:** lists the subreddits you have joined. If Reddit was connected before this feature,
  reconnect it once so it grants the `mysubreddits` permission. A single post goes to at most
  `REDDIT_MAX_SUBREDDITS_PER_POST` subreddits (default 3) in 24 hours.
- **Discord:** lists the channels in the servers the bot is in, and gives you a bot invite link
  to send to server admins. Automating a personal Discord account breaks Discord's rules and gets
  the account banned, so personal accounts are not supported.
- **X Communities:** paste the community links. X's API cannot list the communities you are in.

Each community you tick becomes an ordinary destination. It is verified, needs a manager's posting
confirmation, and follows the rules you set for it.

## Public API and webhooks — Setup → API & webhooks (`/admin/developers`, admin only)

### Authentication and scopes

Send the key as `Authorization: Bearer vq_…`. Only a hash of each key is stored. A key belongs to
one workspace and acts as the person who created it.

| Scope | What it allows |
|---|---|
| `read` | `GET /api/v1/me`, `/destinations`, `/posts`, `/posts/{id}`, `/posts/{id}/metrics`, `/comments` |
| `write` | `POST /api/v1/posts` (the post waits for review), `POST /api/v1/media` (multipart field `file`), `POST /api/v1/comments/{id}/reply` |
| `publish` | `"approve": true` and `"schedule_at"` on `POST /posts` |

Example:

```bash
curl -X POST https://<your-host>/api/v1/posts \
  -H "Authorization: Bearer $VQ_KEY" -H "Content-Type: application/json" \
  -d '{"title":"Hello","body":"…","destination_ids":[12,15]}'
```

### Webhooks

Events: `post.published`, `post.failed`, `comment.received`, `plug.fired`, and the test event
`webhook.test`.

Endpoint URLs must use HTTPS and point at a public address.

Each request carries these headers:

- `X-VQ-Event`
- `X-VQ-Delivery`
- `X-VQ-Signature: t=<unix>,v1=<hex>`, where `v1` is the HMAC-SHA256 of `"<t>." + body` using the
  endpoint's secret. The secret is shown once, when you create the endpoint.

To verify a request:

```python
import hmac, hashlib
t, v1 = (p.split("=", 1)[1] for p in header.split(","))
expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
assert hmac.compare_digest(expected, v1)
```

A delivery that fails is retried with backoff, up to 8 attempts.

## Client workspaces (`/admin/workspaces`; the sidebar shows the current one)

Each workspace keeps its own:

- connected accounts and destinations
- posts, media and schedules
- plugs, comments, API keys and webhooks

The platform app credentials on Setup are shared by all workspaces.

Managing workspaces:

- **Create a workspace:** owner only.
- **Switch workspace:** you can switch only into workspaces you are a member of.
- **Invite a person:** switch to the workspace first, then invite them on Team. They join that
  workspace and see only that one.

Still shared across workspaces, because they predate workspaces:

- the CRM and contacts
- email
- affiliates
- the older long-form drafts

A person's role (owner, admin, editor, viewer) is the same in every workspace they belong to.
Invite clients as editor or viewer.
