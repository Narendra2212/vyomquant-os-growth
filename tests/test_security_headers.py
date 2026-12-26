"""Hardening headers on every response (clickjacking, MIME sniffing, TLS stripping, leaks)."""
from __future__ import annotations

import os

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password-123")
os.environ.setdefault("ADMIN_USER", "owner@vyomquant.in")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import main  # noqa: E402


def test_every_page_carries_the_hardening_headers():
    r = TestClient(main.app).get("/login")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "object-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "camera=()" in r.headers["permissions-policy"]
    # Plain http (local, tests): no HSTS, which would pin a developer's localhost to https.
    assert "strict-transport-security" not in r.headers


def test_https_responses_pin_tls_for_a_year():
    r = TestClient(main.app).get("/login", headers={"x-forwarded-proto": "https"})
    assert r.headers["strict-transport-security"].startswith("max-age=31536000")


def test_a_route_that_sets_its_own_header_keeps_it():
    from fastapi.responses import PlainTextResponse

    @main.app.get("/__test_own_header")
    def own():
        return PlainTextResponse("x", headers={"X-Frame-Options": "SAMEORIGIN"})

    try:
        r = TestClient(main.app).get("/__test_own_header")
        assert r.headers["x-frame-options"] == "SAMEORIGIN"
    finally:
        main.app.router.routes = [rt for rt in main.app.router.routes
                                  if getattr(rt, "path", "") != "/__test_own_header"]
