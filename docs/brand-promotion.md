# Mandatory VyomQuant promotion

Every output produced from a trending, breaking or rising crypto news story must carry a VyomQuant
mention, a real product context, a call to action and the approved destination — and must be
**verified** to carry them. A sentence in a prompt is a request, not a guarantee, so the engine
applies the promotion itself and then checks the stored result.

## Where the identity comes from

Nothing is invented. `brand_promotion.py` reads what the repository already holds:

| Source | What it provides |
|---|---|
| `growth_api/app/data/product_facts.json` | name, url, one-liner, positioning, **capabilities**, **do_not_claim**, plans |
| `growth_api/app/data/knowledge/claims.md` | the house rules the copy must obey |
| `compliance.ASCI_FULL` / `ASCI_SHORT` | the risk disclaimer promotion makes mandatory |
| `video.brand()` | logo asset and position, CTA template, CTA url, disclaimer switch |
| `carousel.DEFAULT_CTA`, `with_closing_cta()` | the closing slide |
| `qr.site()`, `site_label()`, `tracked_url()` | the destination and how it is printed |

`PRODUCT_HOOKS` is checked against `product_facts.json["capabilities"]` at **import**: a hook that
cites a capability the facts do not list raises `RuntimeError` and the app refuses to boot. That is
deliberate — it makes advertising an unbuilt feature a deployment failure rather than a published
claim.

## Two house rules that shape the design

`claims.md` says *"Teach first; mention VyomQuant at most once, and only where it genuinely fits."*
Mandatory promotion and that rule meet at **exactly once**. The validator enforces both the floor
(at least one) and the ceiling (no more than one, outside long-form articles).

`claims.md` also requires the ASCI risk disclaimer on anything that *promotes* the product to
Indian audiences. Making promotion mandatory therefore makes the disclaimer mandatory, which is
why every promoted output still goes through `common.save_draft` (it calls `compliance.check`,
which appends the disclaimer) rather than around it.

## What each format gets

| Format | Promotion | Verified by reading |
|---|---|---|
| X, LinkedIn, Telegram, Instagram, other channels | one mention, a topic-specific product context, a CTA, the bare domain, inside the channel's character budget | the stored `drafts.body` |
| Article / blog | a `## Where VyomQuant fits` section with the approved one-liner, the hook and a CTA | the stored `drafts.body` |
| Carousel | brand mark on every slide (`handle`), product context on a slide, closing CTA slide with a QR to the site | the slide list |
| Video | the spoken line in the narration, the same line in the subtitles, the on-screen CTA, the description block | `video_projects.artefacts` |

The promotion is topic-specific, not one pasted paragraph: `PRODUCT_HOOKS` maps a news category to
a genuine capability (volatility → backtesting with fees and slippage; exchange news → connectivity
and routing; an exploit → trading-only API keys), and `CTA_VARIANTS` words the ask for that
capability.

## The states

`content_run_outputs.status` gains **`brand_blocked`**: generated, but its mandatory promotion could
not be verified. A brand-blocked output does **not** reach the Review inbox looking finished.

Repair paths, in order of preference:

1. **Retry** the output (`brand_blocked` is in `RETRYABLE`) — regeneration is the normal fix.
2. **Override**, admin-only, with a reason of at least ten characters
   (`content_orchestrator.override_brand`). Recorded in `brand_override_by/_reason/_at` and the
   audit log, and the output still goes to a human for approval. It never publishes silently.

## Why it cannot be bypassed

- **The model ignoring the instruction** — `ensure()` appends the approved promotion to copy that
  does not validate, then the stored body is re-read and validated again.
- **No model configured** — the deterministic fallback never sees a prompt, and goes through the
  same `ensure()`.
- **Autopilot** — news-driven firings file through `publishing.create_item`, not Content Studio, so
  `autopilot._brand_entries()` applies the engine per platform entry before filing.
- **The legacy bridge** — `crypto_news/content_bridge.py` delegates to the orchestrator, so its
  compatibility wrappers get the same treatment.
- **A video whose branding did not render** — `validate_video` reads what the stages actually
  produced (`render.subtitles_text`, `render.branding.font/cta/logo`, `seo.description`). A missing
  font means the on-screen CTA was never drawn, and that is reported, not counted as success.

Manual, evergreen and product content is **not** forced to carry it (11.9); `required_for()` returns
True only for `source_type == "crypto_news"`.

## What is recorded

Per output: `brand_required`, `brand_policy_version`, `brand_cta_key`, `brand_cta_url`,
`brand_claim`, `brand_placement`, `brand_check` (the verdict with its reasons), and any override.
Per run: `brand_required`, `brand_policy_version`.

`POLICY_VERSION` is bumped whenever a template, hook or CTA changes, so a published asset can be
traced to the exact policy, claim and link that produced it.

## What the engine will not say

The validator rejects guarantees, performance figures, prediction claims, certification or
regulatory claims, "110+ exchanges" and "risk-free" — all of which `product_facts.json`'s
`do_not_claim` list forbids. `approved_destination()` accepts only the configured site, so a CTA
cannot point anywhere else.
