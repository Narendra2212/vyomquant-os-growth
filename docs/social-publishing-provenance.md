# Social publishing — third-party provenance and licensing

Records where the social publishing adapters came from, so the question "is any of this derived
from something we cannot use" has a written answer rather than needing an archaeology session.

## Summary

**No third-party source code was copied or adapted into `growth_api/app/social/`.** Every adapter
is written against the platform's own published API documentation. The two reference projects named
in the brief were treated as follows.

| Project | Licence | What was taken | Why |
|---|---|---|---|
| [Postiz](https://github.com/gitroomhq/postiz-app) | **AGPL-3.0** | **nothing** | Copyleft incompatible with this proprietary codebase |
| [Post4U](https://github.com/ShadowSlayer03/Post4U-Schedule-Social-Media-Posts) | MIT | **nothing** | Permissively licensed, but its PRAW-based Reddit approach is explicitly not the production strategy |

## Postiz — AGPL-3.0

Verified locally: `postiz-app-main/postiz-app-main/LICENSE` is the GNU Affero General Public
License, Version 3, 19 November 2007.

AGPL-3.0 is a strong copyleft licence whose §13 extends the source-provision obligation to users
interacting with the software **over a network**. Growth OS is a network service. Deriving a module
of it from AGPL code would therefore place the surrounding proprietary code under an obligation to
offer its own source to every user of `growth.vyomquant.in`.

Consequently the decision was made **before writing any adapter**: do not read Postiz's provider
implementations for the purpose of reproducing them, and do not adapt their structure, naming or
control flow. The vendored tree remains in the repository as a product reference — it is useful for
understanding what a mature scheduling product exposes to an operator — and
`libraries/nestjs-libraries/src/integrations/social/*.provider.ts` was identified by filename only.

### What this means in practice

The Discord adapter's endpoints, field names, limits and error semantics come from:

- <https://discord.com/developers/docs/resources/webhook>
- <https://discord.com/developers/docs/resources/channel>

These are **facts about a public API**, not expression owned by any implementation of it. Two
independent clients of Discord's webhook endpoint will both POST to the webhook URL with a
`content` field, both append `?wait=true` to get the message object back, and both read
`retry_after` from a 429 body, because the documentation says to. That convergence is not evidence
of derivation.

Where this codebase made its own choices, they are visible and documented in
`.kiro/specs/unified-social-publishing/design.md`: the account/destination split, the
permanent-versus-transient failure distinction, the `(target_id, sequence)` thread idempotency, the
`v1:`-prefixed Fernet envelope, the named-person posting confirmation, and the exact-match
anti-spam floor. None of those are Postiz's design.

## Post4U — MIT

MIT permits use with attribution, so adapting it was legally available. Nothing was taken anyway,
for a technical reason rather than a licensing one: its Reddit integration is built on PRAW against
credentials obtained under earlier Reddit API terms, and the brief is explicit that this must not
be the production Reddit strategy. Reddit's API access rules for commercial and automated use have
changed repeatedly, and a prior working integration is not evidence of current permission.

Had anything been adapted, the MIT notice would be reproduced here and in the adapting module's
header. It is not, because nothing was.

## Dependencies added

| Package | Licence | Why |
|---|---|---|
| `cryptography>=43.0` | Apache-2.0 **or** BSD-3-Clause (dual) | Fernet, for `app/crypto.py`. Moved from `requirements-worker.txt` into `requirements.txt` because credential encryption runs in the API request path |

No other dependency was added. The adapters use `urllib` from the standard library, matching
`connectors.py`, `vizard.py` and `creative.py`.

## Platform terms are a separate question from code licensing

Nothing in this document speaks to whether a given platform *permits* the automation being built.
That is tracked per platform and is deliberately not inferred from the existence of an adapter:

- **Reddit** — `REDDIT_PUBLISH_ENABLED=false` and `REDDIT_COMMERCIAL_APPROVAL_STATUS` must be set
  from a real verification against <https://www.redditinc.com/policies/data-api-terms> at the time
  of enabling.
- **X** — `X_PUBLISH_ENABLED=false`, and publishing additionally refuses unless `X_USD_PER_POST` is
  configured, so a billed post always appears in the cost ledger.
- **Discord** — `DISCORD_ENABLED=false`. Webhook mode requires a channel administrator to have
  created the webhook, which is itself the authorisation.
- **Telegram** — `TELEGRAM_PUBLISH_ENABLED=false`. A channel post requires the bot to be an
  administrator with permission to post, which is verified rather than assumed.

Every one of these is off by default. Installing this feature changes no publishing behaviour.

## Postiz as a relay (added later)

`growth_api/app/social/postiz.py` sends approved posts to Postiz's **public HTTP API**. That is
use of a separate program over the network, not a derivative of its code. The published `postiz`
npm command-line client was consulted only for interface facts -- the endpoint paths
(`/public/v1/integrations`, `/public/v1/upload`, `/public/v1/posts`), the request field names and
the bare API key in the `Authorization` header -- and none of its code or structure was copied. The decision above
about not adapting Postiz's provider implementations is unchanged.
