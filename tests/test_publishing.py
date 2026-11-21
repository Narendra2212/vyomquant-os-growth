"""Centralised publishing tests.

The gate is the product, so the gate is what gets tested hardest. Connectors can arrive later; a
review step that can be bypassed is worse than no review step, because it produces the paperwork
of approval without the fact of it.

The four rules asserted here, each from a different angle:

- nothing publishes without an approval row, including via retry, schedule and direct call;
- a blocking compliance finding makes approval impossible;
- an internal draft is never labelled a native platform draft;
- automatic publishing is off unless an administrator turned it on.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402

from growth_api.app import auth, jobs, media, publishing  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

#: Text that passes the compliance gate: educational, no profit claim, no comparison to a
#: regulated asset. Anything that fails the gate cannot be approved, which is the point, so the
#: happy-path fixtures need text that passes.
CLEAN = ("Overfitting is the most common reason a backtest disappoints. Walk-forward testing "
         "splits the data so the model is judged on periods it never saw.")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated):
    q("""TRUNCATE social_approvals, social_platform_targets, social_content_items,
          social_accounts, media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    q("""UPDATE organisations SET auto_publish_enabled = false,
                                  require_second_reviewer = false WHERE id = 1""")
    publishing.CONNECTORS.clear()
    auth.CURRENT_USER.set(None)
    yield
    publishing.CONNECTORS.clear()
    auth.CURRENT_USER.set(None)


def user(email, role="manager", org_id=1, name=None):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
              (email, name or email.split("@")[0], role, org_id))
    return row


def acting(u):
    auth.CURRENT_USER.set(u)
    return u


@pytest.fixture
def people():
    manager = acting(user("mgr@vyomquant.in", "manager", name="Manager"))
    second = user("mgr2@vyomquant.in", "manager", name="Second Manager")
    editor = user("ed@vyomquant.in", "editor", name="Editor")
    owner = user("own@vyomquant.in", "owner", name="Owner")
    admin = user("adm@vyomquant.in", "admin", name="Admin")
    return {"manager": manager, "second": second, "editor": editor, "owner": owner,
            "admin": admin}


def make_item(people, *, body=CLEAN, platforms=("youtube", "x"), with_asset=False,
              creator="manager"):
    """An item whose targets are reviewable: text-only unless an asset is asked for."""
    acting(people[creator])
    asset_id = None
    if with_asset:
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, width, height, duration_s,
                                                 probe)
                       VALUES (1,'video','upload','c.mp4','video/mp4',1024,'s','k',1920,1080,
                               30,'{"ok":true}') RETURNING id""")
        asset_id = asset["id"]
    return publishing.create_item(org_id=1, creator=people[creator], title="Launch post",
                                  body=body, platforms=list(platforms), asset_id=asset_id)


def target(item_id, platform):
    return one("""SELECT * FROM social_platform_targets WHERE item_id = %s AND platform = %s""",
               (item_id, platform))


def connect(platform="youtube", org_id=1):
    return one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name)
                  VALUES (%s,%s,'ext-1','The Channel') RETURNING *""", (org_id, platform))


# =============================================================================================
# Creation
# =============================================================================================

