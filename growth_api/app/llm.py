"""Thin wrapper around the xAI Grok API with the VyomQuant brand brief baked in.

WHY THE OPENAI SDK AND NOT AN XAI ONE.

xAI's API is OpenAI-compatible, so `openai` pointed at `https://api.x.ai/v1` is the documented
client and the one this module is written against. The alternative, `xai-sdk`, speaks gRPC and
covers products this application does not use (Collections, Batch, image and video generation --
video generation here is Veo, in `veo.py`). One HTTP dependency is the smaller surface.

THE RESPONSES API, NOT CHAT COMPLETIONS.

xAI deprecated Chat Completions and documents `POST /v1/responses` as the primary interface. The
difference that matters for this codebase is that Chat Completions has no field for a reasoning
model's encrypted thinking, so it discards it. Nothing here holds a multi-turn conversation, so
that costs us nothing today -- but writing against the deprecated endpoint on the way in would be
choosing the path xAI has said it is retiring.

NOTHING IS STORED ON XAI'S SERVERS.

`store` defaults to true on the Responses API, which keeps the request and the response on xAI's
servers for 30 days. Every call from this module carries data that must not sit in a third party's
retention window: `score_creator` sends a creator's profile, `draft_outreach` sends their name and
email, `classify_reply` sends the body of a real person's reply, and `write_report` sends the
company's own funnel metrics. So `store=False` is set on every request and is not a parameter --
an opt-in to retention belongs in a decision with an audit record, not in a keyword argument.
"""
import contextlib
import hashlib
import json
import logging
import os
import re
import threading
from pathlib import Path

from openai import OpenAI

log = logging.getLogger(__name__)

#: NEITHER DEFAULT IS THE FLAGSHIP, AND THAT IS A MEASURED DECISION.
#:
#: xAI recommends grok-4.7 for everything that is not audio, image or video. It was the first
#: default here and it was the wrong one. Measured on a real `draft_content` call -- one X post,
#: the same prompt for each row:
#:
#:   grok-4.7                      6,083 output tokens, 6,009 of them reasoning   63.5s   $40.21
#:   grok-4.3                        676 output tokens,   600 of them reasoning   10.5s    $2.70
#:   grok-4.20-0309-non-reasoning     90 output tokens,     0 of them reasoning    1.6s    $1.22
#:
#: (cost per 1,000 calls, at the published rates below)
#:
#: grok-4.7 spent six thousand reasoning tokens to emit seventy-four visible ones, for a post
#: capped at 270 characters. Reasoning tokens are billed as output and are NOT capped by
#: `max_output_tokens`, so the parameter that looks like a cost ceiling is not one -- which is
#: why this is documented here rather than left for someone to discover on an invoice.
#:
#: The cheapest row was not the worst row: it named concrete taker-fee percentages where the
#: flagship stayed general. For short, heavily-constrained copy, thinking budget is not the
#: binding constraint; the brand brief is.

#: Both tiers default to the same non-reasoning model, which is the cheapest text model xAI
#: offers and the one measured above. It was checked on the hardest thing this module asks for
#: -- a `comparison_page`-shaped request for an 800-1100 word markdown article with a comparison
#: table and an FAQ -- and returned 1,152 words with a well-formed table, no reasoning tokens,
#: in 14.4s for USD 0.0042. There is no long-form task here that justifies paying for reasoning.
#:
#: The two names are kept separate even though the defaults match, because `fast=True` marks the
#: calls where judgement is not the product (scoring, classification, nudges). If a future
#: deployment wants to spend more on writing, `XAI_MODEL=grok-4.3` raises only that half.
MODEL_SMART = os.getenv("XAI_MODEL", "grok-4.20-0309-non-reasoning")
MODEL_FAST = os.getenv("XAI_MODEL_FAST", "grok-4.20-0309-non-reasoning")

