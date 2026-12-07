"""Run: GROWTH_DB_URL=postgresql://... pytest -q  (the model API + SMTP are mocked)."""
import hashlib
import hmac
import itertools
import json
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import compliance, llm, mailer  # noqa: E402
from growth_api.app import main  # noqa: E402
from growth_api.app.db import q  # noqa: E402

H = {"x-api-key": "k"}


# ---------- compliance ----------

@pytest.mark.parametrize("text", [
    "Guaranteed profits every week!", "Our bot made 42% returns last month",
    "Risk-free crypto income", "Safer than fixed deposits", "Solve your money problems with algo trading",
    "We act as custodian of your keys",
])
def test_blocks_claims(text):
    assert not compliance.check(text, "x").ok


def test_clean_post_gets_disclaimer():
    r = compliance.check("Overfitting is the #1 reason backtests disappoint. Here's how to spot it.", "telegram")
    assert r.ok and "unregulated" in r.fixed_text


def test_x_uses_short_disclaimer():
    r = compliance.check("Walk-forward testing beats one backtest.", "x")
    assert compliance.ASCI_SHORT in r.fixed_text


def test_email_gets_unsubscribe_not_asci():
    r = compliance.check("Hi Ravi, loved your options video.", "email", "outreach")
    assert r.ok and "{{unsubscribe_url}}" in r.fixed_text and "NFTs" not in r.fixed_text


def test_cryptocurrency_word_not_flagged():
    r = compliance.check("cryptocurrency derivatives", "email", "outreach")
    assert not any(w["rule"] == "currency_word" for w in r.warnings)


# ---------- end-to-end ----------

@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate
    migrate.run()
    migrate.run()  # must be safe to run twice (every deploy runs it)


@pytest.fixture(autouse=True)
def clean_db(migrated):
    q("""TRUNCATE contacts, drafts, suppression, consent, product_events, nudges_sent, reports, affiliates, clicks,
         attributions, payments, commissions, payouts, referral_codes, referral_rewards, launch_platforms, launch_kit, content_batches,
         users, sessions, login_attempts, audit_log
         RESTART IDENTITY CASCADE""")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(llm, "score_creator", lambda p: {"score": 80 if "Algo" in p["name"] else 20,
                                                          "reason": "fit", "red_flags": [], "personal_hook": "your iron condor video"})
    monkeypatch.setattr(llm, "draft_outreach", lambda c, s: {"subject": f"Founding creator? (step {s})",
                                                              "body": f"Hi {c['name']}, saw {c['personal_hook']}. Apply: {{{{join_url}}}}"})
    monkeypatch.setattr(llm, "draft_activation", lambda n, c: {"subject": "Your first backtest", "body": "Run one: {{cta_url}}"})
    monkeypatch.setattr(llm, "draft_content", lambda t, ch, *a, **k: {"title": t, "body": f"Lesson about {t} for {ch}"})
    monkeypatch.setattr(llm, "classify_reply", lambda t: {"intent": "interested", "summary": "wants call",
                                                           "suggested_reply": "Great, here's my calendar."})
    monkeypatch.setattr(llm, "write_report", lambda m: "brief")
    monkeypatch.setattr(llm, "creator_content_ideas", lambda c: {"body": "Idea list"})
    monkeypatch.setattr(llm, "partner_pitch", lambda p: {"subject": f"Partnership: {p['name']}", "body": "Let's integrate."})
    monkeypatch.setattr(llm, "comparison_page", lambda c: {"title": c, "body": f"Fair comparison with {c}"})
    monkeypatch.setattr(llm, "launch_kit", lambda c: {"tagline_60": "Prove it before you deploy it", "faq": []})
    sent = []
    monkeypatch.setattr(mailer, "send_email", lambda to, s, b, **k: sent.append((to, s, b)) or "<id>")
    from growth_api.app import auth
    auth.bootstrap_owner()
    c = TestClient(main.app)
    assert c.post("/login", data={"login": "admin", "password": "p"}, follow_redirects=False).status_code == 303
    c.sent = sent
    return c


def anon():
    return TestClient(main.app)