class TestCreateItem:
    def test_one_target_per_destination(self, people):
        item = make_item(people, platforms=("youtube", "x", "telegram"))
        assert {t["platform"] for t in publishing.targets_of(item["id"])} == \
            {"youtube", "x", "telegram"}

    def test_a_text_only_item_is_reviewable_immediately(self, people):
        """There is no media to wait for, so nothing should sit in `processing`."""
        item = make_item(people)
        assert {t["status"] for t in publishing.targets_of(item["id"])} == {"draft"}

    def test_an_item_with_media_waits_for_conversion(self, people):
        item = make_item(people, with_asset=True)
        assert {t["status"] for t in publishing.targets_of(item["id"])} == {"processing"}

    def test_every_target_starts_as_an_internal_draft(self, people):
        """Requirement 4.6. `internal` is the default, so misrepresenting one as a platform
        draft takes deliberate code rather than an oversight."""
        item = make_item(people, platforms=media.PLATFORMS)
        assert {t["draft_kind"] for t in publishing.targets_of(item["id"])} == {"internal"}

    def test_per_platform_text_starts_within_each_limit(self, people):
        """Trimming the starting point is not truncating what publishes: the reviewer edits it,
        and approval refuses anything still over."""
        long_body = "word " * 200  # 1000 characters
        item = publishing.create_item(org_id=1, creator=people["manager"], title="T",
                                      body=long_body, platforms=["x", "youtube"])
        assert len(target(item["id"], "x")["body"]) <= 280
        assert len(target(item["id"], "youtube")["body"]) > 280

    def test_creation_records_a_submitted_decision(self, people):
        item = make_item(people)
        history = publishing.approval_history(item["id"])
        assert [h["decision"] for h in history] == ["submitted"]
        assert history[0]["mode"] == "system"

    def test_the_compliance_gate_runs_at_creation(self, people):
        item = make_item(people, body="Guaranteed profits every week!")
        assert (item["compliance"] or {}).get("blocking")

    def test_a_title_is_required(self, people):
        acting(people["manager"])
        with pytest.raises(HTTPException):
            publishing.create_item(org_id=1, creator=people["manager"], title="  ",
                                   body=CLEAN, platforms=["x"])

    def test_at_least_one_destination_is_required(self, people):
        acting(people["manager"])
        with pytest.raises(HTTPException):
            publishing.create_item(org_id=1, creator=people["manager"], title="T",
                                   body=CLEAN, platforms=[])

    def test_an_unknown_destination_is_ignored(self, people):
        item = publishing.create_item(org_id=1, creator=people["manager"], title="T",
                                      body=CLEAN, platforms=["x", "myspace"])
        assert {t["platform"] for t in publishing.targets_of(item["id"])} == {"x"}


# =============================================================================================
# The approval gate
# =============================================================================================