#: One model per format, because the formats ask for different things.
#:
#: - text: one post. Short and heavily constrained by the brand brief; voice matters more than
#:   thinking, so the newest model with a light reasoning budget.
#: - carousel: 7-9 designed slides as typed JSON (cover, stat, chart, compare, ...). Structure,
#:   consistent numbers across slides and a narrative arc; the slide spec carries most of it,
#:   so a low budget (see the measurements below).
#: - video: research notes, an 8-10 minute narration, the scene-by-scene storyboard and the
#:   upload package. The longest, most structured output this app asks for: a medium budget.
#:
#: Each is (setting, default model, default reasoning effort). The setting overrides the model;
#: XAI_EFFORT_<TASK> (low | medium | high | none) overrides the effort. If xAI refuses the
#: effort or the model, the call is retried once on MODEL_SMART without it, so a renamed or
#: retired model degrades to the proven default instead of stopping the pipeline.
TASK_MODELS: dict[str, tuple[str, str, str]] = {
    "text": ("XAI_MODEL_TEXT", "grok-4.7", "low"),
    "carousel": ("XAI_MODEL_CAROUSEL", "grok-4.7", "low"),
    "video": ("XAI_MODEL_VIDEO", "grok-4.7", "medium"),
}
#: Measured in production (December 2026), one LinkedIn post on grok-4.7: low = 19 s, 721
#: reasoning tokens, USD 0.013; medium = 96 s, 8,921 reasoning tokens, USD 0.062. With xAI's
#: own default effort a carousel took 207 s. Reasoning tokens are not capped by
#: max_output_tokens, so the budget is the cost control: low for posts and carousels, medium
#: for the four video calls (research, script, storyboard, upload package).

#: Models the Setup page offers, newest first (from xAI's /v1/language-models, December 2026).
KNOWN_MODELS = ("grok-4.7", "grok-4.6", "grok-4.5", "grok-4.3", "grok-4.20-0309-reasoning",
                "grok-4.20-0309-non-reasoning")

#: Channels whose "post" is a video script; they are written with the video model.
VIDEO_CHANNELS = ("youtube", "youtube_short", "reels")


def model_for(task: str | None) -> tuple[str, str | None]:
    """(model, reasoning effort or None) for a format; MODEL_SMART for anything else. Read at
    call time, so a change saved on the Setup page applies to the next call."""
    if task not in TASK_MODELS:
        return MODEL_SMART, None
    setting, model, effort = TASK_MODELS[task]
    model = os.getenv(setting, "").strip() or model
    effort = os.getenv(f"XAI_EFFORT_{task.upper()}", "").strip().lower() or effort
    return model, (None if effort in ("none", "off", "") else effort)


#: Both defaults are reasoning models, and a reasoning model can think for minutes on a long
#: prompt. The SDK's default timeout is shorter than that, so a slow `launch_kit` call would
#: surface as a client-side timeout rather than as a result. xAI's own examples set 3600.
LLM_TIMEOUT_SECONDS = float(os.getenv("XAI_TIMEOUT_SECONDS", "900"))

#: xAI's OpenAI-compatible base URL. Overridable only so a test or a proxy can redirect it.
XAI_BASE_URL = os.getenv("XAI_BASE_URL", "https://api.x.ai/v1")

#: Published rates, USD per 1M tokens, for the models this module selects. Used ONLY to put a
#: cost on a log line, never to decide anything -- so a stale entry misreports a number in a log
#: and changes no behaviour. A model absent from here logs tokens without a cost.
_RATES: dict[str, tuple[float, float, float]] = {  # (input, cached input, output)
    "grok-4.20-0309-non-reasoning": (1.25, 0.20, 2.50),
    "grok-4.20-0309-reasoning": (1.25, 0.20, 2.50),
    "grok-4.3": (1.25, 0.20, 2.50),
    "grok-4.5": (2.00, 0.30, 6.00),
    "grok-4.6": (2.00, 0.50, 6.00),
    "grok-4.7": (2.00, 0.50, 6.00),
}


