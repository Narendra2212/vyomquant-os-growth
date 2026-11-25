"""Event_Ingest route examples: acceptance, dispatch, latency and the churn audience (task 5.10).

Feature: saas-data-integration
Validates: Requirements 1.4, 2.1, 2.2, 21.2, 21.5, 21.6

`test_ingest_contract.py` covers `ingest.ingest()` -- the parser, in isolation. This file covers
the **route**: that `POST /events` accepts every name in the vocabulary, records it, and hands it
to the handler the dispatch table names, plus the two things only the route can show -- the
latency bound and what a duplicate does.

THE DISPATCH TABLE IS EXERCISED THROUGH THE ROUTE, NOT READ. `DISPATCH` is replaced with
recorders and a real request is posted for each name, so the assertion is that the route consults
the table. Reading `DISPATCH.get(name)` in a test and asserting it is the expected function
proves only that the dict has the entry; it passes just as happily against a route that ignores
the table entirely. That exact failure has already happened once in this repository, to
`_PANEL_RENDERERS`.

The handlers are stubbed rather than left live for the same reason the acceptance claim is
separate from the success claim: `payment_succeeded` reaches the Commission_Engine, which needs a
relationship row to do anything, and a test that let it run would be asserting commission
behaviour under the name "the route accepts a payment event".

Needs a database.
"""
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import ingest, main, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

#: Salts every address and event id. Unique per run so a row written by an earlier run -- or by a
#: mutation run against broken code -- is never read as this run's.
_RUN = secrets.token_hex(4)

_ids = {"n": 0}

#: The seven names the dispatch table routes, and the five it records only. Written out rather
#: than derived from `main.DISPATCH`, because deriving the expectation from the table under test
#: would make any change to the table agree with itself.
_DISPATCHED = {
    "signed_up", "payment_succeeded", "refunded", "referral_linked",
    "plan_changed", "subscribed", "cancelled",
}
_RECORDED_ONLY = {"backtest_run", "paper_deployed", "trial_started", "trial_ended", "last_active"}

#: Props that make each event's required fields complete. Absent from this table means "no props
#: required", which `ingest.REQUIRED_PROPS` is the authority on.
_PROPS = {
    "payment_succeeded": {"payment_id": "pay_" + _RUN, "amount_minor": 100000,
                          "currency": "INR", "plan": "pro",
                          "paid_at": "2031-01-01T00:00:00Z"},
    "refunded": {"payment_id": "pay_" + _RUN, "refunded_at": "2031-01-02T00:00:00Z"},
    "referral_linked": {"referrer_account_id": "acct_a_" + _RUN,
                        "referred_account_id": "acct_b_" + _RUN,
                        "relationship_created_at": "2031-01-01T00:00:00Z"},
    "last_active": {"last_active_at": "2031-01-01T00:00:00Z"},
}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def recorders(monkeypatch):
    """`DISPATCH` replaced by recorders, one per name the real table routes."""
    seen = []

    def make(name):
        def handler(ev):
            seen.append((name, ev.event, ev.email))
            return {"stub": name}
        return handler

    monkeypatch.setattr(main, "DISPATCH", {n: make(n) for n in sorted(_DISPATCHED)})
    return seen


def _addr(label):
    return "ing-" + label + "-" + _RUN + "@example.invalid"


def _post(client, event, email, props=None, event_id=None):
    _ids["n"] += 1
    body = {
        "event": event,
        "email": email,
        "event_id": event_id or ("evt-" + _RUN + "-" + str(_ids["n"])),
        "props": props if props is not None else dict(_PROPS.get(event, {})),
    }
    raw = json.dumps(body).encode("utf-8")
    signature = hmac.new(main.EVENT_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/events", content=raw,
                       headers={"X-Signature": signature,
                                "Content-Type": "application/json"}), body


def _rows(event_id):
    return one("SELECT count(*) AS n FROM product_events WHERE event_id = %s", (event_id,))["n"]


# ---------------- acceptance and dispatch (R2.1, R2.2) ----------------

def test_the_vocabulary_is_exactly_the_dispatched_and_the_recorded_only():
    """The two groups below must together be the whole vocabulary, or a name is untested."""
    assert _DISPATCHED | _RECORDED_ONLY == set(ingest.EVENT_NAMES)
    assert _DISPATCHED & _RECORDED_ONLY == set()


