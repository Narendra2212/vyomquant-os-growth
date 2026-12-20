"""Runtime configuration for the Crypto News Intelligence Engine.

Every setting is read dynamically from ``os.environ`` so changes saved in ``/admin/pipeline/setup``
(via ``app/settings.py``) and test monkeypatches take effect without a restart.
"""
from __future__ import annotations

import os


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int, *, minimum: int = 0, maximum: int = 10_000_000) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def _float(name: str, default: float, *, minimum: float = 0.0, maximum: float = 1000.0) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def enabled() -> bool:
    return _flag("CRYPTO_NEWS_ENABLED", True)


def ingest_interval_seconds() -> int:
    return _int("CRYPTO_NEWS_INGEST_INTERVAL_SECONDS", 600, minimum=60, maximum=86400)


def scoring_interval_seconds() -> int:
    return _int("CRYPTO_NEWS_SCORING_INTERVAL_SECONDS", 900, minimum=60, maximum=86400)


def snapshot_interval_seconds() -> int:
    return _int("CRYPTO_NEWS_SNAPSHOT_INTERVAL_SECONDS", 1800, minimum=300, maximum=86400)


def health_interval_seconds() -> int:
    return _int("CRYPTO_NEWS_HEALTH_INTERVAL_SECONDS", 1800, minimum=300, maximum=86400)


def max_concurrent_fetches() -> int:
    return _int("CRYPTO_NEWS_MAX_CONCURRENT_FETCHES", 5, minimum=1, maximum=20)


def http_timeout_seconds() -> int:
    return _int("CRYPTO_NEWS_HTTP_TIMEOUT_SECONDS", 15, minimum=2, maximum=60)


def max_response_bytes() -> int:
    return _int("CRYPTO_NEWS_MAX_RESPONSE_BYTES", 2_000_000, minimum=10_000, maximum=10_000_000)


def max_retries() -> int:
    return _int("CRYPTO_NEWS_MAX_RETRIES", 3, minimum=1, maximum=6)


def min_trend_score() -> float:
    return _float("CRYPTO_NEWS_MIN_TREND_SCORE", 50.0, minimum=0.0, maximum=100.0)


def min_relevance_score() -> float:
    return _float("CRYPTO_NEWS_MIN_RELEVANCE_SCORE", 60.0, minimum=0.0, maximum=100.0)


def require_review() -> bool:
    return _flag("CRYPTO_NEWS_REQUIRE_REVIEW", True)


def ai_enrichment_enabled() -> bool:
    return _flag("CRYPTO_NEWS_AI_ENRICHMENT_ENABLED", False)


def autopilot_enabled() -> bool:
    return _flag("CRYPTO_NEWS_AUTOPILOT_ENABLED", False)


def autopilot_cooldown_hours() -> int:
    return _int("CRYPTO_NEWS_AUTOPILOT_COOLDOWN_HOURS", 24, minimum=1, maximum=720)


def autopilot_max_daily_share() -> float:
    return _float("CRYPTO_NEWS_AUTOPILOT_MAX_DAILY_SHARE", 0.5, minimum=0.0, maximum=1.0)


def duplicate_title_threshold() -> float:
    return _float("CRYPTO_NEWS_DUPLICATE_TITLE_THRESHOLD", 0.78, minimum=0.4, maximum=0.99)


def cluster_similarity_threshold() -> float:
    return _float("CRYPTO_NEWS_CLUSTER_SIMILARITY_THRESHOLD", 0.45, minimum=0.2, maximum=0.95)


def cluster_window_hours() -> int:
    return _int("CRYPTO_NEWS_CLUSTER_WINDOW_HOURS", 48, minimum=1, maximum=168)


def max_excerpt_chars() -> int:
    return _int("CRYPTO_NEWS_MAX_EXCERPT_CHARS", 600, minimum=100, maximum=1500)


def trend_weights() -> dict[str, float]:
    return {
        "recency": _float("CRYPTO_NEWS_W_TREND_RECENCY", 0.25, maximum=1.0),
        "velocity": _float("CRYPTO_NEWS_W_TREND_VELOCITY", 0.25, maximum=1.0),
        "sources": _float("CRYPTO_NEWS_W_TREND_SOURCES", 0.20, maximum=1.0),
        "importance": _float("CRYPTO_NEWS_W_TREND_IMPORTANCE", 0.15, maximum=1.0),
        "reliability": _float("CRYPTO_NEWS_W_TREND_RELIABILITY", 0.10, maximum=1.0),
        "engagement": _float("CRYPTO_NEWS_W_TREND_ENGAGEMENT", 0.05, maximum=1.0),
    }


def relevance_weights() -> dict[str, float]:
    return {
        "trading": _float("CRYPTO_NEWS_W_REL_TRADING", 0.25, maximum=1.0),
        "market_impact": _float("CRYPTO_NEWS_W_REL_MARKET", 0.20, maximum=1.0),
        "audience": _float("CRYPTO_NEWS_W_REL_AUDIENCE", 0.20, maximum=1.0),
        "product": _float("CRYPTO_NEWS_W_REL_PRODUCT", 0.15, maximum=1.0),
        "educational": _float("CRYPTO_NEWS_W_REL_EDUCATIONAL", 0.10, maximum=1.0),
        "importance": _float("CRYPTO_NEWS_W_REL_IMPORTANCE", 0.10, maximum=1.0),
    }


USER_AGENT = "VyomQuantGrowthOS-CryptoNews/1.0 (+https://vyomquant.in)"
