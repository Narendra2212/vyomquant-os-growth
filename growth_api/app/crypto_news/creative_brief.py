"""One structured creative brief per news-derived production run.

The marketing shape of every news-derived asset is fixed:

    NEWS HOOK -> NEWS EXPLANATION -> TRANSITION -> VYOMQUANT AD -> CTA

This module turns a story's immutable evidence snapshot (`content_bridge.build_evidence_package`)
into a brief that every generator reads, so a text post, a carousel and a video made from the same
story tell the same story in the same order and advertise the same approved capability.

Nothing here calls a model. The hook candidates, the transition and the advertisement are built
deterministically from the evidence and from `brand_promotion` (which reads
`data/product_facts.json`), so:

* the brief can be validated before anything is sent to an LLM;
* the advertisement wording is the approved wording, not whatever a model wrote;
* a run with no model configured still gets a complete, attributed, branded brief.

The brief is stored in `content_runs.editorial_brief["creative_brief"]`. The evidence snapshot in
`content_run_sources` is never touched, so editing the brief cannot rewrite what a source said.
"""
from __future__ import annotations

import re
from typing import Any

from .. import brand_promotion

#: Bumped when the structure, the hook styles or a required field changes.
BRIEF_VERSION = "2026-12-22.1"

#: The narrative sequence, in order. Generators and validators both read this.
SEQUENCE: tuple[str, ...] = ("hook", "news", "transition", "vyomquant_ad", "cta")

#: Hook styles the brief offers (Part 5.2). Each is built from verified evidence only.
HOOK_STYLES: tuple[str, ...] = ("breaking", "implication", "market_structure", "warning",
                                "regulatory", "institutional", "technical", "contradiction",
                                "question")

_EVENT_STYLE = {
    "hack_exploit": "warning", "regulatory_action": "regulatory", "etf_flow": "institutional",
    "exchange_event": "market_structure", "market_move": "implication",
    "protocol_upgrade": "technical", "macro_event": "institutional",
}
_CATEGORY_STYLE = {
    "Security and Hacks": "warning", "Exploits and Scams": "warning",
    "Regulation and Policy": "regulatory", "ETFs": "institutional",
    "Institutional Adoption": "institutional", "Macro Economics": "institutional",
    "Exchanges": "market_structure", "DeFi": "technical", "Stablecoins": "market_structure",
}

#: Words a hook may not use: they manufacture urgency or promise a price move (Part 5.2).
_HYPE = re.compile(r"\b(moon|skyrocket|explode|soar|crash incoming|last chance|don'?t miss|"
                   r"100x|guaranteed|must buy|buy now|act now|fomo)\b", re.I)

_REQUIRED = ("story", "hook", "hook_candidates", "news", "transition", "advert",
             "cta", "compliance", "sequence", "version")


class BriefError(ValueError):
    """The evidence cannot support a brief (no headline, no source)."""


def _clean(text: str, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit].strip()


def _assets(evidence: dict[str, Any]) -> str:
    assets = [a for a in (evidence.get("assets") or []) if a][:3]
    return ", ".join(assets)


