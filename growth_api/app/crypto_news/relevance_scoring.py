"""VyomQuant audience & product relevance scoring (separate from Trend Score).

A story can be trending globally yet irrelevant to systematic crypto traders, or moderately
covered yet highly relevant to VyomQuant's trading/risk/execution audience.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import config

_TRADING_TERMS: tuple[str, ...] = (
    "trading", "trader", "futures", "perpetual", "derivatives", "options", "liquidity",
    "volatility", "liquidation", "funding rate", "order book", "spread", "slippage",
    "open interest", "volume", "algorithmic", "quant", "systematic", "strategy",
    "arbitrage", "market maker", "leverage", "margin", "short squeeze", "stop-loss",
)

_MARKET_IMPACT_TERMS: tuple[str, ...] = (
    "bitcoin", "btc", "ethereum", "eth", "solana", "etf", "inflow", "outflow",
    "fed", "fomc", "interest rate", "inflation", "cpi", "tariff", "stablecoin",
    "depeg", "blackrock", "fidelity", "institutional", "treasury", "liquidity",
    "all-time high", "crash", "sell-off", "rally", "billions", "billion",
)

_AUDIENCE_TERMS: tuple[str, ...] = (
    "india", "indian", "fiu", "fiu-ind", "rbi", "sebi", "tds", "crypto tax", "retail",
    "regulation", "regulatory", "sec", "cftc", "mica", "compliance", "exchange",
    "withdrawal", "outage", "security", "hack", "exploit", "phishing", "api key",
    "risk management", "drawdown", "position sizing",
)

#: Directly aligned with product_facts.json (Binance, Bybit, Coinbase, Kraken, OKX, KuCoin,
#: indicators, backtesting, paper/live execution, ML signals, risk rules).
_PRODUCT_TERMS: tuple[str, ...] = (
    "binance", "bybit", "coinbase", "kraken", "okx", "kucoin", "ccxt", "api",
    "backtest", "backtesting", "algorithmic", "bot", "automated", "machine learning",
    "xgboost", "indicator", "rsi", "macd", "bollinger", "vwap", "outage", "downtime",
    "fee", "fees", "slippage", "risk", "leverage", "signal", "paper trading",
    "strategy", "execution", "exchange", "futures", "spot",
)

_EDUCATIONAL_TERMS: tuple[str, ...] = (
    "how", "why", "explained", "guide", "analysis", "report", "research", "data",
    "metric", "on-chain", "study", "insight", "breakdown", "structure", "risk",
    "lesson", "post-mortem", "mechanics", "tax", "compliance", "upgrade", "volatility",
)

_LOW_RELEVANCE_TERMS: tuple[str, ...] = (
    "celebrity", "meme", "merch", "fashion", "movie", "music festival", "gossip",
    "influencer drama", "nft art", "pfp", "collectible", "metaverse party", "giveaway",
)


@dataclass(slots=True)
class RelevanceResult:
    relevance_score: float
    components: dict[str, Any]


def _term_score(text_lower: str, terms: tuple[str, ...], *, scale: float = 18.0, base: float = 12.0) -> float:
    hits = sum(1 for t in terms if t in text_lower)
    return round(min(100.0, base + hits * scale), 2)


def compute_relevance(
    story: dict[str, Any],
    *,
    importance: float | None = None,
    weights: dict[str, float] | None = None,
) -> RelevanceResult:
    """Compute separate 0..100 VyomQuant Relevance Score."""
    w = dict(weights or config.relevance_weights())
    text = f"{story.get('primary_title') or ''} {story.get('summary') or ''}".lower()
    cats = set(story.get("categories") or [])
    if story.get("category"):
        cats.add(story["category"])
    assets = set(story.get("asset_symbols") or [])

    c_trading = _term_score(text, _TRADING_TERMS, scale=19.0, base=10.0)
    if cats & {"Exchanges", "Market Analysis"}:
        c_trading = min(100.0, c_trading + 18.0)

    c_market = _term_score(text, _MARKET_IMPACT_TERMS, scale=15.0, base=12.0)
    if assets & {"BTC", "ETH"}:
        c_market = min(100.0, c_market + 14.0)
    elif assets & {"SOL", "BNB", "XRP", "USDT", "USDC"}:
        c_market = min(100.0, c_market + 8.0)

    c_audience = _term_score(text, _AUDIENCE_TERMS, scale=18.0, base=10.0)
    if cats & {"Regulation and Policy", "Security and Hacks", "Exploits and Scams", "Stablecoins"}:
        c_audience = min(100.0, c_audience + 16.0)

    c_product = _term_score(text, _PRODUCT_TERMS, scale=18.0, base=8.0)
    if cats & {"Exchanges", "DeFi"}:
        c_product = min(100.0, c_product + 14.0)

    c_edu = _term_score(text, _EDUCATIONAL_TERMS, scale=18.0, base=16.0)
    if cats & {"Market Analysis", "Regulation and Policy", "Blockchain Infrastructure", "Layer 2", "AI and Crypto"}:
        c_edu = min(100.0, c_edu + 12.0)

    c_imp = float(importance if importance is not None else (story.get("importance_score") or 40.0))
    c_imp = round(max(0.0, min(100.0, c_imp)), 2)

    # Penalize purely promotional/fluff topics.
    noise_hits = sum(1 for t in _LOW_RELEVANCE_TERMS if t in text)
    if cats == {"NFTs"}:
        noise_hits += 1
    penalty = min(28.0, noise_hits * 12.0)

    components_map = {
        "trading": c_trading,
        "market_impact": c_market,
        "audience": c_audience,
        "product": c_product,
        "educational": c_edu,
        "importance": c_imp,
    }
    total_w = sum(max(0.0, float(w.get(k, 0.0))) for k in components_map)
    norm_w = (
        {k: max(0.0, float(w.get(k, 0.0))) / total_w for k in components_map}
        if total_w > 0
        else {k: 1.0 / len(components_map) for k in components_map}
    )
    score = sum(components_map[k] * norm_w[k] for k in components_map) - penalty
    score = round(max(0.0, min(100.0, score)), 2)

    return RelevanceResult(
        relevance_score=score,
        components={
            **components_map,
            "noise_penalty": penalty,
            "weights_applied": {k: round(v, 4) for k, v in norm_w.items()},
        },
    )
