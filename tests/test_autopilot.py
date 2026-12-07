"""Content autopilot: scheduled generation files reviewable items and respects every gate.

The LLM is faked. What is pinned: nothing publishes without approval, the single auto-approve
route is owner-only and still goes through the gate, a claim cannot fire a slot twice, and a
failure leaves a trail instead of silence.
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from datetime import datetime, timezone  # noqa: E402

from growth_api.app import autopilot, jobs, llm, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

from tests.test_social_meta import (clean, make_destination, migrated, user)  # noqa: E402,F401

SAFE = ("Backtests lie when fees and slippage are ignored. Model both before trusting a curve.")


@pytest.fixture(autouse=True)
def on(monkeypatch):
    q("TRUNCATE autopilot_runs, autopilot_plans RESTART IDENTITY CASCADE")
    monkeypatch.setenv("AUTOPILOT_ENABLED", "true")
    for name in ("BLUESKY_ENABLED", "MASTODON_ENABLED"):
        monkeypatch.setenv(name, "true")
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, channel, angle=None, instruction=None:
                        {"title": f"{channel}: {topic}", "body": SAFE})


@pytest.fixture
def owner():
    return user("owner@vyomquant.in", "owner")


def plan(owner, dests, **kw):
    row = one("""INSERT INTO autopilot_plans (org_id, name, enabled, destination_ids, topics,
                                             angles, posts_per_week, auto_approve, created_by)
                 VALUES (1,'p',true,%s,%s,%s,%s,%s,%s) RETURNING *""",
              ([d["id"] for d in dests], kw.get("topics", ["Fees and slippage"]),
               ["educational", "myth"], 3, kw.get("auto_approve", False), owner["id"]))
    return row


def test_a_firing_files_an_item_for_review_and_publishes_nothing(owner):
    d1 = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    d2 = make_destination(owner, platform="mastodon", external="m.example", name="m")
    p = plan(owner, [d1, d2])
    out = autopilot.run_plan(p["id"])
    assert out["destinations"] == 2 and out["status"] == "drafted"
    targets = publishing.targets_of(out["item_id"])
    assert {t["platform"] for t in targets} == {"bluesky", "mastodon"}
    assert all(t["status"] not in ("approved", "scheduled", "published") for t in targets)
    assert one("SELECT count(*) AS n FROM jobs WHERE kind = 'publish_target'")["n"] == 0
    run = one("SELECT * FROM autopilot_runs")
    assert run["status"] == "drafted" and run["topic"] == "Fees and slippage"
    assert "AI-generated" in one("SELECT note FROM social_approvals ORDER BY id LIMIT 1")["note"]


def test_the_slot_cannot_fire_twice(owner):
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(owner, [d])
    assert "item_id" in autopilot.run_plan(p["id"])
    again = autopilot.run_plan(p["id"])
    assert "skipped" in again
    assert one("SELECT count(*) AS n FROM social_content_items")["n"] == 1


def test_topics_and_angles_rotate(owner):
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(owner, [d], topics=["one", "two"])
    for _ in range(3):
        q("UPDATE autopilot_plans SET next_due_at = now() WHERE id = %s", (p["id"],))
        autopilot.run_plan(p["id"])
    topics = [r["topic"] for r in q("SELECT topic FROM autopilot_runs ORDER BY id")]
    angles = [r["angle"] for r in q("SELECT angle FROM autopilot_runs ORDER BY id")]
    assert topics == ["one", "two", "one"] and angles == ["educational", "myth", "educational"]


def test_disabled_autopilot_does_nothing(owner, monkeypatch):
    monkeypatch.setenv("AUTOPILOT_ENABLED", "false")
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(owner, [d])
    assert autopilot.sweep() == 0 and "skipped" in autopilot.run_plan(p["id"])


def test_unverified_and_media_only_destinations_are_skipped_with_reasons(owner):
    ok = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    bad = make_destination(owner, platform="mastodon", external="m.example", name="m")
    ig = make_destination(owner, platform="instagram", external="123", name="ig")
    q("UPDATE social_destinations SET status = 'needs_permission' WHERE id = %s", (bad["id"],))
    p = plan(owner, [ok, bad, ig])
    out = autopilot.run_plan(p["id"])
    assert out["destinations"] == 1
    assert any("needs_permission" in r for r in out["not_drafted"])
    assert any("text-only" in r for r in out["not_drafted"])


def test_all_drafts_failing_records_a_failure_and_retries_soon(owner, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(llm, "draft_content", boom)
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(owner, [d])
    out = autopilot.run_plan(p["id"])
    assert out["failed"] == "no drafts"
    run = one("SELECT * FROM autopilot_runs")
    assert run["status"] == "failed" and "model down" in run["detail"]
    after = one("SELECT next_due_at, run_count FROM autopilot_plans WHERE id = %s", (p["id"],))
    assert after["run_count"] == 0
    assert (after["next_due_at"] - datetime.now(timezone.utc)).total_seconds() < 3700


def test_sweep_enqueues_once_per_slot(owner):
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    plan(owner, [d])
    autopilot.sweep()
    autopilot.sweep()
    assert one("SELECT count(*) AS n FROM jobs WHERE kind = 'autopilot_generate'")["n"] == 1
    jobs.register_handlers()
    assert "autopilot_generate" in jobs.HANDLERS


def test_auto_approve_schedules_through_the_gate_for_an_owner(owner):
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(owner, [d], auto_approve=True)
    out = autopilot.run_plan(p["id"])
    assert out["status"] == "scheduled"
    target = publishing.targets_of(out["item_id"])[0]
    assert target["status"] == "scheduled" and target["scheduled_at"] > datetime.now(timezone.utc)
    note = one("""SELECT note FROM social_approvals WHERE decision = 'approved'
                   ORDER BY id DESC LIMIT 1""")["note"]
    assert "autopilot plan" in note


def test_auto_approve_is_ignored_when_the_creator_is_not_an_owner(owner):
    admin = user("adm@vyomquant.in", "admin")
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(admin, [d], auto_approve=True)
    out = autopilot.run_plan(p["id"])
    assert out["status"] == "drafted"
    assert publishing.targets_of(out["item_id"])[0]["status"] not in ("approved", "scheduled")


def test_auto_approve_cannot_get_past_the_compliance_gate(owner, monkeypatch):
    monkeypatch.setattr(llm, "draft_content",
                        lambda *a, **k: {"title": "t", "body": "Guaranteed 100% profit, risk-free!"})
    d = make_destination(owner, platform="bluesky", external="a.bsky.social", name="a")
    p = plan(owner, [d], auto_approve=True)
    out = autopilot.run_plan(p["id"])
    assert out["status"] == "drafted"
    assert publishing.targets_of(out["item_id"])[0]["status"] not in ("approved", "scheduled")


def test_next_slot_is_in_the_future_and_on_the_hour():
    now = datetime(2026, 1, 1, 5, 0, tzinfo=timezone.utc)
    slot = autopilot.next_slot(4, now)
    assert slot.hour == 4 and slot.day == 2 and slot > now
    assert autopilot.next_slot(6, now).day == 1