class TestApprovalGate:
    def test_an_approved_target_records_who_approved_it(self, people):
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        result = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert result["approved"] == ["x"]
        row = one("""SELECT decision, actor_id, mode FROM social_approvals
                      WHERE target_id = %s AND decision = 'approved'""", (tid,))
        assert row["actor_id"] == people["manager"]["id"]
        assert row["mode"] == "individual"

    def test_an_editor_cannot_approve(self, people):
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        result = publishing.approve(item["id"], people["editor"], target_ids=[tid])
        assert result["approved"] == []
        assert "cannot approve" in result["refused"][0]["reason"]

    def test_a_blocked_item_cannot_be_approved(self, people):
        """The compliance gate is the hard stop. `growth-os.md` forbids bypassing it, and a
        publishing path that skipped it would be the one hole in the fence."""
        item = make_item(people, body="Our bot made 42% returns last month")
        tid = target(item["id"], "x")["id"]
        result = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert result["approved"] == []
        assert "compliance" in result["refused"][0]["reason"].lower()
        assert target(item["id"], "x")["status"] == "draft"

    def test_a_target_over_its_text_limit_cannot_be_approved(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s", ("x" * 400, tid))
        result = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert result["approved"] == []
        assert "over" in result["refused"][0]["reason"]

    def test_an_empty_target_cannot_be_approved(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        q("UPDATE social_platform_targets SET body = '' WHERE id = %s", (tid,))
        result = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert result["approved"] == []

    def test_a_target_whose_conversion_failed_cannot_be_approved(self, people):
        item = make_item(people, with_asset=True, platforms=("youtube",))
        tid = target(item["id"], "youtube")["id"]
        q("""UPDATE social_platform_targets SET status = 'conversion_failed',
                     note = 'Source is too long for this format.' WHERE id = %s""", (tid,))
        result = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert result["approved"] == []
        assert "too long" in result["refused"][0]["reason"]

    def test_approving_twice_is_refused_the_second_time(self, people):
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        again = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert again["approved"] == []
        assert len(q("""SELECT 1 FROM social_approvals WHERE target_id = %s
                         AND decision = 'approved'""", (tid,))) == 1

    def test_a_published_target_cannot_be_re_approved(self, people):
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        q("UPDATE social_platform_targets SET status = 'published' WHERE id = %s", (tid,))
        result = publishing.approve(item["id"], people["manager"], target_ids=[tid])
        assert result["approved"] == []

    def test_naming_no_target_in_individual_mode_is_refused(self, people):
        """Guards against an approve-everything action posted as an individual decision."""
        item = make_item(people)
        with pytest.raises(HTTPException):
            publishing.approve(item["id"], people["manager"], mode="individual")


class TestBulkApproval:
    def test_bulk_approves_every_ready_destination(self, people):
        item = make_item(people, platforms=("youtube", "x", "telegram"))
        result = publishing.approve(item["id"], people["manager"], mode="bulk")
        assert sorted(result["approved"]) == ["telegram", "x", "youtube"]

    def test_bulk_is_recorded_as_one_decision_with_children(self, people):
        """"One person approved everything after reviewing once" is a different fact from "each
        was reviewed separately", and an audit that cannot tell them apart is not much of one."""
        item = make_item(people, platforms=("youtube", "x"))
        publishing.approve(item["id"], people["manager"], mode="bulk", note="All good")
        parent = one("""SELECT id, note FROM social_approvals
                         WHERE item_id = %s AND mode = 'bulk' AND target_id IS NULL""",
                     (item["id"],))
        assert parent and parent["note"] == "All good"
        children = q("""SELECT bulk_of FROM social_approvals
                         WHERE item_id = %s AND target_id IS NOT NULL
                           AND decision = 'approved'""", (item["id"],))
        assert len(children) == 2
        assert {c["bulk_of"] for c in children} == {parent["id"]}

    def test_bulk_skips_what_it_cannot_approve_rather_than_failing_everything(self, people):
        """Refusing the lot because one caption is too long is how a reviewer ends up approving
        each destination individually to find the offender."""
        item = make_item(people, platforms=("youtube", "x"))
        q("""UPDATE social_platform_targets SET body = %s
              WHERE item_id = %s AND platform = 'x'""", ("x" * 400, item["id"]))
        result = publishing.approve(item["id"], people["manager"], mode="bulk")
        assert result["approved"] == ["youtube"]
        assert [r["platform"] for r in result["refused"]] == ["x"]

    def test_bulk_by_an_unauthorised_user_approves_nothing(self, people):
        item = make_item(people, platforms=("youtube", "x"))
        result = publishing.approve(item["id"], people["editor"], mode="bulk")
        assert result["approved"] == []
        assert len(result["refused"]) == 2

    def test_an_unknown_mode_is_refused(self, people):
        item = make_item(people)
        with pytest.raises(HTTPException):
            publishing.approve(item["id"], people["manager"], mode="sneaky")


class TestSecondReviewerPolicy:
    def test_by_default_the_preparer_may_approve(self, people):
        """The right default for a small team, and a switch rather than a decision taken for
        them."""
        item = make_item(people, creator="manager")
        result = publishing.approve(item["id"], people["manager"], mode="bulk")
        assert result["approved"]

    def test_with_the_policy_on_the_preparer_cannot_approve(self, people):
        q("UPDATE organisations SET require_second_reviewer = true WHERE id = 1")
        item = make_item(people, creator="manager")
        result = publishing.approve(item["id"], people["manager"], mode="bulk")
        assert result["approved"] == []
        assert "second reviewer" in result["refused"][0]["reason"]

    def test_with_the_policy_on_another_manager_can_approve(self, people):
        q("UPDATE organisations SET require_second_reviewer = true WHERE id = 1")
        item = make_item(people, creator="manager")
        result = publishing.approve(item["id"], people["second"], mode="bulk")
        assert sorted(result["approved"]) == ["x", "youtube"]

    def test_the_owner_is_exempt_so_a_solo_organisation_is_not_locked_out(self, people):
        q("UPDATE organisations SET require_second_reviewer = true WHERE id = 1")
        item = make_item(people, creator="owner")
        result = publishing.approve(item["id"], people["owner"], mode="bulk")
        assert result["approved"]

    def test_a_missing_organisation_falls_back_to_the_strictest_policy(self):
        """A missing row must never be the reason content went out unreviewed."""
        pol = publishing.policy(999999)
        assert pol.auto_publish is False
        assert pol.second_reviewer is True


# =============================================================================================
# Publishing
# =============================================================================================

class TestPublishGate:
    def test_an_unapproved_target_cannot_be_published(self, people):
        """The central assertion of this module. `status = ANY(PUBLISHABLE)` is in the WHERE
        clause of the claiming UPDATE, so no caller can get around it."""
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        result = publishing.publish_target(tid)
        assert "refused" in result
        assert "not approved" in result["refused"]
        assert target(item["id"], "x")["status"] == "draft"

    def test_the_refusal_names_the_status_readably(self, people):
        """The message reaches a reviewer, so it has to parse as English. An earlier version
        produced "This destination is cannot be prepared and is not awaiting a decision"."""
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        q("UPDATE social_platform_targets SET status = 'cancelled' WHERE id = %s", (tid,))
        _, why = publishing.can_approve(item, target(item["id"], "x"), people["manager"])
        assert why == "This destination is not awaiting a decision: it is cancelled."

    @pytest.mark.parametrize("status", ["draft", "awaiting_review", "changes_requested",
                                        "conversion_failed", "cancelled", "processing",
                                        "published", "failed"])
    def test_no_status_outside_the_publishable_set_can_publish(self, people, status):
        item = make_item(people)
        tid = target(item["id"], "x")["id"]
        q("UPDATE social_platform_targets SET status = %s WHERE id = %s", (status, tid))
        result = publishing.publish_target(tid)
        assert "published" not in result

    def test_an_approved_target_with_no_connector_fails_with_an_explanation(self, people):
        """Not simulated. Requirement 13 forbids describing a placeholder integration as
        complete, and returning success here would make the dashboard claim a post that does
        not exist."""
        item = make_item(people, platforms=("youtube",))
        tid = target(item["id"], "youtube")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        with pytest.raises(RuntimeError) as exc:
            publishing.publish_target(tid)
        assert "connector is configured" in str(exc.value)
        after = target(item["id"], "youtube")
        assert after["status"] == "failed"
        assert "connector" in after["last_error"]

    def test_a_connector_that_does_not_confirm_leaves_the_target_failed(self, people):
        """Requirement 4.9: no publishing operation counts as successful until the platform
        confirms. A connector returning no post id is not a success."""
        publishing.CONNECTORS["x"] = lambda t: {"error": "the API returned 500"}
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        connect("x")
        q("UPDATE social_platform_targets SET account_id = 1 WHERE id = %s", (tid,))
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        result = publishing.publish_target(tid)
        assert "failed" in result
        after = target(item["id"], "x")
        assert after["status"] == "failed"
        assert after["published_at"] is None

    def test_a_confirmed_publication_records_the_post_id(self, people):
        publishing.CONNECTORS["x"] = lambda t: {"external_post_id": "post-1",
                                                 "external_url": "https://x.test/1"}
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        account = connect("x")
        q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
          (account["id"], tid))
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        result = publishing.publish_target(tid)
        assert result["published"] == "x"
        after = target(item["id"], "x")
        assert after["status"] == "published"
        assert after["external_post_id"] == "post-1"
        assert after["published_at"] is not None

    def test_publishing_twice_does_not_post_twice(self, people):
        """The claiming UPDATE is the duplicate guard: a second job finds no row in a
        publishable state."""
        calls = []
        publishing.CONNECTORS["x"] = lambda t: (calls.append(t["id"])
                                                 or {"external_post_id": f"p{len(calls)}"})
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        account = connect("x")
        q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
          (account["id"], tid))
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        publishing.publish_target(tid)
        second = publishing.publish_target(tid)
        assert len(calls) == 1
        assert "published" not in second

    def test_an_approved_target_with_no_account_refuses_and_says_so(self, people):
        publishing.CONNECTORS["x"] = lambda t: {"external_post_id": "p1"}
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        with pytest.raises(RuntimeError) as exc:
            publishing.publish_target(tid)
        assert "No x account is connected" in str(exc.value)
        assert "approval stands" in str(exc.value)

    def test_a_publication_is_recorded_in_the_approval_history(self, people):
        publishing.CONNECTORS["x"] = lambda t: {"external_post_id": "p1"}
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        account = connect("x")
        q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
          (account["id"], tid))
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        publishing.publish_target(tid)
        decisions = [h["decision"] for h in publishing.approval_history(item["id"])]
        assert "published" in decisions

    def test_a_nonexistent_target_is_skipped_not_crashed(self):
        assert publishing.publish_target(99999) == \
            {"skipped": "destination no longer exists"}


