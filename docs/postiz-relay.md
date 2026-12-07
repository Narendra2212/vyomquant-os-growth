# Automated posting to every platform through Postiz

Growth OS already has its own connector for twelve platforms. Each one needs that platform's
developer app, review and token before it can post publicly, which is paperwork rather than
code. Postiz's hosted service has already been through those reviews, so connecting accounts
there and giving Growth OS one Postiz API key makes approved posts publish on their own.

## What is automated after setup

Plan or compose → AI writes the post → compliance check → approval (or owner auto-approve on a
plan) → **Postiz publishes it** → Growth OS waits for the platform's own post id/URL and marks it
published → Results.

| Platform | Route once Postiz is connected |
|---|---|
| X, LinkedIn (page or profile), Facebook Page, Instagram, Threads | Postiz |
| YouTube (long video and Shorts), TikTok, Pinterest | Postiz (video/image required) |
| Reddit | Postiz, posting to `POSTIZ_REDDIT_SUBREDDIT` or the target's subreddit; promotional clearance per subreddit still has to be recorded |
| Bluesky, Mastodon, Dev.to | Postiz, or their own keys (both work) |
| Telegram, Discord | Already live on their own bot/webhook; Postiz optional |
| WhatsApp Channel, TradingView Ideas | **Manual.** Neither has a posting API, and automating them through a browser breaks their terms and gets the account banned. Posts are generated and approved here and copied from the manual-posting page. |
| Quora, Medium | No posting route (Quora has no API; Medium stopped issuing tokens). |

A platform that has its own keys configured keeps using them; Postiz only takes the platforms
that do not.

## Setup (about 15 minutes, once)

1. Sign up at postiz.com (a paid plan is needed for the API; check its pricing page for the
   number of channels per plan). Self-hosting also works, but a self-hosted Postiz needs its own
   developer apps per platform, which is the step the hosted service saves.
2. In Postiz, **Add channel** for each account: X, LinkedIn page, Facebook page, Instagram
   business account, Threads, YouTube channel, TikTok, Pinterest, Reddit.
3. In Postiz → **Settings → Public API**, copy the API key.
4. In Growth OS → **Content pipeline → 1 · Setup → Postiz relay**, paste the key and save. It is
   stored encrypted, like every other key.
5. Press **Import channels from Postiz**. Each channel becomes a verified destination.
6. Optional: set the default subreddit and Pinterest board in the same section.
7. In **2 · Create → Autopilot**, pick the imported destinations in a plan. With auto-approve
   (owner only) the plan posts end to end with no clicks; without it, posts wait in Review.

## Safety properties kept

- Postiz is only reached after the compliance gate and approval, like every connector.
- A post counts as published only when Postiz reports the platform's own id or URL. If that
  takes longer than `POSTIZ_CONFIRM_SECONDS` (default 60), the post is re-checked every 15
  minutes; the Postiz post id is recorded first, so a re-check never posts twice.
- A Postiz-side failure (for example an expired channel token) is shown on the post with
  Postiz's reason, and a retry sends a fresh post.
- Removing a channel in Postiz makes its destination verify as revoked.

## Licensing

Postiz is AGPL-3.0. Growth OS only calls its public HTTP API, as a separate program, and
contains no Postiz code. See `docs/social-publishing-provenance.md`.
