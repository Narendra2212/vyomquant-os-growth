"""Integration tests for Crypto News Intelligence Engine (PostgreSQL + FastAPI TestClient)."""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("GROWTH_API_KEY", "test-api-key")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password-123")
os.environ.setdefault("ADMIN_USER", "owner@vyomquant.in")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("SMTP_FROM", "noreply@vyomquant.in")

from growth_api.app import auth, autopilot, jobs, main, migrate  # noqa: E402
from growth_api.app.crypto_news import (  # noqa: E402
    categorization,
    clustering,
    content_bridge,
    ingestion,
    sources,
    trend_scoring,
    verification,
)
from growth_api.app.db import one, q  # noqa: E402

_TAG = secrets.token_hex(4)


def _make_rss(items: list[tuple[str, str, str, str, str]]) -> bytes:
    """Build RSS XML bytes from (guid, title, link, desc, pubdate_rfc822) tuples."""
    blocks = []
    for guid, title, link, desc, pub in items:
        blocks.append(f"""<item>
          <guid>{guid}</guid>
          <title><![CDATA[{title}]]></title>
          <link>{link}</link>
          <description><![CDATA[{desc}]]></description>
          <pubDate>{pub}</pubDate>
        </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Feed</title>{''.join(blocks)}</channel></rss>""".encode("utf-8")


@pytest.fixture(scope="module")
def world():
    migrate.run()
    # Two isolated test organisations to verify tenant isolation.
    org_a = one(
        "INSERT INTO organisations (name, slug) VALUES (%s, %s) RETURNING id",
        (f"News Org A {_TAG}", f"news-a-{_TAG}"),
    )["id"]
    org_b = one(
        "INSERT INTO organisations (name, slug) VALUES (%s, %s) RETURNING id",
        (f"News Org B {_TAG}", f"news-b-{_TAG}"),
    )["id"]

    def make_user(org_id: int, role: str) -> tuple[dict, TestClient]:
        u = one(
            """INSERT INTO users (email, name, role, active, org_id)
               VALUES (%s, %s, %s, true, %s) RETURNING id, email, name, role, org_id""",
            (f"{role}-{org_id}-{_TAG}@x.test", f"{role.title()} {org_id}", role, org_id),
        )
        token = secrets.token_urlsafe(32)
        q(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + interval '1 day')",
            (auth._h(token), u["id"]),
        )
        client = TestClient(main.app)
        client.cookies.set(auth.SESSION_COOKIE, token)
        return u, client

    admin_a, client_admin_a = make_user(org_a, "admin")
    editor_a, client_editor_a = make_user(org_a, "editor")
    viewer_a, client_viewer_a = make_user(org_a, "viewer")
    admin_b, client_admin_b = make_user(org_b, "admin")

    yield {
        "org_a": org_a,
        "org_b": org_b,
        "admin_a": admin_a,
        "editor_a": editor_a,
        "viewer_a": viewer_a,
        "admin_b": admin_b,
        "client_admin_a": client_admin_a,
        "client_editor_a": client_editor_a,
        "client_viewer_a": client_viewer_a,
        "client_admin_b": client_admin_b,
    }
    from tests._news_cleanup import purge
    purge([org_a, org_b])


def _now_rfc() -> str:
    return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