def _publishers(evidence: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for src in evidence.get("sources") or []:
        name = _clean(src.get("publisher") or "", 80)
        if name and name not in seen:
            seen.append(name)
    return seen


def hook_candidates(evidence: dict[str, Any], *, category: str = "",
                    event_type: str = "", trend_label: str = "") -> list[dict[str, str]]:
    """Story-specific hook lines, one per applicable style. Never invents a number.

    Every candidate is built from the headline, the publishers and the verification status, so a
    hook cannot say more than the reporting did. A disputed or unverified story never gets the
    "breaking" framing that would present it as settled.
    """
    headline = _clean(evidence.get("headline"), 160).rstrip(".")
    if not headline:
        raise BriefError("The story has no headline to hook on.")
    status = str(evidence.get("verification_status") or "unverified")
    pubs = _publishers(evidence)
    by = f" ({pubs[0]})" if pubs else ""
    assets = _assets(evidence)
    about = assets or "crypto markets"
    settled = status in ("verified", "corroborated")

    out: list[dict[str, str]] = []

    def add(style: str, text: str) -> None:
        text = _clean(text, 200)
        if text and not _HYPE.search(text) and all(c["text"] != text for c in out):
            out.append({"style": style, "text": text})

    preferred = _EVENT_STYLE.get(event_type) or _CATEGORY_STYLE.get(category) or "implication"
    if settled and trend_label in ("breaking", "hot"):
        add("breaking", f"Just reported{by}: {headline}.")
    if preferred == "warning":
        add("warning", f"{headline}. Here is what it means for anyone running trading keys.")
    elif preferred == "regulatory":
        add("regulatory", f"{headline}. What it actually says, and what is still proposed.")
    elif preferred == "institutional":
        add("institutional", f"{headline}. Why flows like this change the regime traders face.")
    elif preferred == "market_structure":
        add("market_structure", f"{headline}. What changes for execution on {about}.")
    elif preferred == "technical":
        add("technical", f"{headline}. What changes technically, and what is unconfirmed.")
    else:
        add("implication", f"{headline}. The part most coverage skips.")
    if evidence.get("disputed_claims"):
        add("contradiction", f"{headline}, but the reports do not agree. Here is what is known.")
    add("question", f"What does \"{headline}\" mean for systematic traders?")
    if not settled:
        # Unverified reporting is framed as a report, never as fact.
        out = [c for c in out if c["style"] != "breaking"]
        add("question", f"Reports say {headline[0].lower() + headline[1:]}. What is confirmed?")
    return out


def build(evidence: dict[str, Any], *, category: str = "", event_type: str = "",
          trend_label: str = "", audience: str = "", tone: str = "",
          length_key: str = "standard") -> dict[str, Any]:
    """The creative brief for one story. Raises `BriefError` when the evidence is too thin."""
    if not evidence:
        raise BriefError("No evidence snapshot to brief from.")
    candidates = hook_candidates(evidence, category=category, event_type=event_type,
                                 trend_label=trend_label)
    if not candidates:
        raise BriefError("No hook could be built from this story without exaggerating it.")
    status = str(evidence.get("verification_status") or "unverified")
    sources = [{"publisher": _clean(s.get("publisher"), 80), "url": _clean(s.get("url"), 500),
                "published_at": _clean(s.get("published_at"), 40),
                "relationship": _clean(s.get("relationship"), 30)}
               for s in (evidence.get("sources") or [])[:6]]
    pubs = _publishers(evidence)

    video = brand_promotion.video_brief(length_key=length_key, category=category,
                                        event_type=event_type)
    text_promo = brand_promotion.promotion_for("text", "linkedin", category=category,
                                               event_type=event_type)
    carousel = brand_promotion.carousel_brief(category=category, event_type=event_type)

    brief = {
        "version": BRIEF_VERSION,
        "policy_version": brand_promotion.POLICY_VERSION,
        "sequence": list(SEQUENCE),
        "story": {"id": str(evidence.get("story_id") or ""),
                  "headline": _clean(evidence.get("headline"), 300),
                  "category": category or str(evidence.get("category") or ""),
                  "event_type": event_type, "trend_label": trend_label,
                  "assets": list(evidence.get("assets") or [])[:6],
                  "verification_status": status},
        "hook": candidates[0],
        "hook_candidates": candidates,
        "news": {"summary": _clean(evidence.get("summary"), 600),
                 "verified_facts": list(evidence.get("verified_facts") or [])[:6],
                 "unverified_claims": list(evidence.get("unverified_claims") or [])[:6],
                 "disputed_claims": list(evidence.get("disputed_claims") or [])[:6],
                 "attribution": ("Reported by " + ", ".join(pubs[:3])) if pubs else
                                "Source not recorded",
                 "caveat": "" if status == "verified" else
                           f"This story is {status}; say what is reported, not what is proven."},
        "sources": sources,
        "market_context": _clean(evidence.get("market_relevance"), 300),
        "educational_takeaway": _clean(evidence.get("educational_angle"), 300),
        "audience": _clean(audience or "Systematic and algorithmic crypto traders", 200),
        "tone": _clean(tone or "Calm, factual, attributed, no hype", 200),
        "transition": video.extras["transition_line"],
        "advert": {"brand": brand_promotion.brand_name(),
                   "positioning": "an algorithmic crypto trading platform",
                   "capability": video.claim, "cta_key": video.cta_key,
                   "headline": video.extras["ad_headline"],
                   "points": list(video.extras["ad_points"]),
                   "video_narration": video.extras["ad_line"],
                   "text": text_promo.text,
                   "carousel_heading": carousel.extras["promo_heading"],
                   "carousel_text": carousel.extras["promo_text"]},
        "cta": {"line": video.extras["cta_line"], "url": brand_promotion.site_url(),
                "label": brand_promotion.site_label()},
        "compliance": {"disclaimer_required": True,
                       "rules": ["Attribute every factual claim to its publisher.",
                                 "No invented numbers, quotes, prices or predictions.",
                                 "Do not imply VyomQuant predicted or prevented the event.",
                                 "No profit, return or win-rate claims; no guarantees.",
                                 "The ASCI risk disclaimer is shown and, in video, spoken."]},
    }
    problems = validate(brief)
    if problems:
        raise BriefError("; ".join(problems))
    return brief


def validate(brief: dict[str, Any]) -> list[str]:
    """Schema check run before the brief is stored or sent to a model."""
    problems = [f"missing {k}" for k in _REQUIRED if not brief.get(k)]
    if problems:
        return problems
    if list(brief["sequence"]) != list(SEQUENCE):
        problems.append("the narrative sequence is not hook, news, transition, ad, CTA")
    if _HYPE.search(brief["hook"].get("text") or ""):
        problems.append("the hook uses hype language")
    advert = brief["advert"]
    name = brand_promotion.brand_name().lower()
    if name not in (advert.get("video_narration") or "").lower():
        problems.append("the advertisement does not name the brand")
    if not brand_promotion.approved_destination(brief["cta"].get("url") or ""):
        problems.append("the CTA does not point at the approved destination")
    for forbidden in brand_promotion._unverified_claims(  # noqa: SLF001 - same policy table
            " ".join([advert.get("video_narration") or "", advert.get("text") or "",
                      brief["transition"] or ""])):
        problems.append(f"the advertisement makes a forbidden claim: {forbidden}")
    return problems


def instruction(brief: dict[str, Any], fmt: str) -> str:
    """The structure every generator is told to follow, built from the brief.

    The evidence itself is passed separately (as labelled context, never as instructions); this
    is only the shape and the approved wording.
    """
    story, news, advert = brief["story"], brief["news"], brief["advert"]
    alts = "; ".join(c["text"] for c in brief["hook_candidates"][1:3])
    base = (
        f"NEWS-LED STRUCTURE (creative brief {brief['version']}). Follow this order exactly:\n"
        f"1. NEWS HOOK - open on the story itself, not on VyomQuant. Suggested hook: "
        f"\"{brief['hook']['text']}\"" + (f" (alternatives: {alts})" if alts else "") + ".\n"
        f"2. NEWS EXPLANATION - what happened, who reported it ({news['attribution']}), what is "
        f"known and why it matters. {news['caveat']}\n"
        f"3. TRANSITION - one sentence connecting the story to a trader's workflow: "
        f"\"{brief['transition']}\"\n"
        f"4. VYOMQUANT ADVERTISEMENT - explicitly introduce {advert['brand']}, "
        f"{advert['positioning']}, and the one capability that fits this story: "
        f"\"{advert['video_narration'] if fmt == 'video' else advert['text']}\"\n"
        f"5. CTA - {brief['cta']['line']}\n"
        f"Audience: {brief['audience']}. Tone: {brief['tone']}.\n"
        "Never imply VyomQuant predicted, caused or prevented the event. No price predictions, "
        "no returns, no urgency or FOMO.")
    if fmt == "video":
        base += ("\nFor the script: write segments 1 and 2 only (the hook and the explanation). "
                 "Do NOT write the transition, a VyomQuant mention, any call to action "
                 "(including 'follow', 'subscribe' or 'like') or a risk disclaimer: the approved "
                 "transition, advertisement, CTA and the spoken ASCI disclosure are added after "
                 "your narration automatically, word for word.")
    if fmt == "carousel":
        base += ("\nFor the slides: slide 1 is a `cover` with the hook; then `point`/`list` "
                 "slides for the explanation; one `source` slide naming the publishers; do NOT "
                 "write the advertisement or closing slides, they are added from the brief.")
    if story.get("verification_status") not in ("verified", "corroborated"):
        base += "\nThe story is not verified: phrase facts as 'reported by', never as settled."
    return base


# ---------------------------------------------------------------------------------------------
# Carousel structure: hook first, news, source, ad, CTA -- enforced, not requested
# ---------------------------------------------------------------------------------------------

#: Slide kinds the model may write for the news part.
_NEWS_KINDS = ("point", "list", "stat", "quote", "compare", "chart")

MIN_NEWS_SLIDES = 1
MAX_SLIDES = 10


def enforce_carousel(slides: list[dict[str, Any]], brief: dict[str, Any]) -> list[dict[str, Any]]:
    """The model's slides reshaped into the fixed news-led sequence.

    * slide 1 is a `cover` carrying the hook (the model's cover if it wrote one);
    * the model's own `cta`/`promo`/`source` slides and any slide naming the brand are dropped --
      the advertisement and the call to action come from the brief, so their wording is approved;
    * a `source` slide with the publishers is added after the news;
    * a dedicated `promo` slide (the VyomQuant advertisement) follows;
    * a `cta` slide closes (the renderer adds the QR code and the address).

    Each slide carries `role` so validation can check the order on the rendered set.
    """
    name = brand_promotion.brand_name().lower()
    clean = [dict(s) for s in slides if isinstance(s, dict)]
    cover = next((s for s in clean if str(s.get("kind")) == "cover"), None)
    news = []
    for s in clean:
        kind = str(s.get("kind") or "point")
        if s is cover or kind in ("cta", "promo", "source", "cover"):
            continue
        blob = " ".join(str(v) for v in s.values() if isinstance(v, str)).lower()
        if name in blob:
            continue
        s["kind"] = kind if kind in _NEWS_KINDS else "point"
        s["role"] = "news"
        news.append(s)
    hook = brief["hook"]["text"]
    if cover is None:
        cover = {"kind": "cover", "kicker": _kicker(brief), "heading": _clean(hook, 80),
                 "text": _clean(brief["news"]["summary"], 110)}
    cover = {**cover, "kind": "cover", "role": "hook"}
    if not str(cover.get("kicker") or "").strip():
        cover["kicker"] = _kicker(brief)
    if len(news) < MIN_NEWS_SLIDES:
        news.append({"kind": "point", "role": "news", "heading": "What happened",
                     "text": _clean(brief["news"]["summary"], 200)})
    room = MAX_SLIDES - 4                          # cover + source + promo + cta
    news = news[:room]
    pubs = [s["publisher"] for s in brief["sources"] if s.get("publisher")][:4]
    # Reader-facing: the caveat in the brief is an instruction to writers, never slide copy.
    source = {"kind": "source", "role": "source", "heading": "Sources",
              "items": pubs or ["Source not recorded"],
              "text": _source_note(brief["story"].get("verification_status") or "")}
    advert = brief["advert"]
    promo = {"kind": "promo", "role": "vyomquant_ad", "kicker": advert["brand"],
             "heading": advert["carousel_heading"], "text": advert["carousel_text"],
             "items": list(advert["points"])[:3]}
    cta = {"kind": "cta", "role": "cta",
           "heading": f"Try it on {advert['brand']}",
           "text": _clean(brief["cta"]["line"], 120)}
    return [cover, *news, source, promo, cta]


def _source_note(status: str) -> str:
    """What the audience is told about how settled the story is."""
    if status == "verified":
        return "Confirmed in the reporting above. No prediction implied."
    if status == "corroborated":
        return "Reported by more than one outlet. Details may still change."
    return "Based on early reports. Not yet confirmed."


def _kicker(brief: dict[str, Any]) -> str:
    label = str(brief["story"].get("trend_label") or "").lower()
    status = str(brief["story"].get("verification_status") or "")
    if label == "breaking" and status in ("verified", "corroborated"):
        return "Breaking"
    return {"trending": "Trending", "rising": "Rising", "hot": "In the news"}.get(
        label, "In the news")


def carousel_order_problems(slides: list[dict[str, Any]]) -> list[str]:
    """The sequence check for a carousel: hook, news, source, ad, CTA, nothing out of place."""
    roles = [str(s.get("role") or "") for s in slides]
    problems: list[str] = []
    if not roles or roles[0] != "hook":
        problems.append("the first slide is not the news hook")
    if "news" not in roles:
        problems.append("no news explanation slide")
    if "vyomquant_ad" not in roles:
        problems.append("no dedicated VyomQuant advertisement slide")
    if not roles or roles[-1] != "cta":
        problems.append("the carousel does not end on the CTA slide")
    if "vyomquant_ad" in roles and "news" in roles:
        if roles.index("vyomquant_ad") < max(i for i, r in enumerate(roles) if r == "news"):
            problems.append("the advertisement comes before the news explanation")
    return problems
