# The feedback loop: post results teach the generators

```
published post ─▶ social_post_metrics   collected per platform, in the platform's own terms
               ─▶ content_performance   ranked against the same platform's other posts
               ─▶ content_playbooks     per-platform guidelines from winners vs losers
               ─▶ text, carousel, video and autopilot generation read the playbook
```

## Where the numbers come from

| Route | Source |
|---|---|
| Posted through Postiz (most posts) | Postiz post analytics, `GET /public/v1/analytics/post/{id}` (new); the platform's own API is tried after it when this app holds that platform's keys |
| Posted natively (X, Reddit, YouTube, TikTok, Instagram, Facebook, Threads, Mastodon, Bluesky, Pinterest, Dev.to, Discord) | the platform connector's metrics |
| Posted by hand | typed in on **Results → What the AI learned** |

The existing `social.sweeps.sweep_analytics` collects on a schedule: hourly for the first day,
daily for a week, then weekly. A platform that reports nothing is stored as *unavailable, with
the reason*, never as zero, and its posts are not scored.

## Scoring

A post is scored 24 h after publishing (`FEEDBACK_SCORE_AFTER_HOURS`). Its score is a percentile
among the same organisation's posts **on the same platform** in the last 120 days
(`FEEDBACK_WINDOW_DAYS`):

- **Engagement per impression**, when most of the platform's posts report reach.
- **Weighted engagement** otherwise. Comments count ×2; shares, reposts and saves ×3; clicks ×1.5.

Each scored post also records its features: format, hook style, opening question or number,
length, hashtags, link, posting hour (IST), weekday, source, category and angle.

## Learning

When a platform has `FEEDBACK_MIN_POSTS` (8) scored posts, the hourly sweep writes a playbook:

1. Feature lifts are computed: the average percentile for each feature value, compared with the platform's average.
2. Grok is shown the top and bottom posts and the lifts, and asked for 3–7 specific guidelines, each quoting its evidence.
3. Each guideline is checked against the compliance gate and the brand-claim rules; unsafe ones are dropped.
4. Without a model, guidelines come straight from the lifts.

The playbook is rewritten after three new scored posts, or after a week. Playbooks are versioned,
and each run records the versions it was made with, so the page can show whether posts made with
a playbook beat those made without.

## Use, and its limits

Guidelines reach the prompts as **preferences**. They never override compliance, the sources,
the news-led structure, the VyomQuant advertisement or the disclaimer. The prompt also asks for
about one piece in five to try something different, so the account keeps learning instead of
narrowing onto one formula.

An admin can pause learning per platform, or relearn on demand. `FEEDBACK_LOOP=false` turns the
whole loop off.

## Connecting accounts

Connect each platform in **Setup** (OAuth) or in Postiz. Never paste credentials into chat.
Analytics need read access on top of posting rights, for example:

- YouTube Analytics;
- Instagram insights (`instagram_manage_insights`);
- LinkedIn organisation analytics (`r_organization_social`);
- the X API tier that returns impressions.

The learning page shows, per platform, why figures are missing.
