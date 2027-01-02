"""Signed, read-only calls to the SaaS's `/api/internal/growth/v1` contract.

Each request signs the method, path with query, time, nonce and body hash. The secret is scoped:
SAAS_API_READ_SECRET can only read, and the SaaS exposes no write in version 1. Contract:
docs/ai-company-os/SAAS_INTEGRATION.md.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
from typing import Any

from ..tool_registry import ToolFailure
from . import http

PREFIX = "/api/internal/growth/v1"
CONTRACT = "1"
REQUIRES = ("SAAS_API_BASE_URL", "SAAS_API_READ_SECRET")


def configured() -> bool:
    return all(os.getenv(name, "").strip() for name in REQUIRES)


def sign(secret: str, method: str, target: str, timestamp: str, nonce: str, body: bytes) -> str:
    text = "\n".join(("v1", method, target, timestamp, nonce, hashlib.sha256(body).hexdigest()))
    return hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()


def request(path: str, params: dict[str, Any] | None = None, *, payload: dict | None = None,
            timeout: float = 15) -> dict[str, Any]:
    if not configured():
        raise ToolFailure("not_configured", "The SaaS API is not connected.")
    base = os.environ["SAAS_API_BASE_URL"].strip().rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1"):
        raise ToolFailure("not_configured", "SAAS_API_BASE_URL must use https.")
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
    target = f"{parts.path.rstrip('/')}{PREFIX}{path}" + (f"?{query}" if query else "")
    method = "POST" if payload is not None else "GET"
    body = json.dumps(payload).encode() if payload is not None else b""
    stamp, nonce = str(int(time.time())), secrets.token_hex(16)
    headers = {"X-Growth-Contract": CONTRACT, "X-Growth-Scope": "read", "X-Growth-Timestamp": stamp,
               "X-Growth-Nonce": nonce, "Accept": "application/json",
               "X-Growth-Signature": sign(os.environ["SAAS_API_READ_SECRET"].strip(), method, target,
                                          stamp, nonce, body)}
    if body:
        headers["Content-Type"] = "application/json"
    _, _, data = http.call(f"{parts.scheme}://{parts.netloc}{target}", service="The SaaS",
                           method=method, headers=headers, body=body or None, timeout=timeout)
    try:
        reply = json.loads(data)
    except ValueError:
        raise ToolFailure("bad_response", "The SaaS did not return JSON.") from None
    if not isinstance(reply, dict) or str(reply.get("contract")) != CONTRACT:
        raise ToolFailure("contract_mismatch", "The SaaS answered with another contract version.")
    return reply