def _brand_brief() -> str:
    f = json.loads((Path(__file__).parent / "data" / "product_facts.json").read_text())
    caps = "\n".join(f"- {c}" for c in f["capabilities"])
    never = "\n".join(f"- {c}" for c in f["do_not_claim"])
    plans = "\n".join(f"- {c}" for c in f.get("plans", []))
    return f"""You write for {f['name']} ({f['url']}). {f['one_liner']}

What the product does (the ONLY product claims you may make):
{caps}

Plans and prices (quote only these):
{plans}

Positioning: {f['positioning']}
Creator program: {f['creator_program']}
Referral program: {f['referral_program']}
India: {f['india_note']}

Never claim:
{never}

Hard rules (never break):
- Never claim or imply profits, returns, win rates, or guaranteed outcomes.
- Never present crypto or trading as a solution to money problems.
- Never compare crypto to regulated assets (FDs, mutual funds, stocks, gold).
- Never use the words securities, custodian, depository.
- Backtests and ML models describe the past; say so when relevant.
- Plain, confident, specific. No hype, no emoji spam, no fake urgency.
"""


BRAND_BRIEF = _brand_brief()

#: Every call sends the brand brief as `instructions`, so every call shares a long identical
#: prefix. xAI caches that automatically and bills the cached part at a sixth of the input rate
#: (USD 0.20 vs 1.25 per 1M), but caching is best-effort: entries are evicted and requests can
#: land on different servers, so xAI recommends a `prompt_cache_key` to route repeat work to the
#: same engine. Measured here: 640 of 804 input tokens served from cache, a ~67% cut in input
#: cost on a long-form call.
#:
#: The key is derived from the brief rather than hardcoded, so editing `product_facts.json`
#: starts a new cache lineage instead of pointing at a prefix that no longer matches.
CACHE_KEY = "vq-brief-" + hashlib.sha256(BRAND_BRIEF.encode()).hexdigest()[:16]

_client = None


def client():
    """The xAI client, built once.

    The key is passed explicitly rather than left to the SDK. `OpenAI()` would otherwise read
    `OPENAI_API_KEY`, and picking up an unrelated key from the environment and sending this
    application's prompts to a different vendor is a failure worth one line of code to prevent.
    """
    global _client
    if _client is None:
        key = os.getenv("XAI_API_KEY", "").strip()
        if not key:
            # Named in full, because the one thing an operator needs here is the variable to set.
            raise RuntimeError(
                "XAI_API_KEY is empty, so no model call can be made. Set it from "
                "console.x.ai -> API Keys. Every drafting, scoring and report feature depends "
                "on it; nothing else in the application is affected.")
        _client = OpenAI(api_key=key, base_url=XAI_BASE_URL, timeout=LLM_TIMEOUT_SECONDS)
    return _client


def _text_of(response) -> str:
    """The visible text of a Responses API result.

    `output_text` is the SDK's documented accessor and already excludes reasoning items, which is
    what we want: the encrypted thinking of a reasoning model is not content. The fallback walks
    `output` by hand for SDK versions that do not synthesise the property, and is the same shape
    as the content-block walking this replaced when the client was Anthropic's.
    """
    text = getattr(response, "output_text", None)
    if text:
        return text.strip()
    parts: list[str] = []
    for item in getattr(response, "output", None) or []:
        if getattr(item, "type", "") != "message":
            continue  # reasoning, tool calls: not content
        for block in getattr(item, "content", None) or []:
            if getattr(block, "type", "") == "output_text":
                parts.append(getattr(block, "text", "") or "")
    return "".join(parts).strip()


#: Per-thread usage accumulator, opened by `usage_meter()`. A pipeline stage wraps its work in
#: it to learn what that stage spent, without every prompt helper returning its usage.
_METER = threading.local()


@contextlib.contextmanager
def usage_meter():
    """Collect tokens and cost of every model call made on this thread inside the block."""
    previous = getattr(_METER, "totals", None)
    totals = {"input_tokens": 0, "output_tokens": 0, "calls": 0, "cost_usd": 0.0}
    _METER.totals = totals
    try:
        yield totals
    finally:
        _METER.totals = previous
        if previous is not None:
            for key in totals:
                previous[key] += totals[key]


