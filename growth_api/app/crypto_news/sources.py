"""Configurable crypto news source registry (Tier 1, Tier 2, topic-specific feeds)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..db import one, q
from .utils import slugify, validate_feed_url


@dataclass(frozen=True, slots=True)
class SourceSeed:
    name: str
    slug: str
    feed_url: str
    publisher: str
    category: str
    tier: int
    reliability_weight: float
    feed_type: str = "rss"
    is_primary_source: bool = False
    fetch_interval_seconds: int = 600


#: Default configurable catalog seeded into `crypto_news_sources`.
DEFAULT_SOURCES: tuple[SourceSeed, ...] = (
    # Tier 1 — Primary crypto news sources
    SourceSeed("CoinDesk", "coindesk", "https://www.coindesk.com/arc/outboundfeeds/rss/",
               "CoinDesk", "general", 1, 0.95),
    SourceSeed("Cointelegraph", "cointelegraph", "https://cointelegraph.com/rss",
               "Cointelegraph", "general", 1, 0.90),
    SourceSeed("The Block", "the-block", "https://www.theblock.co/rss.xml",
               "The Block", "general", 1, 0.95),
    SourceSeed("Decrypt", "decrypt", "https://decrypt.co/feed",
               "Decrypt", "general", 1, 0.90),
    SourceSeed("Bitcoin Magazine", "bitcoin-magazine", "https://bitcoinmagazine.com/.rss/full/",
               "Bitcoin Magazine", "bitcoin", 1, 0.88),
    SourceSeed("CryptoSlate", "cryptoslate", "https://cryptoslate.com/feed/",
               "CryptoSlate", "general", 1, 0.86),
    SourceSeed("Blockworks", "blockworks", "https://blockworks.co/feed",
               "Blockworks", "institutional", 1, 0.93),
    SourceSeed("The Defiant", "the-defiant", "https://thedefiant.io/feed",
               "The Defiant", "defi", 1, 0.90),
    SourceSeed("DL News", "dl-news", "https://www.dlnews.com/arc/outboundfeeds/rss/",
               "DL News", "general", 1, 0.92),
    SourceSeed("Bitcoin.com News", "bitcoin-com-news", "https://news.bitcoin.com/feed/",
               "Bitcoin.com", "general", 1, 0.82),
    # Tier 2 — Additional sources
    SourceSeed("BeInCrypto", "beincrypto", "https://beincrypto.com/feed/",
               "BeInCrypto", "general", 2, 0.78, fetch_interval_seconds=900),
    SourceSeed("U.Today", "u-today", "https://u.today/rss",
               "U.Today", "general", 2, 0.72, fetch_interval_seconds=900),
    SourceSeed("Crypto.news", "crypto-news", "https://crypto.news/feed/",
               "Crypto.news", "general", 2, 0.76, fetch_interval_seconds=900),
    SourceSeed("Cryptopolitan", "cryptopolitan", "https://www.cryptopolitan.com/feed/",
               "Cryptopolitan", "general", 2, 0.72, fetch_interval_seconds=900),
    SourceSeed("Watcher Guru", "watcher-guru", "https://watcher.guru/news/feed",
               "Watcher Guru", "breaking", 2, 0.68, fetch_interval_seconds=600),
    SourceSeed("Bitcoinist", "bitcoinist", "https://bitcoinist.com/feed/",
               "Bitcoinist", "bitcoin", 2, 0.73, fetch_interval_seconds=900),
    SourceSeed("Messari", "messari", "https://messari.io/rss",
               "Messari", "research", 2, 0.94, is_primary_source=True, fetch_interval_seconds=1800),
    SourceSeed("Glassnode Insights", "glassnode-insights", "https://insights.glassnode.com/rss/",
               "Glassnode", "research", 2, 0.95, is_primary_source=True, fetch_interval_seconds=1800),
    SourceSeed("Coin Center", "coin-center", "https://www.coincenter.org/feed/",
               "Coin Center", "regulation", 2, 0.96, is_primary_source=True, fetch_interval_seconds=1800),
    # Topic-specific feeds
    SourceSeed("Cointelegraph Bitcoin", "cointelegraph-bitcoin",
               "https://cointelegraph.com/rss/tag/bitcoin",
               "Cointelegraph", "bitcoin", 2, 0.88, fetch_interval_seconds=900),
    SourceSeed("Cointelegraph Ethereum", "cointelegraph-ethereum",
               "https://cointelegraph.com/rss/tag/ethereum",
               "Cointelegraph", "ethereum", 2, 0.88, fetch_interval_seconds=900),
    SourceSeed("Cointelegraph Altcoins", "cointelegraph-altcoins",
               "https://cointelegraph.com/rss/tag/altcoins",
               "Cointelegraph", "altcoins", 2, 0.85, fetch_interval_seconds=900),
    SourceSeed("Cointelegraph Stablecoins", "cointelegraph-stablecoins",
               "https://cointelegraph.com/rss/tag/stablecoin",
               "Cointelegraph", "stablecoins", 2, 0.86, fetch_interval_seconds=900),
    SourceSeed("Cointelegraph Editors' Picks", "cointelegraph-editors-pick",
               "https://cointelegraph.com/editors_pick_rss",
               "Cointelegraph", "editorial", 2, 0.90, fetch_interval_seconds=900),
)


def seed_defaults(org_id: int) -> int:
    """Idempotently seed default sources for ``org_id``. Returns count newly inserted."""
    inserted = 0
    for s in DEFAULT_SOURCES:
        row = one(
            """INSERT INTO crypto_news_sources
                 (org_id, name, slug, feed_url, feed_type, publisher, category, tier,
                  reliability_weight, enabled, is_primary_source, fetch_interval_seconds)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,true,%s,%s)
               ON CONFLICT (org_id, slug) DO NOTHING
               RETURNING id""",
            (org_id, s.name, s.slug, s.feed_url, s.feed_type, s.publisher, s.category,
             s.tier, s.reliability_weight, s.is_primary_source, s.fetch_interval_seconds),
        )
        if row is not None:
            inserted += 1
    return inserted


def list_sources(org_id: int, *, enabled_only: bool = False) -> list[dict[str, Any]]:
    where = "WHERE org_id = %s"
    params: list[Any] = [org_id]
    if enabled_only:
        where += " AND enabled = true"
    return q(f"""SELECT * FROM crypto_news_sources {where}
                 ORDER BY tier ASC, reliability_weight DESC, name ASC""", tuple(params))


def due_sources(org_id: int, *, force: bool = False) -> list[dict[str, Any]]:
    """Enabled sources whose fetch interval has elapsed and Retry-After has passed."""
    if force:
        return list_sources(org_id, enabled_only=True)
    return q(
        """SELECT * FROM crypto_news_sources
            WHERE org_id = %s AND enabled = true
              AND (retry_after_until IS NULL OR retry_after_until <= now())
              AND (last_fetched_at IS NULL
                   OR last_fetched_at <= now() - make_interval(secs => fetch_interval_seconds))
            ORDER BY last_fetched_at ASC NULLS FIRST, tier ASC, id ASC""",
        (org_id,),
    )


def get_source(source_id: int, org_id: int) -> dict[str, Any] | None:
    return one("SELECT * FROM crypto_news_sources WHERE id = %s AND org_id = %s",
               (source_id, org_id))


def create_source(
    org_id: int,
    *,
    name: str,
    feed_url: str,
    publisher: str = "",
    category: str = "general",
    feed_type: str = "rss",
    tier: int = 2,
    reliability_weight: float = 0.70,
    enabled: bool = True,
    is_primary_source: bool = False,
    fetch_interval_seconds: int = 600,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    clean_url = validate_feed_url(feed_url, resolve_dns=resolve_dns)
    clean_name = name.strip()
    pub = (publisher or clean_name).strip()
    base_slug = slugify(clean_name)
    slug = base_slug
    idx = 2
    while one("SELECT 1 FROM crypto_news_sources WHERE org_id = %s AND slug = %s", (org_id, slug)):
        slug = f"{base_slug}-{idx}"
        idx += 1
    row = one(
        """INSERT INTO crypto_news_sources
             (org_id, name, slug, feed_url, feed_type, publisher, category, tier,
              reliability_weight, enabled, is_primary_source, fetch_interval_seconds)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (org_id, clean_name, slug, clean_url, feed_type, pub, category.strip() or "general",
         tier, reliability_weight, bool(enabled), bool(is_primary_source),
         int(fetch_interval_seconds)),
    )
    if row is None:  # pragma: no cover
        raise RuntimeError("Failed to create crypto news source.")
    return row