@pytest.mark.parametrize("event", sorted(ingest.EVENT_NAMES))
def test_every_event_name_is_accepted_and_recorded_once(client, recorders, event):
    """R2.1, R2.2, R21.2, R21.5: every name in the vocabulary is accepted with a 200."""
    response, body = _post(client, event, _addr("accept"))

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["ok"] is True
    assert answer["duplicate"] is False
    assert answer["event_id"] == body["event_id"]
    assert _rows(body["event_id"]) == 1


@pytest.mark.parametrize("event", sorted(_DISPATCHED))
def test_the_route_hands_the_event_to_the_handler_the_table_names(client, recorders, event):
    response, _body = _post(client, event, _addr("dispatch"))

    assert response.status_code == 200, response.text
    assert [name for name, _e, _m in recorders] == [event]
    assert response.json()["stub"] == event, "the handler's return is merged into the body"


@pytest.mark.parametrize("event", sorted(_RECORDED_ONLY))
def test_a_recognised_name_with_no_table_entry_is_recorded_and_dispatches_nothing(
        client, recorders, event):
    """R2.1, R21.5, R21.6: `backtest_run`, `paper_deployed`, the trial pair and `last_active`
    are accepted because live features read them from Event_Store, not because anything is
    triggered by them."""
    response, body = _post(client, event, _addr("quiet"))

    assert response.status_code == 200
    assert recorders == []
    assert _rows(body["event_id"]) == 1
    assert "dispatch_failed" not in response.json()


def test_an_unknown_name_is_recorded_and_parked_with_202(client, recorders):
    """R2.7. 202 is the bridge being told the event was parked rather than acted on."""
    response, body = _post(client, "renamed_in_the_product", _addr("unknown"), props={})

    assert response.status_code == 202
    assert recorders == []
    assert _rows(body["event_id"]) == 1


def test_a_duplicate_delivery_is_answered_but_dispatches_nothing(client, recorders):
    """R3.2. The de-duplicating INSERT is what makes a retrying bridge safe at the top of the
    stack, so the second delivery must not reach the handler a second time."""
    first, body = _post(client, "subscribed", _addr("dup"))
    assert first.json()["duplicate"] is False
    assert len(recorders) == 1

    second, _ = _post(client, "subscribed", body["email"], event_id=body["event_id"])

    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert len(recorders) == 1, "a duplicate dispatched a second time"
    assert _rows(body["event_id"]) == 1


def test_a_handler_that_raises_still_leaves_the_event_recorded(client, monkeypatch):
    """R1.4. Dispatch happens after the commit, so a handler failure cannot lose the event."""
    def boom(ev):
        raise RuntimeError("handler exploded")

    monkeypatch.setattr(main, "DISPATCH", {"subscribed": boom})
    response, body = _post(client, "subscribed", _addr("boom"))

    assert response.status_code == 200
    assert response.json()["dispatch_failed"] is True
    assert _rows(body["event_id"]) == 1


def test_a_bad_signature_is_refused_and_records_nothing(client):
    """R1.3. Checked over the raw bytes before anything is parsed or written."""
    raw = json.dumps({"event": "subscribed", "email": _addr("unsigned"),
                      "event_id": "evt-" + _RUN + "-unsigned"}).encode("utf-8")
    response = client.post("/events", content=raw,
                           headers={"X-Signature": "0" * 64,
                                    "Content-Type": "application/json"})
    assert response.status_code == 401
    assert _rows("evt-" + _RUN + "-unsigned") == 0


# ---------------- latency (R1.4) ----------------

def test_an_accepted_payload_is_answered_well_inside_the_bound(client, recorders):
    """R1.4 bounds the answer at 2000 ms. Asserted generously and on a recorded-only name, so
    the measurement is the route -- verify, commit, answer -- and not a handler's work.

    The durability half of R1.4 belongs to Property 6; this is only the answer.
    """
    started = time.monotonic()
    response, body = _post(client, "last_active", _addr("latency"))
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert _rows(body["event_id"]) == 1, "committed before the answer, not after it"
    assert elapsed < 2.0, elapsed


# ---------------- the churn audience (R21.6) ----------------

def _event(email, name, props=None, occurred=None, source_ts=None):
    q("""INSERT INTO product_events (user_email, event, props, source, occurred_at, source_ts)
         VALUES (%s,%s,%s,'webhook', COALESCE(%s, now()), %s)""",
      (email, name, json.dumps(props or {}), occurred, source_ts))


