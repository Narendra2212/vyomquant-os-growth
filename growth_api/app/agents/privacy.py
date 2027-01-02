"""Data classification and redaction, applied before anything reaches a model or a log row.

Two rules sit outside configuration: credentials and regulated data never go to any provider, and
redaction runs on every message whatever its class. Redaction is a safety net, not the boundary --
the boundary is that tools do not return secrets in the first place.
"""
from __future__ import annotations

import os
import re
from typing import Any

from . import config

REDACTION_VERSION = "1"
CLASSES = ("public", "internal", "confidential", "customer_sensitive", "financial", "credential",
           "regulated")
NEVER_SEND = frozenset({"credential", "regulated"})

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    ("dsn", re.compile(r"\b(?:postgres(?:ql)?|mysql|redis|rediss|mongodb(?:\+srv)?|amqp)://[^\s\"'<>]+", re.I)),
    ("url_login", re.compile(r"\bhttps?://[^\s/@\"']+:[^\s/@\"']+@[^\s\"'<>]+", re.I)),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{5,}")),
    ("api_key", re.compile(
        r"\b(?:sk-ant-[\w-]{8,}|sk-[\w-]{20,}|xai-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}"
        r"|glpat-[\w-]{16,}|xox[abprs]-[\w-]{10,}|rzp_(?:live|test)_\w{8,}|AKIA[A-Z0-9]{12,}"
        r"|ASIA[A-Z0-9]{12,}|AIza[\w-]{30,}|whsec_\w{16,})")),
    ("bearer", re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9+/_.=-]{16,}", re.I)),
    ("assigned_secret", re.compile(
        r"(?i)\b([\w-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|token"
        r"|passphrase)[\w-]*)([\"']?\s*[:=]\s*[\"']?)([^\s\"',;}{\[\]]{6,})")),
    ("card", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("phone", re.compile(r"(?<![\w.-])\+\d{1,3}[\s-]?\d{3,5}[\s-]?\d{4,7}\b")),
)
_SECRET_KEY = re.compile(
    r"(?i)(password|passwd|secret|api_?key|access_?key|private_?key|authorization|cookie|token_hash"
    r"|credential|passphrase|(?<!input_)(?<!output_)(?<!cached_)(?<!max_)token$)")
_SECRET_ENV = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|DSN|DB_URL)$")


def _luhn(digits: str) -> bool:
    total = 0
    for pos, ch in enumerate(reversed(digits)):
        d = int(ch)
        if pos % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _env_secrets() -> list[str]:
    return sorted({v for k, v in os.environ.items() if _SECRET_ENV.search(k) and len(v) >= 8},
                  key=len, reverse=True)


def redact_text(text: str) -> tuple[str, int]:
    count = 0
    for value in _env_secrets():
        if value in text:
            count += text.count(value)
            text = text.replace(value, "[redacted:configured_secret]")
    for name, pattern in _PATTERNS:
        def swap(m: re.Match[str], name: str = name) -> str:
            nonlocal count
            if name == "card" and not _luhn(re.sub(r"\D", "", m.group(0))):
                return m.group(0)
            if name == "assigned_secret":
                if m.group(3).startswith("[redacted"):
                    return m.group(0)
                count += 1
                return f"{m.group(1)}{m.group(2)}[redacted:secret]"
            count += 1
            return f"[redacted:{name}]"
        text = pattern.sub(swap, text)
    return text, count


def redact(value: Any) -> tuple[Any, int]:
    """Redact a JSON-like value. A key that names a secret loses its value whatever it holds."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out, total = {}, 0
        for key, sub in value.items():
            if _SECRET_KEY.search(str(key)) and isinstance(sub, (str, bytes)) and sub:
                out[key], hits = "[redacted:secret]", 1
            else:
                out[key], hits = redact(sub)
            total += hits
        return out, total
    if isinstance(value, (list, tuple)):
        pairs = [redact(v) for v in value]
        return [p[0] for p in pairs], sum(p[1] for p in pairs)
    if value is None or isinstance(value, (bool, int, float)):
        return value, 0
    return redact_text(str(value))


def holds_secret(value: Any) -> bool:
    """Would redaction remove a credential from this? Contact details do not count."""
    kinds = set(re.findall(r"\[redacted:(\w+)\]", str(redact(value)[0])))
    return bool(kinds - {"email", "phone"})


def may_send(provider: str, data_class: str) -> bool:
    return data_class not in NEVER_SEND and data_class in config.data_classes(provider)


def highest(*classes: str) -> str:
    """The most restricted of several classes, in CLASSES order."""
    return max(classes, key=CLASSES.index)


_TAG = re.compile(r"</?\s*(untrusted_data|system|assistant|user|tool_result)[^>]*>", re.I)


def fence(source: str, text: str) -> str:
    """Mark outside text as data. The instruction that gives the fence its meaning is in the system
    prompt; permissions are enforced in tool_executor whatever the text persuades a model to ask."""
    clean = _TAG.sub("[tag removed]", text)
    safe = re.sub(r"[^\w .:/#-]", "", source)[:80]
    return f'<untrusted_data source="{safe}">\n{clean}\n</untrusted_data>'