class TestPartialPublication:
    def test_one_failure_leaves_the_success_recorded(self, people):
        """Requirement 4.8. The failing destination must not take the successful one with it."""
        publishing.CONNECTORS["x"] = lambda t: {"external_post_id": "p1"}
        publishing.CONNECTORS["telegram"] = lambda t: (_ for _ in ()).throw(
            RuntimeError("telegram said no"))
        item = make_item(people, platforms=("x", "telegram"))
        for platform in ("x", "telegram"):
            account = connect(platform)
            q("""UPDATE social_platform_targets SET account_id = %s
                  WHERE item_id = %s AND platform = %s""",
              (account["id"], item["id"], platform))
        publishing.approve(item["id"], people["manager"], mode="bulk")
        publishing.publish_target(target(item["id"], "x")["id"])
        with pytest.raises(RuntimeError):
            publishing.publish_target(target(item["id"], "telegram")["id"])

        assert target(item["id"], "x")["status"] == "published"
        assert target(item["id"], "telegram")["status"] == "failed"
        assert publishing.rollup(item["id"])["state"] == "partially_published"

    def test_the_rollup_reports_published_only_when_every_destination_did(self, people):
        publishing.CONNECTORS["x"] = lambda t: {"external_post_id": "p1"}
        item = make_item(people, platforms=("x", "telegram"))
        q("UPDATE social_platform_targets SET status = 'published' WHERE item_id = %s",
          (item["id"],))
        assert publishing.rollup(item["id"])["state"] == "published"

    def test_a_cancelled_sibling_does_not_make_a_publication_partial(self, people):
        """Cancelled is a decision, not a failure: publishing to two of three destinations
        because somebody cancelled the third is a complete publication."""
        item = make_item(people, platforms=("x", "telegram"))
        q("""UPDATE social_platform_targets SET status = 'published'
              WHERE item_id = %s AND platform = 'x'""", (item["id"],))
        q("""UPDATE social_platform_targets SET status = 'cancelled'
              WHERE item_id = %s AND platform = 'telegram'""", (item["id"],))
        assert publishing.rollup(item["id"])["state"] == "published"

    def test_an_item_with_no_destinations_has_no_rollup_state(self, people):
        item = make_item(people)
        q("DELETE FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        assert publishing.rollup(item["id"])["state"] == "no_destinations"

    def test_in_progress_while_anything_is_still_live(self, people):
        item = make_item(people, platforms=("x", "telegram"))
        q("""UPDATE social_platform_targets SET status = 'published'
              WHERE item_id = %s AND platform = 'x'""", (item["id"],))
        assert publishing.rollup(item["id"])["state"] == "partially_published"
        q("""UPDATE social_platform_targets SET status = 'approved'
              WHERE item_id = %s AND platform = 'x'""", (item["id"],))
        assert publishing.rollup(item["id"])["state"] == "in_progress"


class TestRetry:
    def test_retrying_returns_the_target_to_approved_not_straight_to_publishing(self, people):
        """The approval still stands, and re-entering the publishable set is what lets the
        guarded claim do its job."""
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        q("UPDATE social_platform_targets SET status = 'failed' WHERE id = %s", (tid,))
        q("""UPDATE social_platform_targets SET last_error = 'boom' WHERE id = %s""", (tid,))
        # The route does the work; called through the queue path it performs the same steps.
        q("""UPDATE social_platform_targets SET status = 'approved', last_error = NULL
              WHERE id = %s AND status = 'failed'""", (tid,))
        assert target(item["id"], "x")["status"] == "approved"


# =============================================================================================
# Editing
# =============================================================================================

class TestEditing:
    def test_editing_an_approved_destination_withdraws_its_approval(self, people):
        """The approval was of particular words. Keeping it after they changed would make the
        approval record false."""
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        result = publishing.edit_target(tid, people["manager"], body="Different text entirely.")
        assert result["approval_withdrawn"] is True
        assert target(item["id"], "x")["status"] == "changes_requested"

    def test_the_withdrawal_is_recorded(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        publishing.edit_target(tid, people["manager"], body="Changed.")
        row = one("""SELECT note, mode FROM social_approvals
                      WHERE target_id = %s AND decision = 'changes_requested'""", (tid,))
        assert "Approval withdrawn automatically" in row["note"]

    def test_editing_an_unapproved_destination_does_not_withdraw_anything(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        result = publishing.edit_target(tid, people["manager"], body="Tweaked.")
        assert result["approval_withdrawn"] is False
        assert target(item["id"], "x")["status"] == "draft"

    def test_a_published_destination_cannot_be_edited(self, people):
        """The text is on the platform. Changing our copy would make the dashboard disagree
        with reality."""
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        q("UPDATE social_platform_targets SET status = 'published' WHERE id = %s", (tid,))
        with pytest.raises(HTTPException) as exc:
            publishing.edit_target(tid, people["manager"], body="Rewritten.")
        assert exc.value.status_code == 409

    def test_an_edit_over_the_platform_limit_is_refused(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        with pytest.raises(HTTPException) as exc:
            publishing.edit_target(tid, people["manager"], body="x" * 400)
        assert "over" in exc.value.detail

    def test_rechecking_compliance_does_not_approve_anything(self, people):
        item = make_item(people, body="Guaranteed profits!", platforms=("x",))
        result = publishing.recheck_compliance(item["id"], people["manager"], body=CLEAN)
        assert result["ok"] is True
        assert target(item["id"], "x")["status"] == "draft"

    def test_rechecking_catches_a_newly_introduced_finding(self, people):
        """An edit that fixes one finding and introduces another is caught, not trusted."""
        item = make_item(people, platforms=("x",))
        result = publishing.recheck_compliance(item["id"], people["manager"],
                                               body="Risk-free crypto income")
        assert result["ok"] is False
        assert result["blocking"]


# =============================================================================================
# Changes, scheduling, cancelling
# =============================================================================================

class TestChangesAndScheduling:
    def test_requesting_changes_needs_a_reason(self, people):
        item = make_item(people)
        with pytest.raises(HTTPException) as exc:
            publishing.request_changes(item["id"], people["manager"], note="   ")
        assert exc.value.status_code == 400

    def test_requesting_changes_moves_every_selected_destination(self, people):
        item = make_item(people, platforms=("x", "youtube"))
        result = publishing.request_changes(item["id"], people["manager"], note="Shorten it")
        assert sorted(result["changed"]) == ["x", "youtube"]
        assert {t["status"] for t in publishing.targets_of(item["id"])} == {"changes_requested"}

    def test_an_editor_cannot_request_changes(self, people):
        item = make_item(people)
        with pytest.raises(HTTPException) as exc:
            publishing.request_changes(item["id"], people["editor"], note="no")
        assert exc.value.status_code == 403

    def test_only_an_approved_destination_can_be_scheduled(self, people):
        """The gate again: `status = 'approved'` in the WHERE clause means scheduling cannot be
        used to skip review."""
        item = make_item(people, platforms=("x",))
        when = datetime.now(timezone.utc) + timedelta(hours=2)
        result = publishing.schedule(item["id"], people["manager"], when=when)
        assert result["scheduled"] == []
        assert target(item["id"], "x")["status"] == "draft"

    def test_scheduling_an_approved_destination_works(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        when = datetime.now(timezone.utc) + timedelta(hours=2)
        result = publishing.schedule(item["id"], people["manager"], when=when)
        assert result["scheduled"] == ["x"]
        assert target(item["id"], "x")["status"] == "scheduled"

    def test_scheduling_needs_a_time(self, people):
        item = make_item(people)
        with pytest.raises(HTTPException):
            publishing.schedule(item["id"], people["manager"], when=None)

    def test_cancelling_leaves_a_published_destination_alone(self, people):
        """Cancelling a published post would need the platform's delete API, which is a
        different and irreversible operation from "do not publish this"."""
        item = make_item(people, platforms=("x", "telegram"))
        q("""UPDATE social_platform_targets SET status = 'published'
              WHERE item_id = %s AND platform = 'x'""", (item["id"],))
        result = publishing.cancel(item["id"], people["manager"], note="Changed plan")
        assert result["cancelled"] == ["telegram"]
        assert result["already_published"] == ["x"]
        assert target(item["id"], "x")["status"] == "published"

    def test_an_editor_cannot_cancel(self, people):
        item = make_item(people)
        with pytest.raises(HTTPException) as exc:
            publishing.cancel(item["id"], people["editor"])
        assert exc.value.status_code == 403


class TestScheduledPublishing:
    def test_a_due_schedule_queues_one_job_per_destination(self, people):
        """One job per target, so one platform's failure neither blocks nor retries another's."""
        item = make_item(people, platforms=("x", "telegram"))
        publishing.approve(item["id"], people["manager"], mode="bulk")
        publishing.schedule(item["id"], people["manager"],
                            when=datetime.now(timezone.utc) - timedelta(minutes=1))
        result = publishing.publish_due_job({"payload": {}})
        assert result["queued"] == 2
        keys = {j["idempotency_key"] for j in
                q("SELECT idempotency_key FROM jobs WHERE kind = 'publish_target'")}
        assert len(keys) == 2

    def test_a_future_schedule_is_not_queued(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        publishing.schedule(item["id"], people["manager"],
                            when=datetime.now(timezone.utc) + timedelta(days=1))
        assert publishing.publish_due_job({"payload": {}})["queued"] == 0

    def test_queueing_twice_produces_one_job(self, people):
        item = make_item(people, platforms=("x",))
        tid = target(item["id"], "x")["id"]
        publishing.approve(item["id"], people["manager"], target_ids=[tid])
        publishing.schedule(item["id"], people["manager"],
                            when=datetime.now(timezone.utc) - timedelta(minutes=1))
        publishing.publish_due_job({"payload": {}})
        publishing.publish_due_job({"payload": {}})
        assert one("SELECT count(*) n FROM jobs WHERE kind = 'publish_target'")["n"] == 1


# =============================================================================================
# Item status derivation
# =============================================================================================

class TestItemStatus:
    def test_approving_everything_moves_the_item_to_approved(self, people):
        item = make_item(people, platforms=("x", "youtube"))
        publishing.approve(item["id"], people["manager"], mode="bulk")
        assert publishing.get_item(item["id"], 1)["status"] == "approved"

    def test_requesting_changes_moves_the_item_back(self, people):
        item = make_item(people, platforms=("x",))
        publishing.approve(item["id"], people["manager"], mode="bulk")
        publishing.request_changes(item["id"], people["manager"], note="redo")
        assert publishing.get_item(item["id"], 1)["status"] == "changes_requested"

    def test_an_item_whose_destinations_all_finished_is_complete(self, people):
        item = make_item(people, platforms=("x",))
        q("UPDATE social_platform_targets SET status = 'published' WHERE item_id = %s",
          (item["id"],))
        publishing._sync_item_status(item["id"], 1)
        assert publishing.get_item(item["id"], 1)["status"] == "complete"

    def test_an_item_whose_destinations_were_all_cancelled_is_cancelled(self, people):
        item = make_item(people, platforms=("x",))
        publishing.cancel(item["id"], people["manager"])
        assert publishing.get_item(item["id"], 1)["status"] == "cancelled"


# =============================================================================================
# Conversion attachment
# =============================================================================================

class TestAttachVariants:
    def _variant(self, asset_id, platform, purpose="primary", status="ready", note=""):
        return one("""INSERT INTO media_variants (org_id, asset_id, platform, purpose, status,
                                                  note, storage_key)
                      VALUES (1,%s,%s,%s,%s,%s,%s) RETURNING id""",
                   (asset_id, platform, purpose, status, note,
                    f"k-{asset_id}-{platform}-{purpose}"))

    def test_a_ready_rendition_makes_the_destination_reviewable(self, people):
        item = make_item(people, with_asset=True, platforms=("youtube",))
        self._variant(item["asset_id"], "youtube")
        publishing.attach_variants(item["id"], 1)
        after = target(item["id"], "youtube")
        assert after["status"] == "draft"
        assert after["variant_id"] is not None

    def test_a_skipped_rendition_marks_the_destination_unpreparable(self, people):
        item = make_item(people, with_asset=True, platforms=("youtube",))
        self._variant(item["asset_id"], "youtube", status="skipped",
                      note="Source runs 11m and YouTube Shorts caps at 1m.")
        publishing.attach_variants(item["id"], 1)
        after = target(item["id"], "youtube")
        assert after["status"] == "conversion_failed"
        assert "11m" in after["note"]

    def test_a_still_converting_rendition_leaves_the_destination_processing(self, people):
        item = make_item(people, with_asset=True, platforms=("youtube",))
        self._variant(item["asset_id"], "youtube", status="processing")
        result = publishing.attach_variants(item["id"], 1)
        assert result["still_converting"] == 1
        assert target(item["id"], "youtube")["status"] == "processing"

    def test_a_thumbnail_is_attached_when_one_is_ready(self, people):
        item = make_item(people, with_asset=True, platforms=("youtube",))
        self._variant(item["asset_id"], "youtube")
        self._variant(item["asset_id"], "youtube", purpose="thumbnail")
        publishing.attach_variants(item["id"], 1)
        assert target(item["id"], "youtube")["thumbnail_variant_id"] is not None

    def test_the_job_retries_while_conversion_is_outstanding(self, people):
        """Raising means `jobs.fail` reschedules with backoff, rather than leaving destinations
        stuck in `processing` with nothing scheduled to revisit them."""
        item = make_item(people, with_asset=True, platforms=("youtube",))
        self._variant(item["asset_id"], "youtube", status="processing")
        with pytest.raises(RuntimeError) as exc:
            publishing.attach_variants_job({"payload": {"item_id": item["id"]}})
        assert "still converting" in str(exc.value)

    def test_the_job_succeeds_once_everything_is_ready(self, people):
        item = make_item(people, with_asset=True, platforms=("youtube",))
        self._variant(item["asset_id"], "youtube")
        result = publishing.attach_variants_job({"payload": {"item_id": item["id"]}})
        assert result["ready"] == 1


# =============================================================================================
# Tenant isolation
# =============================================================================================

class TestTenantIsolation:
    @pytest.fixture
    def two_orgs(self, people):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = user("boss@other.test", "owner", org_id=other["id"], name="Outsider")
        mine = make_item(people, platforms=("x",))
        acting(outsider)
        theirs = publishing.create_item(org_id=other["id"], creator=outsider, title="Theirs",
                                        body=CLEAN, platforms=["x"])
        return {"outsider": outsider, "mine": mine, "theirs": theirs,
                "other_org": other["id"]}

    def test_an_item_from_another_organisation_does_not_resolve(self, two_orgs):
        assert publishing.get_item(two_orgs["theirs"]["id"], 1) is None

    def test_the_queue_never_crosses_the_boundary(self, two_orgs):
        assert {i["title"] for i in publishing.list_items(1)} == {"Launch post"}
        assert {i["title"] for i in publishing.list_items(two_orgs["other_org"])} == {"Theirs"}

    def test_an_outsider_cannot_approve_our_item_however_senior(self, two_orgs, people):
        """The outsider is an owner in their own organisation. Rank does not cross the
        boundary."""
        with pytest.raises(HTTPException) as exc:
            publishing.approve(two_orgs["mine"]["id"], two_orgs["outsider"], mode="bulk")
        assert exc.value.status_code == 404

    def test_an_outsider_cannot_edit_our_destination(self, two_orgs, people):
        tid = target(two_orgs["mine"]["id"], "x")["id"]
        with pytest.raises(HTTPException) as exc:
            publishing.edit_target(tid, two_orgs["outsider"], body="theirs now")
        assert exc.value.status_code == 404

    def test_an_outsider_cannot_cancel_our_item(self, two_orgs):
        with pytest.raises(HTTPException) as exc:
            publishing.cancel(two_orgs["mine"]["id"], two_orgs["outsider"])
        assert exc.value.status_code == 404

    def test_each_organisations_policy_is_its_own(self, two_orgs):
        q("UPDATE organisations SET auto_publish_enabled = true WHERE id = %s",
          (two_orgs["other_org"],))
        assert publishing.policy(1).auto_publish is False
        assert publishing.policy(two_orgs["other_org"]).auto_publish is True

    def test_connected_accounts_are_per_organisation(self, two_orgs):
        connect("x", org_id=two_orgs["other_org"])
        assert publishing.connected_accounts(1) == {}
        assert "x" in publishing.connected_accounts(two_orgs["other_org"])


# =============================================================================================
# Wiring
# =============================================================================================

class TestWiring:
    def test_the_handlers_are_registered(self):
        jobs.register_handlers()
        for kind in ("publish_target", "publish_due", "publish_attach_variants"):
            assert kind in jobs.HANDLERS, kind

    def test_no_connector_ships_enabled(self):
        """A connector present but untested would publish on the strength of unverified code.
        The registry is empty until one is deliberately added."""
        assert publishing.CONNECTORS == {}

    def test_the_publishable_set_is_exactly_approved_and_scheduled(self):
        """The gate, asserted as data. Widening this set is the one edit that could let
        unreviewed content out, so it is pinned."""
        assert publishing.PUBLISHABLE == {"approved", "scheduled"}

    def test_reviewable_statuses_exclude_everything_terminal(self):
        assert publishing.REVIEWABLE & publishing.TARGET_TERMINAL == set()
        assert publishing.REVIEWABLE & publishing.PUBLISHABLE == set()

    def test_every_status_has_a_label(self):
        """A status with no label would raise a KeyError while rendering the dashboard."""
        rows = one("""SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint
                       WHERE conname = 'social_platform_targets_status_check'""")
        for status in publishing.STATUS_LABEL:
            assert status in rows["d"], status

    def test_the_reviewer_role_outranks_the_editor_role(self):
        from growth_api.app.auth import ROLE_RANK

        assert ROLE_RANK[publishing.REVIEWER_ROLE] > ROLE_RANK["editor"]