def _at_risk(email):
    return email in {r["user_email"] for r in main.nudge_audience("churn_risk", 500)}


def _recent_iso():
    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


class TestChurnAudience:
    """R21.6: the ten-day event-absence heuristic is replaced by the last-active timestamp.

    The old rule asked "has anything other than `subscribed` been recorded in ten days", which
    answered a question nobody asked: it called a paying, happy user idle because nothing else
    happened to be recorded for them, and called a user active because an unrelated event
    arrived. Each test below is a case the two rules answer differently.
    """

    def test_a_subscriber_idle_past_the_window_is_at_risk(self):
        email = _addr("idle")
        _event(email, "subscribed")
        _event(email, "last_active", {"last_active_at": "2020-01-01T00:00:00Z"})
        assert _at_risk(email)

    def test_a_subscriber_active_yesterday_is_not_at_risk(self):
        email = _addr("active")
        _event(email, "subscribed")
        _event(email, "last_active", {"last_active_at": _recent_iso()})
        assert not _at_risk(email)

    def test_a_subscriber_with_no_last_active_row_is_never_nudged(self):
        """Absent telemetry is not evidence of churn. Under the old rule this user was the
        *typical* member of the audience, because no other event had been recorded for them."""
        email = _addr("silent")
        _event(email, "subscribed")
        assert not _at_risk(email)

    def test_an_unrelated_recent_event_no_longer_counts_as_activity(self):
        """The other half of the old rule's error: any event at all reset the clock."""
        email = _addr("noise")
        _event(email, "subscribed")
        _event(email, "last_active", {"last_active_at": "2020-01-01T00:00:00Z"})
        _event(email, "backtest_run")
        assert _at_risk(email), "a backtest does not mean the user is still active"

    def test_a_cancelled_subscriber_is_never_nudged(self):
        email = _addr("gone")
        _event(email, "subscribed")
        _event(email, "cancelled")
        _event(email, "last_active", {"last_active_at": "2020-01-01T00:00:00Z"})
        assert not _at_risk(email)

    def test_an_unparseable_timestamp_falls_back_instead_of_failing_the_run(self):
        """`props.last_active_at` is accepted and never validated, so it can hold any string.
        A bare cast would raise *invalid input syntax* and take all four audiences down with it,
        because `/activation/run` loops over them in one request."""
        stale = _addr("garbage_old")
        _event(stale, "subscribed")
        _event(stale, "last_active", {"last_active_at": "yesterday"},
               occurred="2020-02-02T00:00:00Z", source_ts="2020-02-02T00:00:00Z")

        fresh = _addr("garbage_new")
        _event(fresh, "subscribed")
        _event(fresh, "last_active", {"last_active_at": "not-a-date"})

        # Neither raised, and each fell back to when the row was actually delivered.
        assert _at_risk(stale)
        assert not _at_risk(fresh)

    def test_an_absent_timestamp_falls_back_to_the_delivery(self):
        email = _addr("noprops")
        _event(email, "subscribed")
        _event(email, "last_active", {}, occurred="2020-03-03T00:00:00Z")
        assert _at_risk(email)

    def test_the_newest_last_active_row_decides(self):
        """Several `last_active` rows accumulate per user; the recent one is the answer."""
        email = _addr("many")
        _event(email, "subscribed")
        _event(email, "last_active", {"last_active_at": "2020-01-01T00:00:00Z"})
        _event(email, "last_active", {"last_active_at": _recent_iso()})
        assert not _at_risk(email)

    def test_every_nudge_audience_still_composes_and_runs(self):
        """The churn rewrite must not have broken the other three, and `nudge_audience` is where
        a quantifier's braces meet an f-string."""
        assert set(main.NUDGE_SQL) == {"no_backtest", "no_paper", "paper_7d", "churn_risk"}
        for nudge in main.NUDGE_SQL:
            assert isinstance(main.nudge_audience(nudge, 5), list)

    def test_the_old_event_absence_heuristic_is_gone(self):
        """R21.6 replaces it, so the shape it was written in must not still be in the query."""
        sql = main.NUDGE_SQL["churn_risk"]
        assert "b.event<>'subscribed'" not in sql
        assert "last_active" in sql
