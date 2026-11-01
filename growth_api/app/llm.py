"""Thin wrapper around the Claude API with the VyomQuant brand brief baked in."""
import json
import os
import re
from pathlib import Path

from anthropic import Anthropic

MODEL_SMART = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
MODEL_FAST = os.getenv("ANTHROPIC_MODEL_FAST", "claude-haiku-4-5-20251001")

def _brand_brief() -> str:
    f = json.loads((Path(__file__).parent / "data" / "product_facts.json").read_text())
    caps = "\n".join(f"- {c}" for c in f["capabilities"])
    never = "\n".join(f"- {c}" for c in f["do_not_claim"])
    return f"""You write for {f['name']} ({f['url']}). {f['one_liner']}

What the product does (the ONLY product claims you may make):
{caps}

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

_client = None


def client():
    global _client
    if _client is None:
        _client = Anthropic()  # reads ANTHROPIC_API_KEY
    return _client


def complete(prompt: str, *, fast: bool = False, max_tokens: int = 1200, system_extra: str = "") -> str:
    msg = client().messages.create(
        model=MODEL_FAST if fast else MODEL_SMART,
        max_tokens=max_tokens,
        system=BRAND_BRIEF + ("\n" + system_extra if system_extra else ""),
        messages=[{"role": "user", "content": prompt}],
    )
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()


def complete_json(prompt: str, **kw) -> dict:
    raw = complete(prompt + "\n\nRespond with ONLY a JSON object, no prose, no code fences.", **kw)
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
JSON keys: subject, body.""")


def draft_activation(nudge: str, ctx: dict) -> dict:
    return complete_json(f"""Write a short, helpful product email for a VyomQuant user.
Nudge type: {nudge}
Context: {json.dumps(ctx)}
Goal by nudge: no_backtest -> run first backtest from a template in 2 minutes;
no_paper -> deploy their backtested strategy to paper trading (zero risk, real-time);
paper_7d -> review Signal Trace of their paper trades and consider upgrading;
churn_risk -> ask what's missing, offer a 15-min call.
Under 100 words, one link placeholder {{{{cta_url}}}}. JSON keys: subject, body.""", fast=True)


PLATFORM_SPECS = {
    "x": "one standalone post under 270 characters with a concrete takeaway",
    "threads": "one post under 450 characters, conversational",
    "linkedin": "one post under 1300 characters, founder voice, short paragraphs",
    "facebook": "one page post under 600 characters",
    "instagram": "a 5-slide carousel: slide texts (max 20 words each) plus a caption under 1500 chars with 5 relevant hashtags",
    "youtube_short": "a 45-60 second vertical video script: hook in first 2 seconds, 4-6 beats with on-screen text and b-roll notes, CTA",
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
    "blog": "an outline plus a 600-900 word article in markdown",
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
JSON keys: title, body.""", max_tokens=2500)


def creator_content_ideas(creator: dict) -> dict:
    return complete_json(f"""A creator joined the VyomQuant Creator Program 2 weeks ago but hasn't posted yet.
Creator: {json.dumps(creator, ensure_ascii=False)}
Write a short, friendly email from Narendra with 5 specific content ideas suited to their platform
and niche (e.g. "I backtested X on Delta perpetuals with fees and tax: here's what changed"),
each one line, all honest and educational. Remind them: tag links with ?c=video-name, add
"#ad" disclosure and the line "Crypto products and NFTs are unregulated and can be highly risky."
Under 180 words. JSON keys: body.""", fast=True)


def partner_pitch(partner: dict) -> dict:
    return complete_json(f"""Write a concise partnership pitch from Narendra (founder, VyomQuant) to this organisation.
Partner: {json.dumps(partner, ensure_ascii=False)}
Propose something specific and mutually useful based on the angle (API/broker partnership, co-marketing,
integration, guest content). Mention VyomQuant's users are systematic traders who generate
API volume. Under 150 words; no hype; one clear next step. JSON keys: subject, body.""")


def comparison_page(competitor: str) -> dict:
    return complete_json(f"""Write an honest SEO comparison article: "VyomQuant vs {competitor}" (800-1100 words, markdown).
Structure: who each is for; feature comparison table (only well-known public features of
{competitor}; say "check their site for current pricing" instead of quoting prices); where
{competitor} is the better choice; where VyomQuant is; FAQ (4 questions). Fair and factual, no
disparagement, no claims about trading results. JSON keys: title, body.""", max_tokens=4000)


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
                         max_tokens=6000)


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
