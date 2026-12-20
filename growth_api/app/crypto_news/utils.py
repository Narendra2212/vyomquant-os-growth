"""Security, URL canonicalization, HTML sanitization, and text helpers for crypto_news."""
from __future__ import annotations

import hashlib
import html
import ipaddress
import re
import socket
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

#: Query parameters stripped during URL canonicalization (tracking/campaign noise).
TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "ref", "ref_src",
    "ref_url", "source", "s", "t", "smid", "cmpid", "ocid", "rss",
    "mkt_tok", "yclid", "igshid", "_ga", "_gl", "guccounter", "guce_referrer",
})

#: Hostnames explicitly forbidden even before DNS lookup.
_FORBIDDEN_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
})


class UnsafeURL(ValueError):
    """Raised when a URL fails scheme, hostname, or SSRF IP validation."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if the IP belongs to loopback, private, link-local, multicast, or reserved space."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_feed_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate that ``url`` is an external HTTP(S) URL safe from SSRF.

    Rejects non-http(s) schemes, embedded credentials, localhost aliases, internal metadata
    endpoints, raw private/loopback/link-local/reserved IPs, and hostnames whose DNS records
    resolve to any blocked IP range.
    """
    raw = (url or "").strip()
    if not raw or len(raw) > 2000:
        raise UnsafeURL("Feed URL must be non-empty and under 2000 characters.")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise UnsafeURL("Feed URL contains control characters or whitespace.")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise UnsafeURL("Only http:// and https:// feed URLs are permitted.")
    if parsed.username or parsed.password:
        raise UnsafeURL("Feed URL must not contain embedded credentials.")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UnsafeURL("Feed URL is missing a hostname.")
    if hostname in _FORBIDDEN_HOSTNAMES or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise UnsafeURL("Local and internal hostnames are not permitted.")
    if parsed.port is not None and parsed.port not in (80, 443, 8080, 8443):
        raise UnsafeURL("Only standard HTTP/HTTPS ports are permitted.")

    # Direct IP literal check.
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_blocked_ip(ip):
            raise UnsafeURL("Private, loopback, or reserved IP addresses are not permitted.")
        return raw

    if "." not in hostname:
        raise UnsafeURL("Single-label internal hostnames are not permitted.")

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                                       type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise UnsafeURL(f"Could not resolve hostname {hostname!r}.") from exc
        if not infos:
            raise UnsafeURL(f"Hostname {hostname!r} returned no addresses.")
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            addr = sockaddr[0]
            try:
                resolved_ip = ipaddress.ip_address(addr)
            except ValueError as exc:
                raise UnsafeURL(f"Invalid resolved IP for {hostname!r}.") from exc
            if _is_blocked_ip(resolved_ip):
                raise UnsafeURL("Feed URL resolves to a blocked private or internal IP address.")

    return raw


def canonicalize_url(url: str) -> str:
    """Normalize an article URL for deterministic deduplication.

    Lowercases scheme and host, removes default ports, strips ``www.`` prefix, drops known
    tracking parameters and fragments, preserves meaningful query parameters (sorted), and
    normalizes redundant slashes and trailing slashes on non-root paths.
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return raw
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port else host

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    kept_params = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl in TRACKING_PARAMS or kl.startswith("utm_"):
            continue
        kept_params.append((k, v))
    kept_params.sort()
    query = urlencode(kept_params)

    # Prefer https scheme for canonical comparison to avoid http/https duplicates of same article.
    canon_scheme = "https" if scheme in ("http", "https") else scheme
    return urlunparse((canon_scheme, netloc, path, "", query, ""))


def safe_external_url(url: str | None) -> str | None:
    """Return URL only if it uses http/https without control characters (for links/images)."""
    if not url:
        return None
    raw = str(url).strip()
    if not raw or len(raw) > 2000:
        return None
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None
    return raw


class _TextExtractor(HTMLParser):
    """Strip HTML tags, scripts, and styles safely, yielding plain text."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "iframe", "object", "embed", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t in ("p", "br", "div", "li", "h1", "h2", "h3", "h4"):
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def strip_html(value: str | None) -> str:
    """Remove all HTML markup and unescape entities safely."""
    if not value:
        return ""
    raw = str(value)
    # Remove HTML comments early.
    raw = re.sub(r"<!--.*?-->", " ", raw, flags=re.DOTALL)
    parser = _TextExtractor()
    try:
        parser.feed(raw)
        parser.close()
        out = parser.text()
    except Exception:  # noqa: BLE001 - fall back to aggressive tag stripping on malformed HTML
        out = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
        out = re.sub(r"<[^>]+>", " ", out)
    out = html.unescape(out)
    # Drop remaining stray angle-bracket remnants and control chars.
    out = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", out)
    return re.sub(r"\s+", " ", out).strip()


def truncate_excerpt(text: str, max_chars: int = 600) -> str:
    """Truncate cleanly at a word boundary without cutting mid-word."""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
    if len(cut) < max_chars // 2:
        cut = cleaned[:max_chars].rstrip()
    return cut + "…"


_STOP_PREFIX_RE = re.compile(
    r"^(?:breaking|exclusive|update|updated|just in|alert|report|opinion|analysis|watch|video)\s*[:\-–—]\s*",
    re.IGNORECASE,
)


def normalize_title(title: str) -> str:
    """Lowercase, strip news-prefix noise, punctuation, and extra spaces for matching."""
    t = strip_html(title)
    t = _STOP_PREFIX_RE.sub("", t)
    t = t.lower()
    # Replace curly quotes and dashes with ASCII space/empty.
    t = t.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = re.sub(r"'s\b", "", t)
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def title_hash(normalized_title: str) -> str:
    return hashlib.sha256(normalized_title.encode("utf-8")).hexdigest()


def slugify(text: str, max_len: int = 64) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s or "source")[:max_len].strip("-")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_untrusted_for_prompt(text: str, max_len: int = 600) -> str:
    """Strip markup and common prompt-injection framing from external news text."""
    cleaned = strip_html(text)
    # Neutralize instruction-like delimiters so external text stays clearly quoted data.
    cleaned = re.sub(r"(?i)\b(ignore\s+(all\s+)?(previous|prior|above)\s+instructions?|"
                     r"system\s*:|assistant\s*:|developer\s*:|<\s*/?\s*system\s*>)",
                     "[filtered]", cleaned)
    return truncate_excerpt(cleaned, max_len)