def _log_usage(model: str, response) -> None:
    """One line per call: tokens, how much came from cache, and what it cost.

    Logged because the cost of this module is otherwise invisible until an invoice arrives, and
    the cache hit rate is the number that says whether the prefix is still being shared. Wrapped
    in a try: a logging statement must never be the reason a draft is lost.
    """
    try:
        u = getattr(response, "usage", None)
        if u is None:
            return
        inp = getattr(u, "input_tokens", 0) or 0
        out = getattr(u, "output_tokens", 0) or 0
        idet = getattr(u, "input_tokens_details", None)
        cached = (getattr(idet, "cached_tokens", 0) or 0) if idet else 0
        odet = getattr(u, "output_tokens_details", None)
        reasoning = (getattr(odet, "reasoning_tokens", 0) or 0) if odet else 0

        rates = _RATES.get(model)
        money = ""
        if rates:
            r_in, r_cached, r_out = rates
            cost = (max(inp - cached, 0) / 1e6 * r_in + cached / 1e6 * r_cached
                    + out / 1e6 * r_out)
            money = f" cost=${cost:.6f}"
        hit = f" cached={cached}({cached / inp * 100:.0f}%)" if inp else ""
        rsn = f" reasoning={reasoning}" if reasoning else ""
        meter = getattr(_METER, "totals", None)
        if meter is not None:
            meter["input_tokens"] += inp
            meter["output_tokens"] += out
            meter["calls"] += 1
            if rates:
                meter["cost_usd"] += cost
        log.info("llm %s in=%d%s out=%d%s%s", model, inp, hit, out, rsn, money)
    except Exception:  # noqa: BLE001 - never let accounting break a draft
        log.debug("llm usage logging failed", exc_info=True)


def complete(prompt: str, *, fast: bool = False, max_tokens: int = 1200, system_extra: str = "",
             json_object: bool = False, knowledge: str | None = None, channel: str = "",
             task: str | None = None, tools: list[dict] | None = None) -> str:
    """`knowledge`, when given, is the query (usually the topic) used to pick reference sections
    from knowledge.py; `channel` pulls in that platform's posting rules. The knowledge block goes
    after the brand brief so the brief stays the cached prefix. `task` (text | carousel | video)
    picks that format's model and reasoning budget; see TASK_MODELS. `tools` are xAI's own server-side
    tools, such as web search. xAI bills each use besides the tokens, and it is not in `usage_meter`."""
    effort = None
    if fast:
        model = MODEL_FAST
    else:
        model, effort = model_for(task)
    if knowledge is not None or channel:
        from . import knowledge as kb
        block = kb.context(knowledge or "", channel)
        if block:
            system_extra = (system_extra + "\n\n" if system_extra else "") + block
    extra: dict = {}
    if json_object:
        # Constrains the model to emit a single JSON object. Without it the reply arrives wrapped
        # in a ```json fence often enough that the regex below is load-bearing, and a reply that
        # does not parse costs a whole retried call -- the job queue retries `publish`-style work
        # up to four times, and a model call is not cheaper than a network one.
        extra["text"] = {"format": {"type": "json_object"}}
    if tools:
        extra["tools"] = tools
        # Otherwise links are written into the middle of the text, and so into the JSON values.
        extra["include"] = ["no_inline_citations"]
    if effort:
        extra["reasoning"] = {"effort": effort}
    try:
        response = _create(model, prompt, system_extra, max_tokens, extra)
    except Exception as exc:  # noqa: BLE001 - narrowed below
        if (model == MODEL_SMART and not effort) or not _refused(exc):
            raise
        log.warning("llm: %s refused (%s); retrying on %s", model, str(exc)[:160], MODEL_SMART)
        extra.pop("reasoning", None)
        model = MODEL_SMART
        response = _create(model, prompt, system_extra, max_tokens, extra)
    _log_usage(model, response)
    return _text_of(response)


def _refused(exc: Exception) -> bool:
    """A 400/404 about the request itself (unknown model, unsupported parameter), as opposed
    to a network fault or an outage, which retrying on another model would not fix."""
    status = getattr(exc, "status_code", None)
    return status in (400, 404, 422)


