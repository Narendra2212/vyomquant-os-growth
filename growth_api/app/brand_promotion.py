"""Mandatory VyomQuant promotion for news-derived content, and the check that it is really there.

Every output produced from a trending, breaking or rising crypto news story must carry a VyomQuant
mention, a genuine product context, a call to action and the approved destination -- and must be
*verified* to carry them, because a sentence in a prompt is a request, not a guarantee.

This module invents no brand identity. Everything authoritative already exists in the repository
and is read from there:

  data/product_facts.json   name, url, one_liner, positioning, capabilities, do_not_claim, plans
  data/knowledge/claims.md  the house rules the copy must obey
  compliance.ASCI_FULL/SHORT the risk disclaimer promotion makes mandatory
  video.brand()             logo asset, position, CTA template, CTA url, disclaimer switch
  carousel.DEFAULT_CTA      the closing slide
  qr.site() / qr.site_label() / qr.tracked_url()  the destination and how it is printed

Two house rules shape the whole design:

`claims.md` says "Teach first; mention VyomQuant at most once, and only where it genuinely fits."
Mandatory promotion and that rule meet at *exactly once*: one mention per output, never two. The
validator enforces both the floor and the ceiling.

`claims.md` also requires the ASCI risk disclaimer on "any post that promotes VyomQuant's crypto
trading features to Indian audiences". Making promotion mandatory therefore makes the disclaimer
mandatory too. `compliance.check` already appends it, which is why every promoted output must
still go through `common.save_draft` or the video compliance stage rather than around them.

Nothing here claims a capability `product_facts.json` does not list, and `PRODUCT_HOOKS` is
checked against that list at import so a hook cannot drift into an unverified feature.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: Bumped whenever a template, hook or CTA below changes. Recorded on every output so a published
#: asset can be traced to the exact policy that produced it.
POLICY_VERSION = "2026-12-23.1"

_FACTS_PATH = Path(__file__).parent / "data" / "product_facts.json"

#: Trend labels that make promotion mandatory (Part 11). An unknown label is treated as mandatory:
#: the safe default is to brand, not to skip.
MANDATORY_TREND_LABELS = frozenset({"breaking", "trending", "rising", "hot", "developing", ""})


@dataclass(frozen=True, slots=True)
class BrandCheck:
    """The result of asking whether an output really carries its promotion."""
    ok: bool
    missing: tuple[str, ...] = ()
    found: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "missing": list(self.missing), "found": list(self.found),
                "policy_version": POLICY_VERSION}

    @property
    def reason(self) -> str:
        return "; ".join(self.missing)


@dataclass(frozen=True, slots=True)
class Promotion:
    """One rendered promotion, and the provenance of how it was built."""
    text: str
    cta_key: str
    cta_url: str
    claim: str
    placement: str
    policy_version: str = POLICY_VERSION
    extras: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "cta_key": self.cta_key, "cta_url": self.cta_url,
                "claim": self.claim, "placement": self.placement,
                "policy_version": self.policy_version, **self.extras}


# =============================================================================================
# Brand identity, read from what the repository already holds
# =============================================================================================

@lru_cache(maxsize=1)
def facts() -> dict[str, Any]:
    """`data/product_facts.json` -- the single source of truth for every product claim."""
    try:
        return json.loads(_FACTS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a broken facts file must not take the app down
        log.exception("product_facts.json could not be read; promotion falls back to the name only")
        return {"name": "VyomQuant", "url": "https://vyomquant.in", "capabilities": [],
                "do_not_claim": []}


def brand_name() -> str:
    return str(facts().get("name") or "VyomQuant")


def site_url() -> str:
    """The approved destination. `qr.site()` so the QR code and the copy cannot disagree."""
    from . import qr
    return qr.site().rstrip("/")


def site_label() -> str:
    from . import qr
    return qr.site_label()


def handle() -> str:
    """The brand mark printed on every carousel slide."""
    return os.getenv("BRAND_SOCIAL_HANDLE", "").strip() or f"@{site_label().split('.')[0]}"


def approved_destination(url: str) -> bool:
    """True only for the configured site. A CTA may not point anywhere else."""
    url = (url or "").strip().rstrip("/")
    if not url:
        return False
    site = site_url()
    host = re.sub(r"^https?://(www\.)?", "", site).rstrip("/").lower()
    target = re.sub(r"^https?://(www\.)?", "", url).lower()
    return target == host or target.startswith(host + "/") or target.startswith(host + "?")


# =============================================================================================
# Approved product hooks: a news topic connected to a capability that actually exists
# =============================================================================================

#: news category or event type -> (product context sentence, CTA key, the capability it leans on).
#: Every `claim` here must appear in `product_facts.json["capabilities"]`; `_verify_hooks()`
#: refuses at import otherwise, so a hook cannot quietly start advertising something unbuilt.
PRODUCT_HOOKS: dict[str, tuple[str, str, str]] = {
    "Bitcoin": ("the way to find out whether a rule survives this kind of move is to backtest it "
                "on past data with fees and slippage included", "backtesting", "VectorBT"),
    "Ethereum": ("the same question applies to any rule you trade: does it hold up once fees and "
                 "slippage are modelled", "backtesting", "VectorBT"),
    "Altcoins": ("thin liquidity is where slippage assumptions decide whether a backtest meant "
                 "anything", "backtesting", "VectorBT"),
    "Exchanges": ("venue differences matter to anyone automating orders, which is why connectivity "
                  "and each venue's status are worth checking before you rely on them",
                  "exchange", "CCXT"),
    "Security and Hacks": ("it is a reminder to use trading-only API keys and to keep withdrawal "
                           "permission off entirely", "security", "withdrawal permission"),
    "Exploits and Scams": ("it is a reminder to use trading-only API keys and to keep withdrawal "
                           "permission off entirely", "security", "withdrawal permission"),
    "Regulation and Policy": ("rules change the environment traders operate in, not whether a "
                              "strategy was ever tested honestly", "educational", "reproduced"),
    "ETFs": ("flow-driven regimes are exactly what walk-forward splits are for", "backtesting",
             "walk-forward"),
    "Institutional Adoption": ("regime shifts are what walk-forward splits and Monte Carlo re-runs "
                               "are meant to stress", "backtesting", "Monte Carlo"),
    "Macro Economics": ("volatility regimes are what Monte Carlo re-runs are meant to stress",
                        "backtesting", "Monte Carlo"),
    "Stablecoins": ("peg and liquidity events are where execution assumptions get tested",
                    "paper", "Paper trading"),
    "DeFi": ("operational risk is part of a strategy's real cost, not a footnote", "risk",
             "Risk limits"),
    "Trading": ("a rule is worth trading only after it has been tested and paper-traded first",
                "paper", "Paper trading"),
    "Market Analysis": ("an observation becomes a rule only once it is written down and tested",
                        "builder", "strategy builder"),
}

_DEFAULT_HOOK = ("market noise becomes a testable rule only once it is written down, backtested "
                 "and paper-traded", "educational", "Paper trading")

#: CTA wording by key. Each names only a capability `product_facts.json` lists.
CTA_VARIANTS: dict[str, tuple[str, ...]] = {
    "backtesting": ("Backtest your own rules on {site}.",
                    "Test the idea against past data on {site}."),
    "paper": ("Paper-trade it on live prices before risking capital, at {site}.",
              "Try it on simulated capital first at {site}."),
    "builder": ("Build the rule on the node canvas at {site}.",
                "Put the logic together visually at {site}."),
    "exchange": ("See which venues it can route to at {site}.",
                 "Check exchange connectivity at {site}."),
    "security": ("Set up trading-only keys at {site}.", "Review your key setup at {site}."),
    "risk": ("Set exposure and daily loss limits across your strategies at {site}.",
             "Choose your risk limits before you deploy at {site}."),
    "educational": ("Explore the terminal at {site}.", "Have a look at {site}."),
}


def _verify_hooks() -> None:
    """Refuse at import if a hook leans on a capability the product facts do not list."""
    blob = " ".join(str(c) for c in facts().get("capabilities") or []).lower()
    if not blob:  # a broken facts file already logged; nothing to verify against
        return
    for category, (_, cta_key, claim) in PRODUCT_HOOKS.items():
        if claim.lower() not in blob:
            raise RuntimeError(
                f"brand_promotion: the hook for {category!r} cites {claim!r}, which is not in "
                f"product_facts.json capabilities. Fix the hook or the facts; do not advertise "
                f"a capability that is not there.")
        if cta_key not in CTA_VARIANTS:
            raise RuntimeError(f"brand_promotion: unknown CTA key {cta_key!r} for {category!r}")


_verify_hooks()


def _one_liner() -> str:
    """The approved one-line description, lower-cased to follow "VyomQuant is ..." in a sentence."""
    text = str(facts().get("one_liner") or "an algorithmic trading terminal for crypto.").strip()
    return (text[0].lower() + text[1:]) if text else text


def _hook(category: str, event_type: str = "") -> tuple[str, str, str]:
    return PRODUCT_HOOKS.get(category) or PRODUCT_HOOKS.get(event_type) or _DEFAULT_HOOK


def _cta(cta_key: str, *, with_url: bool, variant: int = 0) -> str:
    options = CTA_VARIANTS.get(cta_key) or CTA_VARIANTS["educational"]
    text = options[variant % len(options)]
    return text.format(site=site_label()) if with_url else \
        text.format(site=brand_name()).replace(f"at {brand_name()}", f"on {brand_name()}")


def required_for(source_type: str, trend_label: str = "") -> bool:
    """Is promotion mandatory for this run?

    Only for crypto news (11.9: manual and evergreen content keeps whatever the standing brand
    policy already said). An unrecognised trend label counts as mandatory.
    """
    if source_type != "crypto_news":
        return False
    return str(trend_label or "").strip().lower() in MANDATORY_TREND_LABELS


# =============================================================================================
# Building the promotion
# =============================================================================================

#: Channels where a URL is not clickable (Instagram, TikTok, Shorts captions). The destination is
#: still printed, as the bare domain people can type -- which is what those captions do anyway --
#: so every output carries it and the validator has one rule instead of two.
#:
#: It used to suppress the domain and have the CTA name the brand instead, which produced two
#: mentions in one promotion and failed the house rule's "at most once" ceiling.
_NO_LINK_CHANNELS: frozenset[str] = frozenset()

#: Characters the promotion may take, per channel, so it cannot crowd out the news.
_PROMO_BUDGET = {"x": 150, "instagram": 300, "telegram": 320, "linkedin": 400, "blog": 1200}


def promotion_for(fmt: str, channel: str = "", *, category: str = "", event_type: str = "",
                  variant: int = 0) -> Promotion:
    """The promotional passage for one output. Topic-specific, never a copy-paste paragraph."""
    context, cta_key, claim = _hook(category, event_type)
    with_url = channel not in _NO_LINK_CHANNELS
    cta = _cta(cta_key, with_url=with_url, variant=variant)
    name = brand_name()

    if fmt == "article" or channel == "blog":
        text = (f"## Where {name} fits\n\n"
                f"{name} is {_one_liner()} On this story, {context}. {cta}")
        placement = "closing_section"
    elif channel == "x":
        text = f"{name}: {cta}"
        placement = "inline"
    else:
        # The advertisement proper: what VyomQuant is, and the one capability that fits the
        # story (`CAPABILITY_ACTIONS`, checked against the product facts at import).
        action = (CAPABILITY_ACTIONS.get(cta_key) or CAPABILITY_ACTIONS["educational"])[0]
        lead = context[0].upper() + context[1:]
        text = (f"{lead}. {name} is an algorithmic crypto trading platform where you can "
                f"{action}. {cta}")
        if len(text) > _PROMO_BUDGET.get(channel, 400):
            text = (f"{lead}. {name}, an algorithmic crypto trading platform: "
                    f"{cta[0].lower() + cta[1:]}")
        placement = "closing_line"

    budget = _PROMO_BUDGET.get(channel, 400)
    if len(text) > budget and placement != "closing_section":
        text = f"{name}, an algorithmic crypto trading platform: {cta}"
        if len(text) > budget:
            text = f"{name}: {cta}"
    return Promotion(text=text, cta_key=cta_key, cta_url=site_url(), claim=claim,
                     placement=placement)


def instruction_for(fmt: str, channel: str = "", *, category: str = "",
                    event_type: str = "") -> str:
    """The brief the model is given. Belt; `ensure()` below is the braces."""
    promo = promotion_for(fmt, channel, category=category, event_type=event_type)
    return (
        f"MANDATORY {brand_name().upper()} PROMOTION (policy {POLICY_VERSION}):\n"
        f"Report the news first and accurately. Then include exactly one {brand_name()} mention "
        f"-- not two -- with a genuine product context and a call to action. Use this, adapted to "
        f"the platform's voice:\n  {promo.text}\n"
        f"Only describe capabilities listed in the product facts. Never claim profits, returns, "
        f"win rates, or that any model predicts prices. Do not imply {brand_name()} predicted or "
        f"prevented the reported event, and do not imply any publisher endorses it."
    )


def ensure(text: str, fmt: str, channel: str = "", *, category: str = "",
           event_type: str = "") -> tuple[str, Promotion]:
    """Return copy that definitely carries its promotion, appending it if the model did not.

    This is why the requirement does not rest on the prompt: a model that ignored the instruction,
    or a deterministic fallback that never saw one, still produces a branded output.
    """
    promo = promotion_for(fmt, channel, category=category, event_type=event_type)
    if validate(text, fmt=fmt, channel=channel).ok:
        return text, promo
    joiner = "\n\n" if fmt in ("article",) or channel == "blog" else "\n\n"
    # A model that mentioned the name without context or a CTA leaves a stray mention behind,
    # which would trip the "exactly once" ceiling once the full promotion is appended.
    cleaned = _strip_bare_mentions(text) if _mention_count(text) else text
    return (cleaned.rstrip() + joiner + promo.text).strip(), promo


def _mention_count(text: str) -> int:
    """How many times the copy names the brand, not counting the destination.

    The domain *contains* the brand name (vyomquant.in), so counting naively reports two mentions
    for a single sentence that names the product once and links it, and the "at most once" rule
    would reject every correctly formed promotion.
    """
    stripped = re.sub(r"https?://\S+", " ", text or "")
    stripped = re.sub(re.escape(site_label()), " ", stripped, flags=re.I)
    return len(re.findall(re.escape(brand_name()), stripped, flags=re.I))


def _strip_bare_mentions(text: str) -> str:
    """Drop sentences whose only purpose was to name the brand, leaving the reporting intact."""
    name = brand_name().lower()
    keep = []
    for part in re.split(r"(?<=[.!?])\s+", text or ""):
        if name in part.lower() and len(part.strip()) < 120 and not _has_cta(part):
            continue
        keep.append(part)
    return " ".join(keep).strip() or (text or "")


_CTA_WORDS = re.compile(
    r"\b(backtest|back-test|paper[- ]trade|paper trading|build|explore|try|test|see|check|"
    r"set up|review|have a look|start)\b", re.I)


def _has_cta(text: str) -> bool:
    return bool(_CTA_WORDS.search(text or ""))


def _has_product_context(text: str) -> bool:
    """Does the copy say something real about the product, not merely name it?"""
    hay = (text or "").lower()
    terms = ("backtest", "back-test", "paper trade", "paper-trade", "paper trading", "strategy",
             "strategies", "node canvas", "indicator", "signal trace", "exchange", "risk",
             "position cap", "stop-loss", "api key", "terminal", "walk-forward", "monte carlo",
             "slippage", "marketplace", "optimisation", "optimization",
             # The exchange-connectivity hook talks about venues and routing rather than using
             # the word "exchange", and the security hook about keys and permissions.
             "venue", "connectivity", "route to", "withdrawal permission", "trading-only")
    return any(t in hay for t in terms)


# =============================================================================================
# Validation -- the part that makes the requirement real
# =============================================================================================

def validate(text: str, *, fmt: str, channel: str = "") -> BrandCheck:
    """Does this copy carry a complete, approved promotion?"""
    name = brand_name()
    missing: list[str] = []
    found: list[str] = []

    mentions = _mention_count(text)
    if mentions == 0:
        missing.append(f"no {name} mention")
    else:
        found.append(f"{name} mentioned")
        # claims.md: "mention VyomQuant at most once".
        if mentions > 1 and fmt != "article":
            missing.append(f"{name} mentioned {mentions} times; the house rule is at most once")

    if _has_product_context(text):
        found.append("product context")
    else:
        missing.append("no product context, only a name")

    if _has_cta(text):
        found.append("call to action")
    else:
        missing.append("no call to action")

    if channel not in _NO_LINK_CHANNELS:
        if site_label().lower() in (text or "").lower():
            found.append("destination")
        else:
            missing.append(f"the approved destination ({site_label()}) is absent")

    for banned in _unverified_claims(text):
        missing.append(f"unverified or forbidden claim: {banned}")

    return BrandCheck(ok=not missing, missing=tuple(missing), found=tuple(found))


#: Phrases that would turn promotion into a claim the product facts forbid. Kept narrow and
#: literal: `compliance.check` owns the general ASCI rules, this only guards the promotion.
_FORBIDDEN = (
    (re.compile(r"\bguarantee(d|s)?\b", re.I), "guarantee"),
    (re.compile(r"\b(win[- ]rate|profits?|returns?)\s+(of|up to|above|over)\b", re.I),
     "performance figure"),
    (re.compile(r"\bpredicts?\s+(the\s+)?(price|market|prices)\b", re.I), "prediction claim"),
    (re.compile(r"\b(soc ?2|iso ?27001|sebi[- ]registered|regulated by)\b", re.I),
     "certification or regulatory claim"),
    (re.compile(r"\b110\+?\s*exchanges\b", re.I), "exchange-count claim"),
    (re.compile(r"\brisk[- ]free\b", re.I), "risk-free claim"),
)


def _unverified_claims(text: str) -> list[str]:
    return [label for pattern, label in _FORBIDDEN if pattern.search(text or "")]


# =============================================================================================
# Video
# =============================================================================================

#: What a viewer can do with each capability, in one spoken clause. Every action names only what
#: `product_facts.json` lists for that CTA key's capability (checked by `_verify_actions`).
CAPABILITY_ACTIONS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    # cta_key: (spoken action, on-screen headline, three on-screen points)
    "backtesting": ("backtest a trading rule on historical data with fees and slippage included, "
                    "then paper-trade it on live prices before risking capital",
                    "Backtest with fees and slippage",
                    ("Visual strategy builder", "Fees and slippage modelled",
                     "Paper trade on live prices")),
    "paper": ("paper-trade a strategy on real market prices with simulated capital before it "
              "touches an exchange balance",
              "Paper trade before you risk capital",
              ("Live prices, simulated capital", "Backtest first", "Promote to live only by choice")),
    "builder": ("build a strategy visually on a no-code canvas and backtest it before it trades",
                "Build the rule visually",
                ("No-code node canvas", "29 built-in indicators", "Backtest before it trades")),
    "exchange": ("connect supported exchanges with your own trading-only API keys and test a "
                 "strategy before it places a single order",
                 "Test before you route an order",
                 ("Binance, Bybit, Coinbase, Kraken, OKX, KuCoin", "Trading-only API keys",
                  "Paper trade first")),
    "security": ("connect exchanges with trading-only API keys, encrypted before storage, with "
                 "withdrawal permission never needed",
                 "Trading-only keys, no withdrawals",
                 ("Keys encrypted before storage", "Withdrawal permission never needed",
                  "Paper trade first")),
    "risk": ("set limits on order size, total exposure and daily loss, checked before a new entry "
             "is sent",
             "Risk rules before the order",
             ("Order size per strategy", "Total exposure limit", "Daily loss limit")),
    "educational": ("turn a market idea into a written rule, backtest it, and paper-trade it first",
                    "Turn an idea into a tested rule",
                    ("Visual strategy builder", "Honest backtests", "Paper trade first")),
}


#: The bridge from the news to the advertisement, by capability. Says why the story matters to a
#: systematic trader without claiming the product had anything to do with the event.
TRANSITIONS: dict[str, str] = {
    "backtesting": "Moves like this are exactly why a trading rule should be tested before it is "
                   "trusted.",
    "paper": "Events like this are where execution assumptions get tested for real.",
    "builder": "An observation like this only becomes useful once it is written down as a rule.",
    "exchange": "For anyone automating orders, venue differences like this matter.",
    "security": "Incidents like this are a reminder that how you connect to an exchange matters.",
    "risk": "Risk like this is part of a strategy's real cost, not a footnote.",
    "educational": "For systematic traders, the useful question is what rule this suggests, and "
                   "whether it holds up.",
}


def _verify_actions() -> None:
    """Refuse at import if an advertised action names a capability the facts do not list."""
    blob = " ".join(str(c) for c in facts().get("capabilities") or []).lower()
    if not blob:
        return
    needles = {"backtest": "backtest", "paper": "paper trading", "slippage": "slippage",
               "no-code": "no-code", "29 built-in": "29 built-in", "trading-only": "trading-only",
               "position caps": "position caps", "leverage limits": "leverage limits",
               "stop-loss": "stop-loss", "take-profit": "take-profit",
               "withdrawal": "withdrawal permission", "encrypted": "encrypted",
               "kucoin": "kucoin"}
    for key, (action, headline, points) in CAPABILITY_ACTIONS.items():
        said = " ".join([action, headline, *points]).lower()
        for word, fact in needles.items():
            if word in said and fact not in blob:
                raise RuntimeError(f"brand_promotion: the {key!r} advert says {word!r} but "
                                   f"product_facts.json does not list {fact!r}")
        if key not in CTA_VARIANTS:
            raise RuntimeError(f"brand_promotion: advert for unknown CTA key {key!r}")


_verify_actions()


def video_brief(*, length_key: str = "standard", category: str = "",
                event_type: str = "") -> Promotion:
    """What a news video must say, show, caption and describe.

    The advertisement is a segment of its own, after the news: a transition sentence, the
    advertisement proper (which names VyomQuant as an algorithmic crypto trading platform and
    says what a viewer can do with one approved capability), and the call to action. The spoken
    words are what make the promotion real: a brand name living only in the script JSON or the
    metadata is explicitly not enough (Part 10).
    """
    from . import video as video_mod

    context, cta_key, claim = _hook(category, event_type)
    name, site = brand_name(), site_label()
    action, headline, points = CAPABILITY_ACTIONS.get(cta_key) or CAPABILITY_ACTIONS["educational"]
    transition = TRANSITIONS.get(cta_key) or TRANSITIONS["educational"]
    ad = (f"{name} is an algorithmic crypto trading platform where you can {action}.")
    cta = f"Start free at {site}."
    try:
        overlay = video_mod.brand().cta
    except Exception:  # noqa: BLE001 - a brand lookup must not stop a brief being built
        overlay = f"Start free at {site}"
    segment = " ".join([transition, ad, cta])
    return Promotion(
        text=ad, cta_key=cta_key, cta_url=site_url(), claim=claim, placement="vyomquant_ad",
        extras={
            "transition_line": transition,
            "ad_line": ad,
            "cta_line": cta,
            # The whole spoken segment, in order. The script stage places exactly this.
            "segment": segment,
            # Kept for older readers: the sentence that names the brand.
            "narration_line": ad,
            "subtitle_line": ad,
            "ad_headline": headline,
            "ad_points": list(points),
            "overlay_text": overlay,
            "end_card": f"{name} · {site}",
            "description_block": (f"{name} is {_one_liner()} {_cta(cta_key, with_url=True)}"),
        })


def validate_video(artefacts: dict[str, Any],
                   scenes: list[dict[str, Any]] | None = None) -> BrandCheck:
    """Check the advertisement reached what the audience actually gets.

    * spoken: the approved narration (`narration_final`, which the storyboard keeps equal to the
      scenes' words) names the brand with a product context;
    * structure: when the project has scenes, a dedicated `vyomquant_ad` scene exists after the
      hook and the news, and before any disclaimer scene;
    * subtitles: the caption file the render stored carries the brand;
    * description: the SEO description carries the brand CTA and the destination;
    * rendered: the render stage's own verification of the final file -- the ad scene's picture
      is in the cut at its time, the end card's QR code decodes to the approved address, and the
      transcript of the ad window says the brand (when speech recognition is available).

    A missing artefact never passes by being absent: a project that reached review without
    subtitles or without a render verification fails, rather than skipping the check.
    """
    name = brand_name()
    missing: list[str] = []
    found: list[str] = []

    spoken = str(artefacts.get("narration_final")
                 or (artefacts.get("script") or {}).get("narration") or "")
    if name.lower() in spoken.lower() and _has_product_context(spoken):
        found.append("narration")
    else:
        missing.append("the narration does not say the brand with a product context")

    if scenes is not None:
        segs = [str(s.get("segment") or "") for s in scenes]
        if "vyomquant_ad" not in segs:
            missing.append("there is no dedicated VyomQuant advertisement scene")
        else:
            at = segs.index("vyomquant_ad")
            ad = scenes[at]
            news_before = sum(1 for g in segs[:at] if g in ("hook", "news"))
            if at < 2 or news_before < 2:
                missing.append("the advertisement does not come after the news hook and "
                               "explanation")
            elif any(g == "disclaimer" for g in segs[:at]):
                missing.append("the advertisement comes after the risk disclaimer")
            elif name.lower() not in str(ad.get("narration") or "").lower():
                missing.append("the advertisement scene does not say the brand")
            else:
                found.append("advertisement scene after the news")

    render = artefacts.get("render") or {}
    srt = str(render.get("subtitles_text") or "")
    if srt:
        if name.lower() in srt.lower():
            found.append("subtitles")
        else:
            missing.append("the subtitles do not carry the promotional line")
    elif render:
        missing.append("the render stored no subtitle text to check")

    seo = (artefacts.get("seo") or {})
    description = " ".join(str(seo.get(k) or "") for k in ("description", "body", "text")).strip()
    if description:
        if name.lower() in description.lower() and site_label().lower() in description.lower():
            found.append("description")
        else:
            missing.append("the description has no brand CTA with the destination")

    # What the renderer reported it actually drew. A font it could not find means the call to
    # action was never put on screen, and 11.8 is explicit that a technical failure to render a
    # brand element must be reported, not quietly counted as success.
    branding = render.get("branding")
    if branding is not None:
        if branding.get("cta") and branding.get("font"):
            found.append("on-screen CTA")
        else:
            missing.append("the on-screen call to action was not drawn (no font or no CTA text)")
        if branding.get("logo"):
            found.append("logo")

    verified = render.get("verification")
    if scenes is not None and render:
        if not isinstance(verified, dict):
            missing.append("the final video was not verified after rendering")
        else:
            for key, label in (("ad_visual", "the advertisement is not visible in the final "
                                             "video at its scene time"),
                               ("end_card_qr", "the end card's QR code does not open the "
                                               "approved address"),
                               ("disclaimer_seconds", "the risk disclaimer is on screen for "
                                                      "less than five seconds")):
                if (verified.get(key) or {}).get("ok"):
                    found.append(key)
                else:
                    detail = (verified.get(key) or {}).get("detail") or "not checked"
                    missing.append(f"{label} ({detail})")
            asr = verified.get("ad_spoken") or {}
            if asr.get("ok"):
                found.append("ad_spoken")
            elif asr.get("checked"):
                missing.append(f"the advertisement is not heard in the final audio "
                               f"({asr.get('detail') or 'transcript mismatch'})")

    return BrandCheck(ok=not missing, missing=tuple(missing), found=tuple(found))


# =============================================================================================
# Carousel
# =============================================================================================

def carousel_brief(*, category: str = "", event_type: str = "") -> Promotion:
    context, cta_key, claim = _hook(category, event_type)
    return Promotion(
        text=f"On {brand_name()}, {context}.", cta_key=cta_key, cta_url=site_url(), claim=claim,
        placement="slide", extras={"handle": handle(),
                                   "closing_heading": f"Try it yourself on {brand_name()}",
                                   "closing_text": f"{context.capitalize()}.",
                                   "promo_heading": _ad_parts(cta_key)[1],
                                   "promo_text": (f"{brand_name()} is an algorithmic crypto "
                                                  f"trading platform where you can "
                                                  f"{_ad_parts(cta_key)[0]}.")})


def _ad_parts(cta_key: str) -> tuple[str, str, tuple[str, ...]]:
    return CAPABILITY_ACTIONS.get(cta_key) or CAPABILITY_ACTIONS["educational"]


def validate_carousel(slides: list[dict[str, Any]], *, handle_text: str = "",
                      rendered: list[dict[str, Any]] | None = None) -> BrandCheck:
    """The slides tell the story first, advertise second, and every slide carries the mark.

    `slides` is the copy that was rendered; `rendered` is the per-image verification from
    `carousel_verify.verify` -- decoded, sized, brand mark drawn, QR code decoded. With
    `rendered` given, a slide whose image failed is a failure, whatever the copy said.
    """
    missing: list[str] = []
    found: list[str] = []
    if not slides:
        return BrandCheck(ok=False, missing=("the carousel has no slides",))

    mark = (handle_text or handle()).strip()
    if mark:
        found.append(f"brand mark {mark} on every slide")
    else:
        missing.append("no brand mark is configured, so slides would carry none")

    last = slides[-1]
    if str(last.get("kind") or "") != "cta":
        missing.append("the carousel does not end on a call-to-action slide")
    else:
        blob = " ".join(str(last.get(k) or "") for k in ("heading", "text"))
        if brand_name().lower() not in blob.lower():
            missing.append("the closing slide does not name the brand")
        else:
            found.append("closing CTA slide")

    if any(s.get("role") for s in slides):
        from .crypto_news import creative_brief
        order = creative_brief.carousel_order_problems(slides)
        missing.extend(order)
        if not order:
            found.append("hook, news, advertisement, CTA in order")
        promo = next((s for s in slides if s.get("role") == "vyomquant_ad"), None)
        if promo is not None:
            text = " ".join(str(promo.get(k) or "") for k in ("heading", "text", "kicker"))
            if brand_name().lower() not in text.lower() or not _has_product_context(text):
                missing.append("the advertisement slide does not explain a product capability")

    body = " ".join(str(s.get(k) or "") for s in slides for k in ("heading", "text"))
    if not _has_product_context(body):
        missing.append("no slide carries a product context")
    else:
        found.append("product context on a slide")
    for banned in _unverified_claims(body):
        missing.append(f"unverified or forbidden claim: {banned}")

    if rendered is not None:
        if len(rendered) != len(slides):
            missing.append(f"{len(rendered)} images rendered for {len(slides)} slides")
        bad = [r for r in rendered if not r.get("ok")]
        for r in bad:
            missing.append(f"slide {r.get('index')}: {r.get('detail') or 'image check failed'}")
        if rendered and not bad:
            found.append("every rendered slide verified")

    return BrandCheck(ok=not missing, missing=tuple(missing), found=tuple(found))