class TestIngestionClusteringAndScoring:
    def test_idempotent_ingest_clustering_syndication_and_failures(self, world):
        org_a = world["org_a"]
        pub = _now_rfc()

        s1 = sources.create_source(
            org_a, name="CoinDesk Test", feed_url="https://coindesk.test/rss",
            publisher="CoinDeskTest", tier=1, reliability_weight=0.95, resolve_dns=False,
        )
        s2 = sources.create_source(
            org_a, name="TheBlock Test", feed_url="https://theblock.test/rss",
            publisher="TheBlockTest", tier=1, reliability_weight=0.94, resolve_dns=False,
        )
        s3 = sources.create_source(
            org_a, name="CopyBlog Test", feed_url="https://copyblog.test/rss",
            publisher="CopyBlogTest", tier=2, reliability_weight=0.65, resolve_dns=False,
        )
        s_bad = sources.create_source(
            org_a, name="Broken XML", feed_url="https://broken.test/rss",
            publisher="BrokenXML", tier=2, reliability_weight=0.50, resolve_dns=False,
        )
        s_429 = sources.create_source(
            org_a, name="RateLimited", feed_url="https://ratelim.test/rss",
            publisher="RateLimited", tier=2, reliability_weight=0.50, resolve_dns=False,
        )
        s_down = sources.create_source(
            org_a, name="Unavailable", feed_url="https://down.test/rss",
            publisher="Unavailable", tier=2, reliability_weight=0.50, resolve_dns=False,
        )

        feeds = {
            s1["feed_url"]: ingestion.FetchResult(
                status=200,
                etag='"v1"',
                body=_make_rss([
                    (
                        "cd-1",
                        "BlackRock Spot Bitcoin ETF sees record institutional inflows today",
                        "https://coindesk.test/btc-etf?utm_source=rss",
                        "Institutional investors added significant volume to spot Bitcoin ETFs. <script>alert(1)</script>",
                        pub,
                    ),
                ]),
            ),
            s2["feed_url"]: ingestion.FetchResult(
                status=200,
                body=_make_rss([
                    (
                        "tb-1",
                        "BlackRock Spot Bitcoin ETF records major institutional inflows",
                        "https://theblock.test/btc-etf-record",
                        "Market structure analysts report rising inflows into spot BTC ETF products.",
                        pub,
                    ),
                    (
                        "tb-2",
                        "Binance announces temporary futures API upgrade for perpetuals",
                        "https://theblock.test/binance-api-upgrade",
                        "Traders face short maintenance window affecting order book execution.",
                        pub,
                    ),
                ]),
            ),
            s3["feed_url"]: ingestion.FetchResult(
                status=200,
                body=_make_rss([
                    (
                        "cb-1",
                        "BlackRock Spot Bitcoin ETF sees record institutional inflows today",
                        "https://copyblog.test/repost-btc-etf",
                        "Originally published on CoinDeskTest. Institutional investors added significant volume.",
                        pub,
                    ),
                ]),
            ),
            s_bad["feed_url"]: ingestion.FetchResult(status=200, body=b"<rss><broken"),
        }

        def fake_fetch(url, etag=None, last_modified=None, resolve_dns=True, **kwargs):
            if url == s_429["feed_url"]:
                raise ingestion.FetchError("Rate limited (HTTP 429)", status=429, retry_after_s=300)
            if url == s_down["feed_url"]:
                raise ingestion.FetchError("Network error: URLError")
            return feeds[url]

        # Run 1: ingest all sources (failures isolated).
        r1 = ingestion.ingest_org(org_a, force=True, fetch_fn=fake_fetch, resolve_dns=False)
        assert r1["added"] == 4
        assert r1["failed"] == 3  # broken XML, 429, unavailable

        # Verify Retry-After recorded on 429 source.
        row_429 = sources.get_source(s_429["id"], org_a)
        assert row_429["last_http_status"] == 429
        assert row_429["retry_after_until"] is not None

        # Verify malformed XML error recorded cleanly.
        row_bad = sources.get_source(s_bad["id"], org_a)
        assert "Malformed XML" in (row_bad["last_error"] or "")

        # Run 2: same article fetched twice -> idempotent, zero new rows.
        r2 = ingestion.ingest_org(org_a, force=True, fetch_fn=fake_fetch, resolve_dns=False)
        assert r2["added"] == 0

        # Cluster -> 2 stories (ETF inflows grouped across CoinDesk+TheBlock+CopyBlog; Binance API separate).
        clu = clustering.cluster_unassigned(org_a)
        assert clu["processed"] == 4
        assert clu["new_stories"] == 2
        assert clu["merged"] == 2
        assert clu["syndicated"] >= 1

        # Verify syndicated copy did NOT inflate independent_source_count beyond 2!
        etf_story = one(
            """SELECT * FROM crypto_news_stories
                WHERE org_id = %s AND primary_title ILIKE '%%BlackRock%%'""",
            (org_a,),
        )
        assert etf_story is not None
        assert etf_story["article_count"] == 3
        assert etf_story["independent_source_count"] == 2

        # Categorize, score, snapshot, verify.
        cat = categorization.categorize_stories(org_a)
        assert cat["categorized"] == 2

        sco = trend_scoring.score_stories(org_a)
        assert sco["scored"] == 2

        snap = trend_scoring.capture_snapshots(org_a)
        assert snap["snapshots"] == 2

        ver = verification.verify_stories_batch(org_a)
        assert ver["checked"] == 2

        # Confirm corroborated (2 distinct reliable independent publishers), NOT auto-verified!
        etf_after = clustering.get_story_basic(etf_story["id"], org_a)
        assert etf_after["verification_status"] == "corroborated"
        assert etf_after["verified"] is False
        assert float(etf_after["trend_score"]) > 0
        assert float(etf_after["relevance_score"]) > 0

        # Story update from same publisher (Binance API follow-up) links as 'update' not 'independent'.
        update_feed = ingestion.FetchResult(
            status=200,
            body=_make_rss([
                (
                    "tb-3",
                    "Binance completes futures API upgrade for perpetuals ahead of schedule",
                    "https://theblock.test/binance-api-upgrade-done",
                    "Traders can resume normal order book execution across perpetual futures.",
                    _now_rfc(),
                ),
            ]),
        )
        ingestion.ingest_source(s2, fetch_fn=lambda *a, **k: update_feed, resolve_dns=False)
        clu2 = clustering.cluster_unassigned(org_a)
        assert clu2["processed"] == 1
        assert clu2["merged"] == 1
        binance_story = one(
            "SELECT * FROM crypto_news_stories WHERE org_id = %s AND primary_title ILIKE '%%Binance%%'",
            (org_a,),
        )
        assert binance_story["article_count"] == 2
        assert binance_story["independent_source_count"] == 1

        # Store IDs for downstream tests.
        world["etf_story_id"] = etf_story["id"]
        world["binance_story_id"] = binance_story["id"]
        world["source_a_id"] = s1["id"]

    def test_job_handlers_registered(self):
        jobs.register_handlers()
        for kind in (
            "crypto_news_ingest",
            "crypto_news_cluster",
            "crypto_news_categorize",
            "crypto_news_score",
            "crypto_news_snapshot",
            "crypto_news_verify",
            "crypto_news_create_content",
            "crypto_news_create_video",
        ):
            assert kind in jobs.HANDLERS, kind
        assert ("crypto_news.jobs", "sweep") in jobs._SWEEPS