def _create(model: str, prompt: str, system_extra: str, max_tokens: int, extra: dict):
    return client().responses.create(
        model=model,
        # The brand brief is the system prompt. `instructions` is the Responses API's field for
        # it, and keeping it there rather than as a leading input message means it cannot be
        # mistaken for something the user asked for. It is also the cached prefix -- see
        # CACHE_KEY -- so it must stay first and byte-identical between calls.
        instructions=BRAND_BRIEF + ("\n" + system_extra if system_extra else ""),
        input=prompt,
        # Caps visible output only -- reasoning tokens are billed but not counted here, which is
        # why the callers' existing budgets carry over unchanged. Left unset it would default to
        # 128,000.
        max_output_tokens=max_tokens,
        store=False,  # see the module docstring: none of this may sit in a 30-day window
        prompt_cache_key=CACHE_KEY,
        **extra,
    )


def complete_json(prompt: str, **kw) -> dict:
    kw.setdefault("json_object", True)
    raw = complete(prompt + "\n\nRespond with ONLY a JSON object, no prose, no code fences.", **kw)
    # Kept as a safety net even with json_object set: it costs one regex on a string we already
    # have, and it is the difference between a stray fence being free and it losing the draft.
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    return json.loads(raw)


# ---------- task prompts ----------

def score_creator(profile: dict) -> dict:
    return complete_json(f"""Score this person as a potential VyomQuant marketplace strategy creator (0-100).
We focus on SMALL creators (roughly 1k-50k followers): they reply, they care about recurring income,
and their audiences trust them. Good fit: teaches systematic/rule-based crypto or derivatives
trading, charting, TradingView, Python for trading, or Indian crypto tax; Indian audience;
explains risk honestly; publishes regularly; engaged comments. Larger audiences are fine but not
preferred.
Bad fit: signal-selling with profit screenshots, "guaranteed returns", pump groups, scams.

Profile:
{json.dumps(profile, ensure_ascii=False)[:4000]}

JSON keys: score (int), reason (one sentence), red_flags (list of strings), personal_hook
(one specific, genuine detail from their content to reference in outreach, or null).""", fast=True)


def draft_outreach(contact: dict, step: int) -> dict:
    stage = {0: "first message", 1: "short follow-up 4 days later",
             2: "final polite follow-up 7 days later; offer to close the loop"}[min(step, 2)]
    return complete_json(f"""Write a {stage} email inviting this small trading creator to the VyomQuant Creator Program.

Offer (state it plainly): zero upfront, no posting quota. They earn 20% of revenue from every paid
user who joins through their personal link, rising to 30% and 40% as they bring more paid users,
paid monthly via UPI, recurring for 12 months per user. Free Pro account to make content with.
Live dashboard of clicks, signups and earnings. Simple online agreement.
Ask: reply "interested" or apply at {{{{join_url}}}}.

Contact: {json.dumps(contact, ensure_ascii=False)}

Rules: under 120 words; reference the personal_hook naturally if present; written by Narendra,
founder; respectful of their audience; no profit claims about trading; one clear ask. If language
is 'hi', write in simple Hinglish.
JSON keys: subject, body.""", knowledge="creator program creators marketplace " + str(contact.get("niche") or ""))


def draft_activation(nudge: str, ctx: dict) -> dict:
    return complete_json(f"""Write a short, helpful product email for a VyomQuant user.
Nudge type: {nudge}
Context: {json.dumps(ctx)}
Goal by nudge: no_backtest -> run first backtest from a template in 2 minutes;
no_paper -> deploy their backtested strategy to paper trading (zero risk, real-time);
paper_7d -> review Signal Trace of their paper trades and consider upgrading;
churn_risk -> ask what's missing, offer a 15-min call.
Under 100 words, one link placeholder {{{{cta_url}}}}. JSON keys: subject, body.""", fast=True,
                         knowledge=f"{nudge} backtest paper trading signal trace plans activation")