def update_source(
    source_id: int,
    org_id: int,
    fields: dict[str, Any],
    *,
    resolve_dns: bool = True,
) -> dict[str, Any] | None:
    allowed = {
        "name", "feed_url", "publisher", "category", "feed_type", "tier",
        "reliability_weight", "enabled", "is_primary_source", "fetch_interval_seconds",
    }
    updates: list[str] = []
    params: list[Any] = []
    for key, val in fields.items():
        if key not in allowed or val is None:
            continue
        if key == "feed_url":
            val = validate_feed_url(str(val), resolve_dns=resolve_dns)
        elif key in ("name", "publisher", "category"):
            val = str(val).strip()
        updates.append(f"{key} = %s")
        params.append(val)
    if not updates:
        return get_source(source_id, org_id)
    updates.append("updated_at = now()")
    params.extend([source_id, org_id])
    return one(
        f"""UPDATE crypto_news_sources
               SET {', '.join(updates)}
             WHERE id = %s AND org_id = %s
         RETURNING *""",
        tuple(params),
    )


def source_health_status(source: dict[str, Any]) -> str:
    """Human-readable health state: healthy | degraded | error | disabled | pending."""
    if not source.get("enabled"):
        return "disabled"
    if not source.get("last_fetched_at"):
        return "pending"
    if source.get("last_error"):
        if source.get("last_success_at"):
            return "degraded"
        return "error"
    return "healthy"