def test_full_creator_pipeline(client):
    profiles = [{"name": "Algo Ravi", "channel_url": "u1", "platform": "youtube", "email": "ravi@x.com"},
                {"name": "Pump King", "channel_url": "u2", "platform": "youtube", "email": "pump@x.com"}]
    assert client.post("/creators/ingest", json=profiles, headers=H).json() == {"added": 2, "skipped": 0}
    assert client.post("/creators/ingest", json=profiles, headers=H).json()["skipped"] == 2

    assert client.post("/outreach/draft-due", headers=H).json()["drafted"] == 1  # low score excluded
    assert client.post("/outreach/draft-due", headers=H).json()["drafted"] == 0  # pending blocks duplicates

    # nothing sends before approval
    assert client.post("/send/approved", headers=H).json()["sent"] == 0

    page = client.get("/approvals")
    assert "Algo Ravi" in page.text
    d = q("SELECT * FROM drafts")[0]
    r = client.post(f"/approvals/{d['id']}", data={"action": "approve", "subject": d["subject"], "body": d["body"]}, follow_redirects=False)
    assert r.status_code == 303
    assert client.post("/send/approved", headers=H).json()["sent"] == 1
    assert "Unsubscribe" in client.sent[0][2]
    assert q("SELECT stage FROM contacts WHERE email='ravi@x.com'")[0]["stage"] == "contacted"

    # follow-up becomes due after 4 days
    q("UPDATE drafts SET sent_at = now() - interval '5 days'")
    assert client.post("/outreach/draft-due", headers=H).json()["drafted"] == 1

    # reply stops the sequence and drafts a response
    out = client.post("/replies/classify", json={"from_email": "Ravi@x.com", "text": "sounds good"}, headers=H).json()
    assert out["intent"] == "interested"
    assert q("SELECT stage FROM contacts WHERE email='ravi@x.com'")[0]["stage"] == "interested"
    assert q("SELECT count(*) n FROM drafts WHERE kind='followup' AND status='pending'")[0]["n"] == 0
    assert q("SELECT count(*) n FROM drafts WHERE kind='reply'")[0]["n"] == 1


def test_editing_into_noncompliant_text_is_refused(client):
    client.post("/creators/ingest", json=[{"name": "Algo A", "channel_url": "a", "platform": "youtube", "email": "a@x.com"}], headers=H)
    client.post("/outreach/draft-due", headers=H)
    d = q("SELECT * FROM drafts")[0]
    r = client.post(f"/approvals/{d['id']}", data={"action": "approve", "subject": "x", "body": "Guaranteed 30% returns"})
    assert r.status_code == 400


def test_unsubscribe(client):
    client.post("/creators/ingest", json=[{"name": "Algo B", "channel_url": "b", "platform": "youtube", "email": "b@x.com"}], headers=H)
    t = mailer.unsub_token("b@x.com")
    assert client.get(f"/unsubscribe?e=b@x.com&t={t}").status_code == 200
    assert client.get("/unsubscribe?e=b@x.com&t=bad").status_code == 400
    assert client.post("/outreach/draft-due", headers=H).json()["drafted"] == 0


#: One Event_Id per delivery, which the envelope requires on every payload (R3.1).
_DELIVERY = itertools.count()


