"""Deterministic crypto news categorization, asset extraction, keywords, and sentiment.

Covers all 20 required categories with anti-false-positive asset matching and zero mandatory AI
dependency.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..db import q

#: Required 20 categories.
CATEGORIES: tuple[str, ...] = (
    "Bitcoin",
    "Ethereum",
    "Altcoins",
    "DeFi",
    "Stablecoins",
    "Exchanges",
    "Regulation and Policy",
    "Institutional Adoption",
    "ETFs",
    "Blockchain Infrastructure",
    "Layer 2",
    "Web3",
    "NFTs",
    "Security and Hacks",
    "Exploits and Scams",
    "Token Launches",
    "Mining",
    "Market Analysis",
    "Macro Economics",
    "AI and Crypto",
)

#: Keyword rules per category (phrase match, case-insensitive, word boundaries).
_CATEGORY_RULES: dict[str, tuple[str, ...]] = {
    "Bitcoin": ("bitcoin", "btc", "satoshi", "halving", "lightning network", "ordinals", "brc-20"),
    "Ethereum": ("ethereum", "ether", "vitalik", "pectra", "dencun", "erc-20", "eip-", "beacon chain"),
    "Altcoins": ("altcoin", "altcoins", "solana", "cardano", "ripple", "xrp", "avalanche", "dogecoin",
                 "shiba inu", "chainlink", "polkadot", "sui", "aptos", "toncoin", "memecoin", "meme coin"),
    "DeFi": ("defi", "decentralized finance", "dex", "amm", "uniswap", "aave", "makerdao", "curve",
             "compound", "liquidity pool", "yield farming", "lending protocol", "tvl", "total value locked",
             "restaking", "eigenlayer", "liquid staking", "lido"),
    "Stablecoins": ("stablecoin", "stablecoins", "usdt", "usdc", "tether", "circle", "dai", "usde",
                    "fdusd", "pyusd", "depeg", "peg"),
    "Exchanges": ("binance", "coinbase", "kraken", "bybit", "okx", "kucoin", "bitget", "upbit",
                  "crypto exchange", "exchange outage", "listing", "delisting", "order book",
                  "spot trading", "perpetual futures", "derivatives", "open interest"),
    "Regulation and Policy": ("sec", "cftc", "fiu-ind", "fiu", "rbi", "sebi", "mica", "regulation",
                              "regulatory", "lawsuit", "enforcement", "subpoena", "bill", "senate",
                              "congress", "treasury", "sanctions", "ofac", "compliance", "ban",
                              "licensing", "license", "policy", "tax", "tds", "crypto tax", "court ruling"),
    "Institutional Adoption": ("institutional", "blackrock", "fidelity", "jpmorgan", "goldman sachs",
                               "microstrategy", "strategy inc", "treasury reserve", "corporate bitcoin",
                               "hedge fund", "asset manager", "pension fund", "sovereign wealth",
                               "custody", "bank adoption", "tokenization", "rwa"),
    "ETFs": ("etf", "etfs", "spot bitcoin etf", "spot ether etf", "spot ethereum etf", "inflow",
             "outflow", "etf flows", "gbtc", "ibit", "fbtc", "etha", "s-1", "19b-4"),
    "Blockchain Infrastructure": ("validator", "node", "consensus", "rpc", "oracle", "bridge",
                                "cross-chain", "interoperability", "mainnet", "testnet", "upgrade",
                                "hard fork", "protocol upgrade", "data availability", "celestia"),
    "Layer 2": ("layer 2", "layer-2", "l2", "rollup", "rollups", "arbitrum", "optimism", "base",
                "zksync", "starknet", "polygon", "linea", "scroll", "zk-rollup", "blast"),
    "Web3": ("web3", "dapp", "dapps", "decentralized app", "wallet", "metamask", "ens", "dao",
             "decentralized identity", "depin", "socialfi"),
    "NFTs": ("nft", "nfts", "opensea", "blur", "ordinals collection", "collectibles",
             "bored ape", "cryptopunks", "digital art"),
    "Security and Hacks": ("hack", "hacked", "breach", "vulnerability", "zero-day", "private key",
                           "compromised", "incident", "security audit", "bug bounty", "outage",
                           "hot wallet", "multisig", "attack"),
    "Exploits and Scams": ("exploit", "exploited", "rug pull", "rugpull", "scam", "phishing",
                           "ponzi", "fraud", "drainer", "drain", "flash loan attack", "stolen",
                           "laundering", "mixer", "fake token", "pump and dump"),
    "Token Launches": ("token launch", "tge", "airdrop", "ico", "ido", "ieo", "launchpad",
                       "tokenomics", "unlock", "token unlock", "presale", "genesis"),
    "Mining": ("mining", "miner", "miners", "hashrate", "hash rate", "asic", "difficulty",
               "block reward", "halving", "mining pool", "foundry", "riot platforms", "marathon"),
    "Market Analysis": ("market analysis", "price", "rally", "surge", "plunge", "sell-off",
                        "volatility", "liquidation", "liquidations", "short squeeze", "funding rate",
                        "bullish", "bearish", "breakout", "support level", "resistance",
                        "all-time high", "ath", "volume", "liquidity", "on-chain"),
    "Macro Economics": ("fed", "federal reserve", "interest rate", "rate cut", "rate hike",
                        "inflation", "cpi", "fomc", "gdp", "recession", "dollar", "dxy", "treasury yield",
                        "tariff", "tariffs", "macro", "central bank", "boj", "ecb", "payroll", "jobs report"),
    "AI and Crypto": ("ai agent", "ai token", "ai and crypto", "artificial intelligence",
                      "bittensor", "fetch.ai", "render", "gpu compute", "decentralized ai",
                      "llm", "autonomous agent", "on-chain ai", "ai coin"),
}

#: Asset extraction table: symbol -> (full_names_case_insensitive, ambiguous_english_word).
#: Ambiguous symbols require either `$SYMBOL` cashtag, exact ALL-CAPS match with crypto context,
#: or an unambiguous full project name.
_ASSETS: dict[str, tuple[tuple[str, ...], bool]] = {
    "BTC": (("bitcoin", "btc"), False),
    "ETH": (("ethereum", "ether"), False),
    "SOL": (("solana",), False),
    "BNB": (("binance coin", "bnb chain"), False),
    "XRP": (("ripple",), False),
    "ADA": (("cardano",), False),
    "DOGE": (("dogecoin",), False),
    "AVAX": (("avalanche",), False),
    "LINK": (("chainlink",), True),   # 'link' is common English word
    "DOT": (("polkadot",), True),     # 'dot' is common English word
    "MATIC": (("polygon",), False),
    "POL": (("polygon ecosystem token",), True),
    "UNI": (("uniswap",), True),      # 'uni' is common word
    "AAVE": (("aave",), False),
    "MKR": (("makerdao",), False),
    "ARB": (("arbitrum",), True),
    "OP": (("optimism",), True),      # 'op' is common abbreviation
    "SUI": (("sui network", "sui blockchain"), True),
    "APT": (("aptos",), True),        # 'apt' is common English word
    "NEAR": (("near protocol",), True),  # 'near' is common English word
    "ATOM": (("cosmos",), True),      # 'atom' is common English word
    "LTC": (("litecoin",), False),
    "BCH": (("bitcoin cash",), False),
    "TON": (("toncoin",), True),      # 'ton' is common English word
    "SHIB": (("shiba inu",), False),
    "TRX": (("tron",), True),
    "USDT": (("tether",), False),
    "USDC": (("usd coin",), False),
    "DAI": (("makerdao dai",), True),
    "TAO": (("bittensor",), False),
    "INJ": (("injective",), False),
    "PEPE": (("pepe coin",), False),
    "ONE": (("harmony one",), True),
    "RUN": (("thorchain",), True),
    "GAS": (("neo gas",), True),
    "KEY": (("selfkey",), True),
    "AI": (("sleepless ai",), True),  # Never treat generic "AI" as a crypto ticker
}

_KNOWN_ENTITIES: tuple[str, ...] = (
    "Binance", "Coinbase", "Kraken", "Bybit", "OKX", "KuCoin", "BlackRock", "Fidelity",
    "Grayscale", "SEC", "CFTC", "Federal Reserve", "FIU-IND", "RBI", "SEBI", "Tether",
    "Circle", "Uniswap", "Aave", "EigenLayer", "Lido", "Strategy", "MicroStrategy",
    "JPMorgan", "Goldman Sachs", "Vitalik Buterin", "Arbitrum", "Optimism", "Base",
    "MetaMask", "OpenSea", "Glassnode", "Messari", "Coin Center",
)

_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "hack_exploit": ("hack", "hacked", "exploit", "exploited", "drain", "drainer", "stolen", "breach", "rug pull"),
    "regulatory_action": ("lawsuit", "sues", "sued", "fine", "fined", "penalty", "subpoena", "enforcement", "ban", "banned", "approves", "approved", "rejects"),
    "etf_flow": ("etf", "inflow", "outflow", "s-1", "19b-4"),
    "exchange_event": ("lists", "listing", "delists", "delisting", "outage", "halts withdrawals", "suspends"),
    "market_move": ("surge", "surges", "plunge", "plunges", "rally", "rallies", "all-time high", "liquidation", "liquidations", "crash", "breakout"),
    "protocol_upgrade": ("upgrade", "hard fork", "mainnet", "launch", "launches", "release", "releases"),
    "macro_event": ("rate cut", "rate hike", "fomc", "cpi", "inflation", "interest rate", "fed "),
    "partnership": ("partners", "partnership", "integrates", "integration", "acquires", "acquisition"),
}

_POS_WORDS = frozenset({
    "surge", "surges", "rally", "rallies", "gain", "gains", "bullish", "approval", "approved",
    "inflow", "inflows", "adoption", "launch", "launches", "milestone", "growth", "breakout",
    "high", "record", "partnership", "upgrade", "recovery", "boost",
})
_NEG_WORDS = frozenset({
    "hack", "hacked", "exploit", "exploited", "crash", "crashes", "plunge", "plunges",
    "drop", "drops", "bearish", "lawsuit", "ban", "banned", "fraud", "scam", "stolen",
    "outflow", "outflows", "liquidation", "liquidations", "outage", "bankruptcy", "fine",
    "investigation", "warning", "depeg", "vulnerability", "breach",
})

_CRYPTO_CONTEXT_RE = re.compile(
    r"\b(?:token|coin|crypto|blockchain|protocol|network|price|trading|exchange|defi|l2|mainnet|wallet|etf)\b",
    re.IGNORECASE,
)


@dataclass(slots=True)
class Classification:
    category: str
    categories: list[str]
    subcategory: str
    primary_asset: str | None
    asset_symbols: list[str]
    keywords: list[str]
    entities: list[str]
    event_type: str
    sentiment: str
    sentiment_confidence: float
    provenance: str = "deterministic"


def extract_assets(text: str) -> list[str]:
    """Extract crypto asset symbols while avoiding common English word false positives."""
    if not text:
        return []
    found: dict[str, int] = {}
    has_crypto_ctx = bool(_CRYPTO_CONTEXT_RE.search(text))

    for sym, (names, ambiguous) in _ASSETS.items():
        score = 0
        # 1. Explicit cashtag ($SOL, $LINK, $BTC) is always strong.
        if re.search(rf"\${re.escape(sym)}\b", text):
            score += 3
        # 2. Unambiguous full project name match (case-insensitive).
        for name in names:
            if re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE):
                score += 2
                break
        # 3. Exact uppercase ticker symbol match.
        if sym != "AI":  # Never match bare "AI" as a coin ticker
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(sym)}(?![A-Za-z0-9])", text):
                if not ambiguous:
                    score += 1
                elif has_crypto_ctx:
                    # Extra guard for single-word English-looking symbols (LINK, NEAR, ONE, etc.)
                    if re.search(rf"\b{re.escape(sym)}\s+(?:price|token|coin|crypto|network|protocol|rally|surges|drops|etf|futures)\b",
                                 text):
                        score += 2
                    elif re.search(rf"\b(?:buy|sell|trade|short|long)\s+{re.escape(sym)}\b", text):
                        score += 2
        if score > 0:
            found[sym] = score

    # Sort by confidence/frequency then symbol name.
    return [sym for sym, _ in sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))]


def _match_categories(text_lower: str) -> list[str]:
    scored: list[tuple[int, str]] = []
    for cat in CATEGORIES:
        hits = 0
        for phrase in _CATEGORY_RULES[cat]:
            if re.search(rf"\b{re.escape(phrase)}\b", text_lower):
                hits += 1
        if hits > 0:
            scored.append((hits, cat))
    scored.sort(key=lambda kv: (-kv[0], kv[1]))
    return [cat for _, cat in scored]


def _extract_entities(text: str) -> list[str]:
    found = []
    for ent in _KNOWN_ENTITIES:
        pattern = rf"\b{re.escape(ent)}\b"
        if re.search(pattern, text, re.IGNORECASE if ent != "Base" else 0):
            found.append(ent)
    return found[:12]


def _detect_event_type(text_lower: str) -> str:
    for evt, phrases in _EVENT_TYPES.items():
        for p in phrases:
            if p in text_lower:
                return evt
    return "news"


def _analyze_sentiment(text_lower: str) -> tuple[str, float]:
    tokens = re.findall(r"[a-z]+", text_lower)
    pos = sum(1 for t in tokens if t in _POS_WORDS)
    neg = sum(1 for t in tokens if t in _NEG_WORDS)
    total = pos + neg
    if total == 0:
        return "neutral", 0.50
    if pos > 0 and neg > 0:
        ratio = abs(pos - neg) / total
        if ratio < 0.35:
            return "mixed", round(min(0.85, 0.50 + 0.1 * total), 3)
    if pos > neg:
        conf = min(0.95, 0.55 + 0.12 * (pos - neg))
        return "positive", round(conf, 3)
    conf = min(0.95, 0.55 + 0.12 * (neg - pos))
    return "negative", round(conf, 3)


def _extract_keywords(text_lower: str, cats: list[str], assets: list[str]) -> list[str]:
    kws: list[str] = []
    for cat in cats:
        for phrase in _CATEGORY_RULES.get(cat, ()):
            if phrase in text_lower and phrase not in kws:
                kws.append(phrase)
            if len(kws) >= 10:
                return kws
    for sym in assets:
        s = sym.lower()
        if s not in kws:
            kws.append(s)
    return kws[:12]


def classify(title: str, description: str = "", *, extra_tags: list[str] | None = None) -> Classification:
    """Deterministically categorize a crypto news item or story."""
    combined = f"{title} {description}".strip()
    if extra_tags:
        combined_with_tags = f"{combined} {' '.join(extra_tags)}"
    else:
        combined_with_tags = combined
    lower = combined_with_tags.lower()

    assets = extract_assets(combined)
    cats = _match_categories(lower)
    if not cats:
        if "BTC" in assets:
            cats = ["Bitcoin"]
        elif "ETH" in assets:
            cats = ["Ethereum"]
        elif assets:
            cats = ["Altcoins"]
        else:
            cats = ["Market Analysis"]

    primary = cats[0]
    subcategory = cats[1] if len(cats) > 1 else ""
    entities = _extract_entities(combined)
    event_type = _detect_event_type(lower)
    sentiment, confidence = _analyze_sentiment(lower)
    keywords = _extract_keywords(lower, cats, assets)

    return Classification(
        category=primary,
        categories=cats[:5],
        subcategory=subcategory,
        primary_asset=assets[0] if assets else None,
        asset_symbols=assets[:10],
        keywords=keywords,
        entities=entities,
        event_type=event_type,
        sentiment=sentiment,
        sentiment_confidence=confidence,
        provenance="deterministic",
    )


def categorize_stories(org_id: int, *, limit: int = 200) -> dict[str, Any]:
    """Categorize stories that have not yet been classified or have updated articles."""
    rows = q(
        """SELECT id, primary_title, summary, updated_at
             FROM crypto_news_stories
            WHERE org_id = %s
              AND (categories = '{}' OR primary_asset IS NULL OR updated_at >= now() - interval '2 hours')
            ORDER BY latest_seen_at DESC
            LIMIT %s""",
        (org_id, max(1, int(limit))),
    )
    updated = 0
    for row in rows:
        # Also pull linked article tags/titles to enrich classification.
        items = q(
            """SELECT title, description, metadata
                 FROM crypto_news_story_items si
                 JOIN crypto_news_items i ON i.id = si.item_id
                WHERE si.story_id = %s AND si.org_id = %s
                LIMIT 10""",
            (row["id"], org_id),
        )
        tags: list[str] = []
        extra_text = []
        for it in items:
            extra_text.append(it.get("title") or "")
            meta = it.get("metadata") or {}
            if isinstance(meta, dict):
                tags.extend(str(t) for t in (meta.get("feed_categories") or [])[:5])
        cls = classify(
            row["primary_title"],
            f"{row.get('summary') or ''} {' '.join(extra_text[:3])}",
            extra_tags=tags,
        )
        q(
            """UPDATE crypto_news_stories
                  SET category = %s,
                      categories = %s,
                      subcategory = %s,
                      primary_asset = %s,
                      asset_symbols = %s,
                      keywords = %s,
                      entities = %s,
                      event_type = %s,
                      sentiment = %s,
                      sentiment_confidence = %s,
                      classification_provenance = %s,
                      updated_at = now()
                WHERE id = %s AND org_id = %s""",
            (
                cls.category, cls.categories, cls.subcategory, cls.primary_asset,
                cls.asset_symbols, cls.keywords, cls.entities, cls.event_type,
                cls.sentiment, cls.sentiment_confidence, cls.provenance,
                row["id"], org_id,
            ),
        )
        # Keep item-level categories/assets aligned for search and audit.
        q(
            """UPDATE crypto_news_items i
                  SET category = %s, categories = %s, asset_symbols = %s, updated_at = now()
                 FROM crypto_news_story_items si
                WHERE si.item_id = i.id AND si.story_id = %s AND i.org_id = %s
                  AND (i.category IS NULL OR i.asset_symbols = '{}')""",
            (cls.category, cls.categories, cls.asset_symbols, row["id"], org_id),
        )
        updated += 1
    return {"org_id": org_id, "categorized": updated}