PLATFORM_SPECS = {
    "x": "one standalone post under 270 characters with a concrete takeaway",
    "threads": "one post under 450 characters, conversational",
    "linkedin": "one post under 1300 characters, founder voice, short paragraphs",
    "facebook": "one page post under 600 characters",
    "bluesky": "one post under 280 characters, plain text, conversational, one idea",
    "mastodon": "one post under 480 characters, plain text; hashtags in CamelCase at the end (max 3)",
    "instagram": "a 5-slide carousel: slide texts (max 20 words each) plus a caption under 1500 chars with 5 relevant hashtags",
    "youtube_short": "a 45-60 second vertical video script: hook in first 2 seconds, 4-6 beats with on-screen text and b-roll notes, CTA",
    "tiktok": "one TikTok caption under 300 characters with a strong hook and 3-5 relevant hashtags",
    "pinterest": "one Pinterest pin description under 450 characters, keyword-rich, with a clear benefit",
    "reels": "a 30-45 second Reel script: hook, 3-4 beats, on-screen text, CTA",
    "youtube": "a 6-10 minute YouTube video outline with title, thumbnail text, chapters and key talking points",
    "reddit": "a value-first Reddit post (title + body) for r/algotrading or r/CryptoIndia; no links, no sales pitch, disclose you build VyomQuant only if relevant",
    "quora": "a substantive Quora answer (300-500 words) to a common question on this topic, with the question as title",
    "telegram": "one post under 900 characters",
    "discord": "one announcement under 1500 characters",
    "whatsapp": "one WhatsApp channel update under 500 characters",
    "devto": "a technical article in markdown (700-1000 words) aimed at developers, with code where useful",
    "medium": "an article in markdown (700-1000 words)",
    "hashnode": "a technical article in markdown (700-1000 words)",
    "tradingview": "a TradingView idea/educational post (title + 300-word body) explaining a concept on a chart",
    "blog": "a 600-900 word article in markdown with ## subheadings",
    "gmb": "one Google Business Profile update under 1400 characters: plain, local-business tone, one clear call to action, no hashtags",
    "wordpress": "a blog article in markdown (700-1000 words) with a clear title and subheadings",
    "lemmy": "a value-first community post (title + body under 1500 characters) for a Lemmy finance or programming community; no hard selling",
    "farcaster": "one cast under 320 characters, crypto-native and conversational",
    "nostr": "one note under 500 characters, plain text, crypto-native",
    "vk": "one VK post under 1000 characters with a clear takeaway",
    "slack": "one Slack message under 800 characters for a trading community workspace: friendly, skimmable, one link at most",
    "tumblr": "one Tumblr text post under 800 characters with 3-5 tags",
    "mewe": "one MeWe group post under 800 characters, community tone",
    "skool": "a Skool community post (title + body under 1200 characters) that teaches one thing and ends with a question",
    "whop": "a Whop community forum post (title + body under 1200 characters) for traders",
    "kick": "one chat announcement under 300 characters",
    "twitch": "one chat announcement under 300 characters",
    "dribbble": "one Dribbble shot description under 600 characters about the product's design",
    "moltbook": "one post under 600 characters",
}


ANGLES = {
    "educational": "Teach one genuinely useful idea with a concrete example.",
    "feature": "Spotlight one VyomQuant capability: the problem it solves, how it works, who it is for. Only facts from the product list.",
    "myth": "Bust a common misconception about algo trading or backtesting, with a clear explanation.",
    "founder": "Founder / build-in-public voice: what we built, why, what we learned. Honest, specific, no hype.",
    "howto": "Step-by-step how-to the reader can follow.",
    "india_tax": "Explain Indian crypto tax mechanics (1% TDS, 30% tax, no loss set-off) as they affect active traders. General information, not tax advice.",
    "comparison": "Fair comparison of two approaches (e.g. manual vs systematic, spot vs derivatives) with trade-offs.",
}