def _envelope_defaults(event):
    """Per-event props Event_Ingest now requires that these payloads never carried.

    R2.3 makes `plan` and `paid_at` required on `payment_succeeded`, and R2.4 makes
    `refunded_at` required on `refunded`. Filled here for the same reason `event_id` is:
    the tests predate the envelope. `paid_at` is *now* rather than a constant because the
    tier count in `affiliate_stats` only counts payments inside a 35-day window, so a fixed
    past date would quietly drop every creator back to the lowest tier.
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    return {"payment_succeeded": {"plan": "pro", "paid_at": now},
            "refunded": {"refunded_at": now}}.get(event, {})

def _signed(client, payload):
    """POST a payload to `/events` signed the way Webhook_Bridge signs it.

    The `event_id` is supplied here because Event_Ingest requires one and 422s a payload without
    it (R3.1): these payloads predate the field. A caller that passes its own `event_id` keeps it.

    A fresh id per call, deliberately, rather than a digest of the body. A redelivery of the *same
    source row change* carries the same Event_Id and is absorbed by `uq_product_events_event_id`
    before any handler runs (R3.2) -- but two deliveries of one payment is also what happens when
    the bridge emits an INSERT and then an UPDATE for it, and that pair reaches the
    Commission_Engine and must not pay twice (R3.3). A new id each time is what keeps the
    duplicate-webhook assertions in this file testing the second, stronger guarantee.
    """
    payload = {"event_id": "t-%d" % next(_DELIVERY), **payload}
    defaults = _envelope_defaults(payload.get("event"))
    if defaults:
        payload = {**payload, "props": {**defaults, **(payload.get("props") or {})}}
    raw = json.dumps(payload).encode()
    sig = hmac.new(b"s", raw, hashlib.sha256).hexdigest()
    return client.post("/events", content=raw, headers={"x-signature": sig, "content-type": "application/json"})


def test_events_and_activation(client):
    assert _signed(client, {"email": "u@x.com", "event": "signed_up"}).status_code == 200
    assert client.post("/events", content=b"{}", headers={"x-signature": "nope"}).status_code == 401
    q("UPDATE product_events SET occurred_at = now() - interval '2 days'")
    assert client.post("/activation/run", headers=H).json()["created"] == {"no_backtest": 1}
    assert client.post("/activation/run", headers=H).json()["created"] == {}  # never twice
    d = q("SELECT * FROM drafts")[0]
    assert d["status"] == "pending" and d["compliance"]["to"] == "u@x.com"


def test_content_and_report(client):
    out = client.post("/content/draft", json={"topic": "overfitting", "channels": ["x", "telegram"]}, headers=H).json()
    assert len(out["drafts"]) == 2
    bodies = [r["body"] for r in q("SELECT body FROM drafts")]
    assert all("unregulated" in b for b in bodies)
    assert client.post("/report/weekly", headers=H).json()["narrative"] == "brief"


def test_auth_required(client):
    assert client.post("/send/approved").status_code == 401
    r = anon().get("/approvals", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/approvals"


# ---------- creator affiliate program ----------

def _onboard(client, name="Small Creator", email="sc@x.com", rate=""):
    client.post("/join", data={"name": name, "email": email, "platform": "youtube",
                               "channel_url": f"https://yt/{email}", "audience_size": "4200", "about": "options"})
    aff = q("SELECT id FROM affiliates WHERE email=%s", (email,))[0]
    r = client.post(f"/admin/affiliates/{aff['id']}", data={"action": "approve", "rate": rate}, follow_redirects=False)
    assert r.status_code == 303
    a = q("SELECT * FROM affiliates WHERE email=%s", (email,))[0]
    assert a["status"] == "invited"
    assert "Accept agreement" in client.get(f"/contract/{a['token']}").text
    client.post(f"/contract/{a['token']}", data={"full_name": name}, follow_redirects=False)
    return q("SELECT * FROM affiliates WHERE email=%s", (email,))[0]


def _click(client, code, tag=None):
    r = client.get(f"/r/{code}" + (f"?c={tag}" if tag else ""), follow_redirects=False)
    assert r.status_code == 302
    return r.headers["location"].split("vq_click=")[1].split("&")[0]


def _signup_and_pay(client, code, email, amount=999, pid=None, tag=None):
    cid = _click(client, code, tag)
    _signed(client, {"email": email, "event": "signed_up",
                     "props": {"ref_code": code, "click_id": cid}})
    # R13.1, R13.2: eligibility comes from the SaaS relationship record, not the click. The
    # signup above is analytics labelling only; this event is what makes the attribution
    # earn. Dated well before the payment so the commission is `pending` and not `flagged`
    # (R10.4), and with distinct account ids so it is not read as a self-referral (R10.6).
    _signed(client, {"email": email, "event": "referral_linked",
                     "props": {"referrer_account_id": "acct_" + code,
                               "referred_account_id": "acct_" + email,
                               "ref_code": code,
                               "relationship_created_at": "2020-01-01T00:00:00Z"}})
    return _signed(client, {"email": email, "event": "payment_succeeded",
                            "props": {"payment_id": pid or f"pay_{email}",
                                      "amount_inr": amount}}).json()


def test_affiliate_contract_and_dashboard(client):
    a = _onboard(client)
    assert a["status"] == "active" and a["contract_accepted_name"] == "Small Creator"
    welcome = q("SELECT body FROM drafts WHERE kind='affiliate'")[0]["body"]
    assert f"/contract/{a['token']}" in welcome and f"/r/{a['code']}" in welcome
    assert "Your link" in client.get(f"/p/{a['token']}").text
    assert client.get("/p/nope").status_code == 404


def test_link_redirect_carries_attribution(client):
    a = _onboard(client)
    loc = client.get(f"/r/{a['code']}?c=video-1", follow_redirects=False).headers["location"]
    assert f"ref={a['code']}" in loc and "utm_content=video-1" in loc and "vq_click=" in loc
    assert client.get("/r/unknown", follow_redirects=False).headers["location"].startswith("https://vyomquant.in")


def test_commission_tiers_refund_and_payout(client):
    a = _onboard(client)
    out = _signup_and_pay(client, a["code"], "buyer0@x.com", 1000)
    assert out["commission"]["rate"] == 20.0 and out["commission"]["amount"] == 200.0
    # duplicate webhook does not double-pay
    dup = _signed(client, {"email": "buyer0@x.com", "event": "payment_succeeded",
                           "props": {"payment_id": "pay_buyer0@x.com", "amount_inr": 1000}}).json()
    assert dup["commission"] is None
    for i in range(1, 10):
        _signup_and_pay(client, a["code"], f"buyer{i}@x.com", 1000)
    # 10 active paid users -> 30% tier on the next payment
    out = _signup_and_pay(client, a["code"], "buyer10@x.com", 1000)
    assert out["commission"]["rate"] == 30.0

    # refund inside hold window -> clawed back
    _signed(client, {"email": "buyer3@x.com", "event": "refunded", "props": {"payment_id": "pay_buyer3@x.com"}})
    assert q("SELECT status FROM commissions WHERE payment_id='pay_buyer3@x.com'")[0]["status"] == "clawed_back"

    # nothing payable before hold period ends
    assert client.post("/payouts/run", headers=H).json()["payouts"] == []
    q("UPDATE commissions SET created_at = now() - interval '31 days'")
    res = client.post("/payouts/run?period=2026-10", headers=H).json()["payouts"][0]
    # buyers 0-8 at 20% (= 1800, minus refunded buyer3 = 1600) + buyers 9 and 10 at 30% (the 10th paid user
    # already counts toward the tier, as the contract says) = 600  -> 2200
    assert res["gross"] == 2200.0 and res["tds"] == 0.0
    assert client.post("/payouts/run?period=2026-10", headers=H).json()["payouts"] == []  # idempotent

    # refund after payout -> negative adjustment carried to next payout
    _signed(client, {"email": "buyer5@x.com", "event": "refunded", "props": {"payment_id": "pay_buyer5@x.com"}})
    adj = q("SELECT amount_inr FROM commissions WHERE payment_id='pay_buyer5@x.com' AND status='adjustment'")[0]
    assert float(adj["amount_inr"]) == -200.0

    p = q("SELECT id FROM payouts")[0]
    client.post(f"/admin/payouts/{p['id']}", data={"reference": "UTR123"})
    assert q("SELECT status FROM payouts")[0]["status"] == "paid"
    # R6.8: the portal renders canonical money text -- grouped, carrying the currency
    # code (a creator holding USD and INR has to know which one this is), and signed for
    # a reversal. The payout total is now asserted too: task 13.1 made run_payouts write
    # both money representations, so payouts.net_minor is populated and the portal renders
    # the figure instead of the dash it showed while that column stayed NULL.
    page = client.get("/p/" + a["token"]).text
    assert "\u20b92,200.00 INR" in page   # the payout net, from payouts.net_minor
    assert "\u20b91,000.00 INR" in page   # commission base, grouped
    assert "-\u20b9200.00 INR" in page    # the adjustment, carrying its sign
    assert "\u20b9300.00 INR" in page     # the 30% tier commission


def test_fixed_rate_contract(client):
    a = _onboard(client, rate="35")
    assert _signup_and_pay(client, a["code"], "f@x.com", 2000)["commission"]["amount"] == 700.0
    assert "35.00%" in client.get(f"/contract/{a['token']}").text


def test_rate_outside_band_rejected(client):
    client.post("/join", data={"name": "Z", "email": "z@x.com", "channel_url": "z"})
    aff = q("SELECT id FROM affiliates")[0]
    assert client.post(f"/admin/affiliates/{aff['id']}", data={"action": "approve", "rate": "50"}).status_code == 400


def test_tds_after_threshold(client):
    a = _onboard(client, rate="40")
    _signup_and_pay(client, a["code"], "big@x.com", 60000)  # 24,000 commission > 20,000 threshold
    q("UPDATE commissions SET created_at = now() - interval '31 days'")
    res = client.post("/payouts/run?period=2026-11", headers=H).json()["payouts"][0]
    assert res["gross"] == 24000.0 and res["tds"] == 480.0


def test_self_referral_and_inactive_links(client):
    a = _onboard(client, email="me@x.com")
    out = _signup_and_pay(client, a["code"], "me@x.com", 1000)
    # R10.6: refused, with the reason recorded rather than the commission
    # merely being absent. The route wraps the engine reply, so the
    # refusal arrives one level in.
    assert out["commission"]["commission"] is None
    assert out["commission"]["reason"] == "self-referral"
    assert q("SELECT status FROM attributions WHERE user_email='me@x.com'")[0]["status"] == "rejected"
    # R13.6: a typed code is no longer flagged for the absence of a click. That reason is
    # retired because it blocked a commission the relationship record says is owed.
    _signed(client, {"email": "typed@x.com", "event": "signed_up",
                     "props": {"ref_code": a["code"]}})
    assert q("SELECT status FROM attributions WHERE user_email='typed@x.com'")[0][
        "status"] == "valid"
    # R13.2 and R3.5: the click-sourced row earns nothing. The payment is recorded and
    # deferred until a `referral_linked` event supplies the relationship.
    pay = _signed(client, {"email": "typed@x.com", "event": "payment_succeeded",
                           "props": {"payment_id": "t1", "amount_inr": 500}}).json()
    assert pay["commission"]["commission"] is None
    assert pay["commission"]["reason"] == "no_relationship"
    assert q("SELECT reason FROM deferred_commissions WHERE payment_id='t1'")[0][
        "reason"] == "no_relationship"


def test_joined_creator_stops_cold_sequence(client):
    client.post("/creators/ingest", json=[{"name": "Algo J", "channel_url": "https://yt/j@x.com",
                                          "platform": "youtube", "email": "j@x.com"}], headers=H)
    client.post("/outreach/draft-due", headers=H)
    body = q("SELECT body FROM drafts")[0]["body"]
    assert "/join" in body and "{{join_url}}" not in body
    _onboard(client, name="Algo J", email="j@x.com")
    assert q("SELECT status FROM drafts WHERE kind='outreach'")[0]["status"] == "rejected"
    assert q("SELECT count(*) n FROM contacts")[0]["n"] == 1


def test_creator_nudges(client):
    _onboard(client)
    q("UPDATE affiliates SET contract_accepted_at = now() - interval '15 days'")
    assert client.post("/affiliates/nudges", headers=H).json()["drafted"] == 1
    assert client.post("/affiliates/nudges", headers=H).json()["drafted"] == 0


# ---------- user referral program ----------

def test_user_referral_flow(client):
    info = client.get("/referrals/code?email=Alice@x.com", headers=H).json()
    assert info["code"].startswith("u-")
    assert client.get("/referrals/code?email=alice@x.com", headers=H).json()["code"] == info["code"]
    cid = _click(client, info["code"])
    _signed(client, {"email": "bob@x.com", "event": "signed_up", "props": {"ref_code": info["code"], "click_id": cid}})
    assert client.get("/referrals/discount?email=bob@x.com", headers=H).json() == {"eligible": True, "percent": 20}
    _signed(client, {"email": "bob@x.com", "event": "payment_succeeded", "props": {"payment_id": "b1", "amount_inr": 999}})
    assert client.get("/referrals/discount?email=bob@x.com", headers=H).json()["eligible"] is False
    assert client.get("/referrals/rewards/ready", headers=H).json() == []  # 14-day qualify window
    q("UPDATE referral_rewards SET eligible_at = now() - interval '1 day'")
    ready = client.get("/referrals/rewards/ready", headers=H).json()
    assert ready[0]["referrer_email"] == "alice@x.com"
    client.post(f"/referrals/rewards/{ready[0]['id']}/applied", headers=H)
    assert q("SELECT status FROM referral_rewards")[0]["status"] == "applied"
    assert q("SELECT count(*) n FROM commissions")[0]["n"] == 0  # referrals never create cash commissions


def test_referral_refund_voids_reward(client):
    code = client.get("/referrals/code?email=a@x.com", headers=H).json()["code"]
    cid = _click(client, code)
    _signed(client, {"email": "r@x.com", "event": "signed_up", "props": {"ref_code": code, "click_id": cid}})
    _signed(client, {"email": "r@x.com", "event": "payment_succeeded", "props": {"payment_id": "r1", "amount_inr": 999}})
    _signed(client, {"email": "r@x.com", "event": "refunded", "props": {"payment_id": "r1"}})
    assert q("SELECT status FROM referral_rewards")[0]["status"] == "void"


# ---------- launch, partners, social ----------

def test_launch_partners_comparison_manual_queue(client):
    seeded = client.post("/launch/seed", headers=H).json()
    assert seeded["platforms"] > 30 and seeded["partners"] > 10
    nxt = client.get("/launch/next", headers=H).json()
    assert nxt[0]["wave"] == 0
    client.post(f"/admin/launch/{nxt[0]['slug']}", data={"status": "submitted", "listing_url": ""})
    assert "Launch tracker" in client.get("/admin/launch").text
    assert client.post("/launch/kit", headers=H).json()["blocking"] == {}

    assert client.post("/partners/draft?limit=2", headers=H).json()["drafted"] == 2
    assert client.post("/content/comparison", headers=H).json()["competitor"] == "3Commas"
    assert client.post("/content/comparison", headers=H).json()["competitor"] == "Cryptohopper"

    out = client.post("/content/draft", json={"topic": "drawdown", "channels": ["instagram", "reddit", "x"]}, headers=H).json()
    ids = [d["id"] for d in out["drafts"]]
    for i in ids:
        d = q("SELECT * FROM drafts WHERE id=%s", (i,))[0]
        client.post(f"/approvals/{i}", data={"action": "approve", "subject": d["subject"] or "", "body": d["body"]})
    manual = client.get("/admin/manual").text
    assert "instagram" in manual and "reddit" in manual
    assert len(client.get("/content/approved?channel=x", headers=H).json()) == 1


def test_weekly_report_includes_creator_metrics(client):
    a = _onboard(client)
    _signup_and_pay(client, a["code"], "w@x.com", 1000)
    m = client.post("/report/weekly", headers=H).json()["metrics"]
    assert m["creator_program"]["active"] == 1 and m["creator_revenue_30d"]["paid_users"] == 1


# ---------- dashboard ----------

def test_dashboard_empty_and_with_data(client):
    r = client.get("/admin")
    assert r.status_code == 200 and "Dashboard" in r.text and "<svg" in r.text
    assert anon().get("/admin", follow_redirects=False).status_code == 303
    a = _onboard(client, name="Leader Creator")
    for i in range(3):
        _signup_and_pay(client, a["code"], f"d{i}@x.com", 1500)
    _signed(client, {"email": "d0@x.com", "event": "backtest_run"})
    page = client.get("/admin").text
    assert "Leader Creator" in page            # leaderboard
    assert "₹4,500" in page                    # revenue + creator revenue (3 x 1500)
    assert "100% of revenue" in page
    assert "Ran a backtest" in page            # funnel
    # Shared navigation: content pages are reached through the five-stage workspace, whose
    # stages are in the sidebar; the old content hrefs are tabs inside those stages.
    for href in ("/admin/pipeline/create", "/admin/pipeline/review", "/admin/pipeline/publish",
                 "/admin/affiliates", "/admin/payouts", "/admin/launch"):
        assert f'href="{href}"' in page


def test_all_admin_pages_share_layout(client):
    client.post("/launch/seed", headers=H)
    for url in ("/approvals", "/admin/manual", "/admin/affiliates", "/admin/payouts", "/admin/launch", "/admin/studio"):
        r = client.get(url)
        assert r.status_code == 200, url
        assert "Quant</span> Growth" in r.text and 'class="on"' in r.text, url


# ---------- content studio ----------

@pytest.fixture
def studio_llm(monkeypatch):
    calls = []

    def fake(topic, ch, angle=None, instruction=None):
        calls.append((topic, ch, angle, instruction))
        if ch == "reddit" and topic == "boom":
            raise RuntimeError("model timeout")
        if ch == "instagram":
            return {"title": topic, "body": "Slide 1: Backtests describe the past\nSlide 2: Fees change everything\n"
                                            "Slide 3: Paper trade first\nCaption: Three rules before you deploy. #algotrading"}
        if ch == "x" and instruction == "make it bad":
            return {"title": topic, "body": "Guaranteed 40% returns with our bot"}
        return {"title": f"{topic} ({ch})", "body": f"{ch} post about {topic}" + (f" [{instruction}]" if instruction else "")}
    monkeypatch.setattr(llm, "draft_content", fake)
    return calls


def _generate(client, topic, platforms, angle="feature"):
    r = client.post("/admin/studio/generate", data={"topic": topic, "angle": angle, "platforms": platforms}, follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"]


def test_studio_home_lists_features_and_platforms(client):
    page = client.get("/admin/studio").text
    assert "29 built-in indicators" in page                  # from product_facts.json
    assert "110+" not in page                                 # retired: only 6 exchanges take orders
    # Long-form and manual-only channels; short-form is made on Generate with AI.
    assert 'value="devto"' in page and 'value="tradingview"' in page
    assert 'value="youtube_short"' not in page and 'href="/admin/pipeline/create"' in page
    assert anon().get("/admin/studio", follow_redirects=False).status_code == 303


def test_studio_generate_preview_and_partial_failure(client, studio_llm):
    loc = _generate(client, "Live security logs", ["x", "instagram", "linkedin", "youtube_short"])
    assert sorted(c[1] for c in studio_llm) == ["instagram", "linkedin", "x", "youtube_short"]
    assert all(c[2] == "feature" for c in studio_llm)
    drafts = q("SELECT channel, status, batch_id, body FROM drafts ORDER BY id")
    assert len(drafts) == 4 and all(d["status"] == "pending" and d["batch_id"] for d in drafts)
    assert all("unregulated" in d["body"] for d in drafts)   # ASCI disclaimer auto-added
    page = client.get(loc).text
    assert "/280" in page                                    # X preview with counter
    assert "Fees change everything" in page and "1/3" in page  # Instagram slides rendered as tiles
    assert "Narendra · Founder, VyomQuant" in page           # LinkedIn preview
    assert "auto-posts when approved" in page and "Post manually queue" in page

    loc2 = _generate(client, "boom", ["x", "reddit"])
    assert "failed=Reddit" in loc2
    assert "Could not generate: Reddit" in client.get(loc2).text
    assert q("SELECT count(*) n FROM drafts WHERE channel='x'")[0]["n"] == 2


def test_studio_edit_regenerate_and_compliance(client, studio_llm):
    loc = _generate(client, "Paper trading", ["x"])
    d = q("SELECT * FROM drafts")[0]
    # edit into a banned claim: blocked, cannot approve
    client.post(f"/admin/studio/draft/{d['id']}", data={"action": "save", "subject": "", "body": "Risk-free income guaranteed"})
    assert "Blocked by compliance" in client.get(loc).text
    assert client.post(f"/admin/studio/draft/{d['id']}", data={"action": "approve"}).status_code == 400
    # regenerate with an instruction fixes it
    client.post(f"/admin/studio/draft/{d['id']}", data={"action": "regenerate", "instruction": "shorter, Hinglish"})
    assert studio_llm[-1] == ("Paper trading", "x", "feature", "shorter, Hinglish")
    d = q("SELECT * FROM drafts")[0]
    assert "[shorter, Hinglish]" in d["body"] and d["status"] == "pending" and not d["compliance"]["blocking"]
    # a regenerate that produces a banned claim is caught too
    client.post(f"/admin/studio/draft/{d['id']}", data={"action": "regenerate", "instruction": "make it bad"})
    assert q("SELECT compliance FROM drafts")[0]["compliance"]["blocking"]


def test_studio_schedule_does_not_publish_early(client, studio_llm):
    _generate(client, "Risk settings", ["x", "telegram"])
    x, tg = q("SELECT id FROM drafts ORDER BY channel DESC")   # x, telegram
    client.post(f"/admin/studio/draft/{x['id']}", data={"action": "schedule", "when": "2099-01-01T09:30"})
    client.post(f"/admin/studio/draft/{tg['id']}", data={"action": "approve"})
    assert client.get("/content/approved?channel=x", headers=H).json() == []          # not yet
    assert len(client.get("/content/approved?channel=telegram", headers=H).json()) == 1
    row = q("SELECT status, scheduled_at AT TIME ZONE 'Asia/Kolkata' AS local FROM drafts WHERE id=%s", (x["id"],))[0]
    assert row["status"] == "approved" and row["local"].strftime("%Y-%m-%d %H:%M") == "2099-01-01 09:30"
    assert "Risk settings (x)" in client.get("/admin").text      # dashboard "scheduled posts"
    q("UPDATE drafts SET scheduled_at = now() - interval '1 minute' WHERE id=%s", (x["id"],))
    assert len(client.get("/content/approved?channel=x", headers=H).json()) == 1      # due now
    assert client.post(f"/admin/studio/draft/{x['id']}", data={"action": "schedule", "when": ""}).status_code == 400


def test_studio_approve_all_skips_blocked(client, studio_llm):
    loc = _generate(client, "Marketplace", ["x", "linkedin", "telegram"])
    bid = loc.rsplit("/", 1)[1]
    bad = q("SELECT id FROM drafts WHERE channel='linkedin'")[0]["id"]
    client.post(f"/admin/studio/draft/{bad}", data={"action": "save", "subject": "", "body": "Safer than fixed deposits"})
    client.post(f"/admin/studio/{bid}/approve-all")
    st = {r["channel"]: r["status"] for r in q("SELECT channel, status FROM drafts")}
    assert st == {"x": "approved", "telegram": "approved", "linkedin": "pending"}
    assert "Marketplace" in client.get("/admin/studio").text   # recent batches list


def test_manual_queue_separates_scheduled(client, studio_llm):
    _generate(client, "Shorts idea", ["youtube_short", "reddit"])
    yt, rd = q("SELECT id FROM drafts ORDER BY channel DESC")   # youtube_short, reddit
    client.post(f"/admin/studio/draft/{yt['id']}", data={"action": "schedule", "when": "2099-05-05T18:00"})
    client.post(f"/admin/studio/draft/{rd['id']}", data={"action": "approve"})
    # /admin/manual now redirects into the one manual-posting page of the Publish stage.
    page = client.get("/admin/manual").text
    drafts = page[page.index('id=drafts'):]
    assert "Scheduled for later (1)" in drafts and "Scheduled 05 May 18:00" in drafts
    due = drafts[:drafts.index("Scheduled for later")]
    assert "reddit" in due and "youtube_short" not in due


# ---------- team sign-in ----------

def _invite(client, email, role, name="Team Mate"):
    r = client.post("/admin/team", data={"name": name, "email": email, "role": role}, follow_redirects=False)
    assert r.status_code == 303
    link = r.headers["location"].split("link=")[1].split("&")[0]
    return "/invite/" + link.rsplit("/invite/", 1)[1]


def _join(path, password="a-strong-pass-123"):
    c = anon()
    assert "Welcome" in c.get(path).text
    r = c.post(path, data={"password": password, "password2": password}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    return c


def test_invite_flow_and_editor_permissions(client):
    path = _invite(client, "Editor@VyomQuant.in", "editor", "Priya")
    c = anon()
    r = c.post(path, data={"password": "short", "password2": "short"}, follow_redirects=False)
    assert "error=" in r.headers["location"]                       # too short
    ed = _join(path)
    assert anon().get(path).text.count("Link expired") == 1        # invite works once
    page = ed.get("/admin").text
    nav = page[page.index("<nav id=sidebar"):page.index("</nav>")]
    assert "Priya · editor" in page and 'href="/admin/pipeline/create"' in nav
    create = ed.get("/admin/pipeline/create").text      # the studio is a tab of the Create stage
    assert 'href="/admin/studio"' in create[create.index('<nav class=ws'):]
    assert 'href="/admin/payouts"' not in page and 'href="/admin/team"' not in page
    assert ed.get("/admin/studio").status_code == 200
    assert ed.get("/admin/payouts").status_code == 403
    assert ed.get("/admin/team").status_code == 403
    # can sign in later with the email in any case
    c2 = anon()
    assert c2.post("/login", data={"login": "EDITOR@vyomquant.in", "password": "a-strong-pass-123"},
                   follow_redirects=False).headers["location"] == "/admin"


def test_viewer_is_read_only_and_decisions_are_attributed(client):
    client.post("/creators/ingest", json=[{"name": "Algo V", "channel_url": "v", "platform": "youtube", "email": "v@x.com"}], headers=H)
    client.post("/outreach/draft-due", headers=H)
    d = q("SELECT * FROM drafts")[0]
    viewer = _join(_invite(client, "view@x.com", "viewer", "Vik"))
    vpage = viewer.get("/admin").text
    assert 'href="/admin/studio"' not in vpage and 'href="/approvals"' not in vpage   # no links to pages they can't open
    assert viewer.get("/admin/affiliates").status_code == 200
    assert viewer.get("/approvals").status_code == 403
    assert viewer.post(f"/approvals/{d['id']}", data={"action": "approve", "subject": "s", "body": d["body"]}).status_code == 403
    editor = _join(_invite(client, "ed@x.com", "editor", "Esha"))
    editor.post(f"/approvals/{d['id']}", data={"action": "approve", "subject": d["subject"], "body": d["body"]})
    row = q("SELECT d.status, u.name FROM drafts d JOIN users u ON u.id=d.decided_by")[0]
    assert row == {"status": "approved", "name": "Esha"}
    log = client.get("/admin/activity").text
    assert "Esha" in log and "draft_approved" in log and "user_invited" in log


def test_login_throttle_and_open_redirect(client):
    c = anon()
    for _ in range(5):
        r = c.post("/login", data={"login": "admin", "password": "wrong"}, follow_redirects=False)
        assert "Wrong" in r.headers["location"]
    r = c.post("/login", data={"login": "admin", "password": "p"}, follow_redirects=False)
    assert "Too+many" in r.headers["location"]                      # locked even with the right password
    q("DELETE FROM login_attempts")
    r = c.post("/login", data={"login": "admin", "password": "p", "next": "//evil.com/x"}, follow_redirects=False)
    assert r.headers["location"] == "/admin"


def test_cross_site_post_blocked(client):
    client.post("/launch/seed", headers=H)
    r = client.post("/admin/launch/peerlist", data={"status": "submitted"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/admin/launch/peerlist", data={"status": "submitted"}, headers={"origin": "http://testserver"},
                    follow_redirects=False)
    assert r.status_code == 303


def test_deactivate_and_password_change_end_sessions(client):
    path = _invite(client, "temp@x.com", "editor")
    ed = _join(path)
    uid = q("SELECT id FROM users WHERE email='temp@x.com'")[0]["id"]
    client.post(f"/admin/team/{uid}", data={"action": "deactivate"})
    assert ed.get("/admin", follow_redirects=False).status_code == 303   # kicked out
    assert anon().post("/login", data={"login": "temp@x.com", "password": "a-strong-pass-123"},
                       follow_redirects=False).headers["location"].startswith("/login?error")
    # owner can't change their own account from the team page
    me = q("SELECT id FROM users WHERE email='admin'")[0]["id"]
    assert client.post(f"/admin/team/{me}", data={"action": "deactivate"}).status_code == 400
    # changing password signs out other devices
    other = anon()
    other.post("/login", data={"login": "admin", "password": "p"})
    assert other.get("/admin", follow_redirects=False).status_code == 200
    r = client.post("/account", data={"current": "p", "password": "new-long-password-1", "password2": "new-long-password-1"},
                    follow_redirects=False)
    assert "Password+changed" in r.headers["location"]
    assert other.get("/admin", follow_redirects=False).status_code == 303
    assert client.get("/admin", follow_redirects=False).status_code == 200  # this device stays signed in


def test_passwords_are_hashed(client):
    _join(_invite(client, "h@x.com", "viewer"))
    stored = q("SELECT password_hash FROM users WHERE email='h@x.com'")[0]["password_hash"]
    assert stored.startswith("scrypt$") and "a-strong-pass-123" not in stored
    from growth_api.app import auth
    assert auth.verify_password("a-strong-pass-123", stored) and not auth.verify_password("nope", stored)


def test_launch_kit_button(client):
    client.post("/launch/seed", headers=H)
    r = client.post("/admin/launch/kit", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/launch#kit"
    page = client.get("/admin/launch").text
    assert "Prove it before you deploy it" in page and "Regenerate copy kit" in page
    viewer = _join(_invite(client, "kv@x.com", "viewer"))
    assert viewer.post("/admin/launch/kit").status_code == 403
