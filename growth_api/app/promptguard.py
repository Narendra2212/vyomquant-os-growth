"""What an AI-generated shot must never show: invented product screens, readable text, balances,
performance figures, testimonials, or rising charts. Shared by every generator (Wan 2.2 footage,
Vizard clip instructions).

Deterministic and case-insensitive, like `compliance.check`, and for the same reason: a model
deciding what is compliant is a model that can be talked out of it. Text, logos, disclaimers and
real product screens are added at render time from real assets, never generated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

PROMPT_BLOCK_PATTERNS: dict[str, str] = {
    "ui_or_screenshot": r"\b(screenshot|screen[- ]?cap|app (?:screen|interface|ui)|user interface"
                        r"|dashboard (?:ui|screen|interface)|trading (?:platform|terminal|app)"
                        r"|exchange (?:interface|screen)|broker(?:age)? (?:screen|interface)"
                        r"|login screen|order book|trading view|candlestick chart)\b",
    "readable_text": r"\b(readable text|legible text|text (?:that )?(?:says|reading|overlay)"
                     r"|words? (?:that )?says?|caption(?:s)? (?:saying|reading)|subtitle"
                     r"|logo (?:of|saying|reading)|brand name|watermark|sign (?:that )?reads)\b",
    "account_or_balance": r"\b(account balance|portfolio value|wallet balance|balance of"
                          r"|profit(?: and loss|/loss| ?& ?loss)|p&l|equity curve"
                          r"|\$[\d,]+(?:\.\d+)? (?:profit|gain|balance|portfolio))\b",
    # The `\w*` suffixes are load-bearing. An earlier version alternated on bare stems and a
    # trailing `\b`, so "40% returns" did not match: `return` consumed six characters and the
    # word boundary then failed against the `s`. Plurals are the normal way a person writes
    # this, which made the rule miss its most likely input.
    "performance_figures": r"\b(win[- ]?rates?|returns? of|roi of|\d+(?:\.\d+)?\s*%\s*"
                           r"(?:return|profit|gain|win|accura|up|down)\w*|backtest results?"
                           r"|performance (?:chart|graph|report)|historical returns?"
                           r"|track record|sharpe)\b",
    "testimonial": r"\b(testimonial|happy customer saying|customer review|client saying"
                   r"|five[- ]star review|success story of)\b",
    "chart_with_numbers": r"\b(chart (?:showing|with) (?:numbers|figures|percentages|gains|"
                          r"profits|returns)|graph (?:showing|with) (?:numbers|figures|"
                          r"percentages|gains|profits|returns)|rising (?:profit|return)"
                          r"|green candles? going up|line going up and to the right)\b",
}


@dataclass(frozen=True, slots=True)
class PromptProblem:
    rule: str
    match: str
    guidance: str


#: One sentence per rule, telling the operator what to do instead. Fixed text: this is rendered,
#: so it carries no prompt content beyond the matched phrase.
PROMPT_GUIDANCE: dict[str, str] = {
    "ui_or_screenshot": "AI video invents interfaces that do not exist. Record the real VyomQuant "
                        "screen, upload it to the media library, and compose it in.",
    "readable_text": "Generated text comes out malformed and unreviewed. Titles, logos, "
                     "captions, disclaimers and CTAs are overlaid during rendering.",
    "account_or_balance": "A generated balance or P&L figure is a fabricated financial claim. "
                          "Never put one on screen, generated or real.",
    "performance_figures": "A return, win rate or backtest figure is a performance claim. "
                           "product_facts.json forbids these anywhere, in any medium.",
    "testimonial": "A generated person praising the product is a fabricated testimonial.",
    "chart_with_numbers": "A rising chart implies a return. Use abstract motion, not a "
                          "performance shape.",
}


def prompt_problems(prompt: str) -> list[PromptProblem]:
    """Every forbidden frame a scene prompt asks for. Empty means the prompt may be submitted.

    Deterministic and case-insensitive, like `compliance.check`, and for the same reason: a
    model deciding what is compliant is a model that can be talked out of it.
    """
    found: list[PromptProblem] = []
    for rule, pattern in PROMPT_BLOCK_PATTERNS.items():
        for match in re.finditer(pattern, prompt or "", flags=re.IGNORECASE):
            found.append(PromptProblem(rule=rule, match=match.group(0),
                                       guidance=PROMPT_GUIDANCE[rule]))
    return found