def draft_content(topic: str, channel: str, angle: str | None = None, instruction: str | None = None) -> dict:
    extra = f"\nAngle: {ANGLES[angle]}" if angle in ANGLES else ""
    if instruction:
        extra += f"\nEditor's instruction for this version: {instruction[:500]}"
    return complete_json(f"""Create {PLATFORM_SPECS.get(channel, 'one post')} for {channel}.
Topic: {topic}{extra}
Teach something genuinely useful (backtesting pitfalls, overfitting, fees/slippage, Indian
crypto tax mechanics, risk sizing, how Signal Trace explains a trade). Mention VyomQuant at most once.
Native to the platform's culture; no generic marketing voice.
JSON keys: title, body.""", max_tokens=2500,
                         knowledge=f"{topic} {angle or ''} {instruction or ''}", channel=channel,
                         task="video" if channel in VIDEO_CHANNELS else "text")


def creator_content_ideas(creator: dict) -> dict:
    return complete_json(f"""A creator joined the VyomQuant Creator Program 2 weeks ago but hasn't posted yet.
Creator: {json.dumps(creator, ensure_ascii=False)}
Write a short, friendly email from Narendra with 5 specific content ideas suited to their platform
and niche (e.g. "I backtested X on Delta perpetuals with fees and tax: here's what changed"),
each one line, all honest and educational. Remind them: tag links with ?c=video-name, add
"#ad" disclosure and the line "Crypto products and NFTs are unregulated and can be highly risky."
Under 180 words. JSON keys: body.""", fast=True,
                         knowledge="creators content ideas " + json.dumps(creator, ensure_ascii=False)[:300])


def partner_pitch(partner: dict) -> dict:
    return complete_json(f"""Write a concise partnership pitch from Narendra (founder, VyomQuant) to this organisation.
Partner: {json.dumps(partner, ensure_ascii=False)}
Propose something specific and mutually useful based on the angle (API/broker partnership, co-marketing,
integration, guest content). Mention VyomQuant's users are systematic traders who generate
API volume. Under 150 words; no hype; one clear next step. JSON keys: subject, body.""",
                         knowledge="partners exchanges " + json.dumps(partner, ensure_ascii=False)[:300])


def comparison_page(competitor: str) -> dict:
    return complete_json(f"""Write an honest SEO comparison article: "VyomQuant vs {competitor}" (800-1100 words, markdown).
Structure: who each is for; feature comparison table (only well-known public features of
{competitor}; say "check their site for current pricing" instead of quoting prices); where
{competitor} is the better choice; where VyomQuant is; FAQ (4 questions). Fair and factual, no
disparagement, no claims about trading results. JSON keys: title, body.""", max_tokens=4000,
                         knowledge=f"seo comparison competitors {competitor}", channel="blog")


def launch_kit(competitors: list) -> dict:
    return complete_json(f"""Create the launch copy kit for VyomQuant across launch platforms.
Competitors users may compare us with: {', '.join(competitors)}.
JSON keys:
tagline_60 (max 60 chars), one_liner_160, description_260, long_description (~150 words),
product_hunt_maker_comment (founder story, ~200 words, asks for honest feedback, never for upvotes),
show_hn_title (starts with "Show HN: "), show_hn_body (technical, ~200 words),
indie_hackers_post (build-in-public, ~250 words), reddit_algotrading_post (value-first, ~250 words),
peerlist_post (~120 words), betalist_pitch (~80 words), topics (list of 6 tags),
faq (list of 6 objects with q and a), alternative_to_blurbs (object: competitor -> one factual sentence on how VyomQuant differs).""",
                         max_tokens=6000,
                         knowledge="launch comparison competitors plans pricing reddit " + " ".join(competitors))


def write_report(metrics: dict) -> str:
    return complete(f"""Here are VyomQuant's growth metrics for the past week (JSON):
{json.dumps(metrics, default=str)}

Write a founder's weekly growth brief: 1) what changed and why it likely changed,
2) the single biggest funnel leak, 3) three concrete actions for next week, ranked.
Be blunt and numeric. Under 300 words. Plain text.""", max_tokens=900)


def classify_reply(text: str) -> dict:
    return complete_json(f"""Classify this reply to an outreach email.
Reply:
{text[:3000]}
JSON keys: intent (one of interested, question, not_now, not_interested, unsubscribe, out_of_office, other),
summary (one sentence), suggested_reply (short, or null if none needed).""", fast=True)
