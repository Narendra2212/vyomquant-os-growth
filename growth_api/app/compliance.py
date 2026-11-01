"""Deterministic compliance gate for every outbound message and public post.

Rules are based on ASCI's guidelines for Virtual Digital Asset advertising
(in force since 1 April 2022) plus general no-return-claims hygiene. This is a
safety net, not legal advice: have a lawyer review the rule set once.
"""
import re
from dataclasses import dataclass, field, asdict

ASCI_FULL = ("Crypto products and NFTs are unregulated and can be highly risky. "
             "There may be no regulatory recourse for any loss from such transactions.")
ASCI_SHORT = "Crypto products and NFTs are unregulated and risky."

# Public, promotional content must carry the disclaimer.
PUBLIC_CHANNELS = {"x", "telegram", "linkedin", "blog", "ad", "youtube", "instagram", "threads", "facebook",
                   "youtube_short", "reels", "reddit", "quora", "discord", "whatsapp", "devto", "medium",
                   "hashnode", "tradingview", "peerlist", "indiehackers"}

BLOCK_PATTERNS = {
    "return_claim": r"\b(guarantee[ds]?|assured|risk[- ]?free|no[- ]?loss|sure[- ]?shot|"
                    r"100\s*%\s*(accura|win|profit)|double your|get rich|passive income|"
                    r"financial freedom|never lose)\b",
    "percent_profit": r"\d+(\.\d+)?\s*%\s*(returns?|profit|gains?|roi|per\s+(day|week|month))",
    "money_problems": r"\b(solve|fix|end)\s+(your\s+)?(money|financial|debt)\s+(problems?|worries)",
    "regulated_comparison": r"\b(better|safer|beats?|instead of)\b.{0,40}\b(fixed deposits?|FDs?|mutual funds?|"
                            r"stocks?|gold|bank interest|sips?)\b",
    "regulated_terms": r"\b(securities|custodian|depositor(y|ies))\b",
}
WARN_PATTERNS = {
    "currency_word": r"(?<!crypto)(?<!crypto-)\bcurrency\b",
    "backtest_as_promise": r"\bbacktest(ed)?\b.{0,60}\b(will|guarantee|proves?)\b",
    "urgency_pressure": r"\b(last chance|only today|act now|don'?t miss out)\b",
}


@dataclass
class ComplianceResult:
    ok: bool
    blocking: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    fixed_text: str | None = None

    def as_dict(self):
        return asdict(self)


def _find(patterns, text):
    hits = []
    for name, pat in patterns.items():
        for m in re.finditer(pat, text, flags=re.IGNORECASE):
            hits.append({"rule": name, "match": m.group(0)})
    return hits


def check(text: str, channel: str, kind: str = "content") -> ComplianceResult:
    blocking = _find(BLOCK_PATTERNS, text)
    warnings = _find(WARN_PATTERNS, text)
    fixed = None

    if channel in PUBLIC_CHANNELS and kind in ("content", "ad"):
        if ASCI_FULL.split(".")[0].lower() not in text.lower() and ASCI_SHORT.lower() not in text.lower():
            # Auto-append rather than block: the fix is mechanical.
            disclaimer = ASCI_SHORT if channel == "x" else ASCI_FULL
            fixed = f"{text.rstrip()}\n\n{disclaimer}"
            warnings.append({"rule": "asci_disclaimer_added", "match": disclaimer})

    if channel == "email" and "{{unsubscribe_url}}" not in text:
        fixed = f"{(fixed or text).rstrip()}\n\n—\nDon't want these emails? Unsubscribe: {{{{unsubscribe_url}}}}"
        warnings.append({"rule": "unsubscribe_added", "match": "unsubscribe footer"})

    return ComplianceResult(ok=not blocking, blocking=blocking, warnings=warnings, fixed_text=fixed)