class TestAPIAuthIsolationAndPipelines:
    def test_tenant_isolation(self, world):
        story_id = world["etf_story_id"]
        src_id = world["source_a_id"]

        # Org A viewer sees Org A story; Org B admin gets 404.
        assert world["client_viewer_a"].get(f"/crypto-news/stories/{story_id}").status_code == 200
        assert world["client_admin_b"].get(f"/crypto-news/stories/{story_id}").status_code == 404
        assert world["client_admin_b"].get(f"/crypto-news/stories/{story_id}/history").status_code == 404
        assert world["client_admin_b"].post(
            f"/crypto-news/stories/{story_id}/verify", json={"status": "verified"}
        ).status_code == 404
        assert world["client_admin_b"].patch(
            f"/crypto-news/sources/{src_id}", json={"enabled": False}
        ).status_code == 404

        # Org B list endpoint does not leak Org A stories or sources.
        b_stories = world["client_admin_b"].get("/crypto-news/stories").json()["stories"]
        assert all(s["id"] != story_id for s in b_stories)

    def test_disputed_story_cannot_bypass_review(self, world):
        story_id = world["binance_story_id"]
        resp = world["client_editor_a"].post(
            f"/crypto-news/stories/{story_id}/verify",
            json={"status": "disputed", "notes": "Conflicting status reports."},
        )
        assert resp.status_code == 200
        assert resp.json()["verification_status"] == "disputed"

        # Content & video generation MUST be blocked for disputed stories.
        r_content = world["client_editor_a"].post(
            f"/crypto-news/stories/{story_id}/create-content",
            json={"format": "text", "channels": ["x"]},
        )
        assert r_content.status_code == 400
        r_video = world["client_editor_a"].post(
            f"/crypto-news/stories/{story_id}/create-video",
            json={"pillar": "educational", "length": "short"},
        )
        assert r_video.status_code == 400

    def test_create_content_and_video_reuse_existing_pipelines(self, world):
        story_id = world["etf_story_id"]
        # Create reviewable content drafts (reuses common.save_draft + compliance.check).
        rc = world["client_editor_a"].post(
            f"/crypto-news/stories/{story_id}/create-content",
            json={"format": "text", "channels": ["x", "linkedin"]},
        )
        assert rc.status_code == 200
        data = rc.json()
        assert data["ok"] is True
        assert data["mode"] == "drafts"
        assert len(data["drafts"]) == 2
        for d in data["drafts"]:
            row = one("SELECT status, body FROM drafts WHERE id = %s", (d["id"],))
            assert row["status"] == "pending"  # Human review gate preserved!
            assert "unregulated" in row["body"].lower()  # ASCI compliance disclaimer auto-added!

        # Create video using EXISTING video.create_project pipeline.
        rv = world["client_editor_a"].post(
            f"/crypto-news/stories/{story_id}/create-video",
            json={"pillar": "educational", "length": "short", "approve_script": True},
        )
        assert rv.status_code == 200
        vdata = rv.json()
        assert vdata["ok"] is True
        vid = vdata["video_project_id"]
        proj = one("SELECT org_id, stage, status, artefacts FROM video_projects WHERE id = %s", (vid,))
        assert proj is not None
        assert proj["org_id"] == world["org_a"]
        assert proj["stage"] == "research"
        assert proj["artefacts"]["crypto_news"]["story_id"] == str(story_id)
        assert "EVIDENCE PACKAGE" in proj["artefacts"]["direction"]

        # Confirm story links back to video_project_id.
        st = clustering.get_story_basic(story_id, world["org_a"])
        assert vid in (st["video_project_ids"] or [])

    def test_admin_ui_renders_and_escapes_malicious_html(self, world):
        r_dash = world["client_viewer_a"].get("/admin/crypto-news")
        assert r_dash.status_code == 200
        assert "Crypto News Intelligence" in r_dash.text
        assert "<script>alert(1)</script>" not in r_dash.text

        r_story = world["client_viewer_a"].get(f"/admin/crypto-news/stories/{world['etf_story_id']}")
        assert r_story.status_code == 200
        assert "Trend Score:" in r_story.text
        assert "VyomQuant Relevance:" in r_story.text
        assert "Source Provenance" in r_story.text

        r_sources = world["client_admin_a"].get("/admin/crypto-news/sources")
        assert r_sources.status_code == 200
        assert "CoinDesk Test" in r_sources.text

    def test_api_blocks_private_source_url(self, world):
        r = world["client_admin_a"].post(
            "/crypto-news/sources",
            json={"name": "Bad Local", "feed_url": "http://127.0.0.1:8080/internal.xml"},
        )
        assert r.status_code == 400

    def test_autopilot_falls_back_when_crypto_news_fails(self, world, monkeypatch):
        def boom(plan):
            raise RuntimeError("news database unreachable")

        monkeypatch.setattr(content_bridge, "select_autopilot_topic", boom)
        plan = {
            "id": 999999,
            "org_id": world["org_a"],
            "use_crypto_news": True,
            "topics": ["Evergreen backtesting topic"],
        }
        topic, story_id = autopilot._pick_topic_with_source(plan, 0)
        assert topic == "Evergreen backtesting topic"
        assert story_id is None
