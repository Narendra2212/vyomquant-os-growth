# Automated posting to every platform, without Postiz, at no running cost

Growth OS publishes through each platform's own official API. There is no relay fee; the only
cost is the servers it already runs on. What every platform asks for instead is a one-time
**developer app** in the organisation's name. This page is the checklist. Each step's exact
values are also on **Content pipeline → 1 · Setup**, under the platform's "How to get these".

Replace `https://growth.vyomquant.in` below if the public address differs.

Policy URLs every review asks for (served by this app, public):

- Privacy policy: `https://growth.vyomquant.in/legal/privacy`
- Terms of service: `https://growth.vyomquant.in/legal/terms`
- Data deletion instructions: `https://growth.vyomquant.in/legal/data-deletion`

Set `LEGAL_OPERATOR_NAME` and `LEGAL_CONTACT_EMAIL` in the server environment to put the right
company name and address on them, and have someone review the text.

| Platform | Cost | Posts publicly | One-time step |
|---|---|---|---|
| Telegram, Discord | free | now | Already live |
| Bluesky, Mastodon, Dev.to | free | now | Paste an app password / token on Setup |
| Facebook Page, Instagram (business), Threads | free | now, for your own accounts | One Meta developer app; you as admin/tester; no App Review needed for accounts you own |
| LinkedIn personal profile | free | now | LinkedIn app with "Share on LinkedIn" + "Sign In with LinkedIn" |
| LinkedIn company page | free | after approval | Request the Community Management API (LinkedIn reviews it) |
| YouTube (videos and Shorts) | free | after Google's audit | Until then uploads are private. Submit the YouTube API audit form |
| TikTok | free | after TikTok's audit | Until then posts are private (SELF_ONLY). Submit the app for audit |
| Pinterest | free | Trial, then Standard | Request Standard access from the app page |
| Reddit | free | if Reddit approves | Request API access; until then Reddit posts are prepared, not sent |
| X | **X charges for its API** | when paid | Check developer.x.com pricing |
| WhatsApp Channel, TradingView, Quora, Medium | — | never | No posting API exists anywhere; nothing can automate them without breaking their terms |

## TikTok

1. developers.tiktok.com → Manage apps → Connect an app (as the organisation).
2. Products: **Login Kit** and **Content Posting API** with **Direct Post** turned on.
3. Scopes: `user.info.basic`, `video.publish`, `video.upload`.
4. Redirect URI: `https://growth.vyomquant.in/admin/social/oauth/tiktok/callback`.
5. URL properties: verify the domain `growth.vyomquant.in` (photo posts are pulled from it).
6. Terms and privacy URLs as above.
7. In Setup → TikTok: paste client key and secret, switch on, **Connect account**, then add a
   destination `me` and verify it.
8. Submit for audit with a screen recording of: connect account → approve a post → it appears on
   TikTok. When approved, set "Who sees posts" to `PUBLIC_TO_EVERYONE`.

## Pinterest

1. developers.pinterest.com → My apps → Connect app (needs a Pinterest business account).
2. Redirect URI: `https://growth.vyomquant.in/admin/social/oauth/pinterest/callback`.
3. In Setup → Pinterest: paste app id and secret, switch on, **Connect account**.
4. Add each board as a destination **by its name**; Verify resolves it to the board.
5. Request **Standard access** from the app page (free) for normal pin limits.

## YouTube

1. Google Cloud console → new project → enable **YouTube Data API v3**.
2. OAuth consent screen: External; app name, the privacy/terms URLs above, scope
   `youtube.upload` and `youtube.readonly`; publish the app.
3. Credentials → OAuth client (Web): redirect
   `https://growth.vyomquant.in/admin/social/oauth/youtube/callback`.
4. Setup → YouTube: paste client id and secret, switch on, **Connect account**.
5. Submit the **YouTube API Services audit** form so uploads can be public; until then the
   connector uploads and YouTube keeps them private.

## Meta: Facebook Page, Instagram, Threads (one app)

1. developers.facebook.com → Create app → type Business.
2. Add **Facebook Login for Business**, **Instagram API**, and **Threads API**.
3. App roles: add yourself (and the account owners) as Administrator / Tester. Posting to
   accounts whose owners hold a role on the app needs no App Review.
4. Privacy policy and data-deletion URLs as above.
5. Generate the long-lived Page token / Instagram token / Threads token and paste them in
   Setup → Facebook / Instagram / Threads, switch each on, add the destinations.

## Optional: Postiz relay

If waiting for the TikTok/YouTube audits is not acceptable, the Postiz relay (see
`docs/postiz-relay.md`) can carry those platforms in the meantime under Postiz's already-audited
apps. Nothing is wrapped until a Postiz key is saved, and a platform with its own keys always
uses them.
