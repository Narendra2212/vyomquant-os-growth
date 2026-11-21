"""Task management tests.

Organised by the question each group answers rather than by function, because the interesting
failures are relational: a transition that the wrong person can make, a revocation that erases
evidence, a deadline warning that arrives ninety-six times, a task reachable from another
tenant.

The transition rules are tested through `check_transition` directly as well as through
`transition`. The direct tests cover the whole matrix cheaply; the indirect ones prove the
handler actually consults it rather than reimplementing the rule.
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

from growth_api.app import auth, notify, tasks  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated):
    q("""TRUNCATE tasks, task_assignees, task_updates, task_status_history, task_attachments,
          task_dependencies, task_deadline_alerts, notifications, notification_preferences,
          jobs, audit_log, users RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    auth.CURRENT_USER.set(None)
    yield
    auth.CURRENT_USER.set(None)


def user(email, role="editor", org_id=1, name=None):
    """A user row shaped like `auth.session_user` returns, including org_id."""
    return one("""INSERT INTO users (email, name, role, org_id, password_hash)
                  VALUES (%s,%s,%s,%s,'x')
                  RETURNING id, email, name, role, org_id""",
               (email, name or email.split("@")[0], role, org_id))


def acting(u):
    """Set the audit context, which `auth.audit` reads from a contextvar.

    The routes do this through `require_role`; the unit tests call the functions directly, so
    the contextvar has to be set or every `audit()` call writes a NULL user and the audit tests
    assert nothing.
    """
    auth.CURRENT_USER.set(u)
    return u


@pytest.fixture
def team():
    manager = acting(user("mgr@vyomquant.in", "manager", name="Manager"))
    member = user("dev@vyomquant.in", "editor", name="Dev")
    other = user("dev2@vyomquant.in", "editor", name="Dev Two")
    owner = user("owner@vyomquant.in", "owner", name="Owner")
    viewer = user("view@vyomquant.in", "viewer", name="Viewer")
    return {"manager": manager, "member": member, "other": other, "owner": owner,
            "viewer": viewer}


def make(team, **kw):
    acting(team["manager"])
    kw.setdefault("title", "Write the launch post")
    kw.setdefault("assignee_ids", [team["member"]["id"]])
    return tasks.create_task(org_id=1, creator=team["manager"], **kw)


def advance(task_id, team, path):
    """Walk a task through a list of (actor, status, reason) steps."""
    task = None
    for actor, status, reason in path:
        acting(team[actor])
        task = tasks.transition(task_id, status, team[actor], reason)
    return task


# =============================================================================================
# Creation and assignment
# =============================================================================================

class TestCreate:
    def test_a_created_task_is_assigned_and_awaiting_acceptance(self, team):
        task = make(team)
        assert task["status"] == "awaiting_acceptance"
        assert tasks.live_assignee_ids(task["id"]) == {team["member"]["id"]}

    def test_creating_without_assigning_leaves_a_draft(self, team):
        task = make(team, assignee_ids=[], assign_now=False)
        assert task["status"] == "draft"
        assert tasks.live_assignee_ids(task["id"]) == set()

    def test_assign_now_false_keeps_a_draft_even_with_assignees(self, team):
        task = make(team, assign_now=False)
        assert task["status"] == "draft"
        assert tasks.live_assignee_ids(task["id"]) == {team["member"]["id"]}

    def test_a_task_can_have_several_assignees(self, team):
        task = make(team, assignee_ids=[team["member"]["id"], team["other"]["id"]])
        assert tasks.live_assignee_ids(task["id"]) == {team["member"]["id"],
                                                       team["other"]["id"]}

    def test_creation_records_history_and_an_opening_timeline_entry(self, team):
        task = make(team)
        history = tasks.status_history(task["id"])
        assert [(h["from_status"], h["to_status"]) for h in history] == \
            [(None, "awaiting_acceptance")]
        assert [u["kind"] for u in tasks.task_timeline(task["id"])] == ["system"]

    def test_creation_writes_an_audit_record(self, team):
        make(team)
        row = one("SELECT action, user_id FROM audit_log WHERE action = 'task_created'")
        assert row and row["user_id"] == team["manager"]["id"]

    def test_every_field_is_stored(self, team):
        due = datetime.now(timezone.utc) + timedelta(days=3)
        task = make(team, description="D", instructions="I", deliverables="V",
                    priority="critical", category="Marketing", estimate_hours=6.5, due_at=due,
                    link_kind="draft", link_id="17")
        assert (task["description"], task["instructions"], task["deliverables"]) == ("D", "I", "V")
        assert task["priority"] == "critical"
        assert task["category"] == "Marketing"
        assert float(task["estimate_hours"]) == 6.5
        assert (task["link_kind"], task["link_id"]) == ("draft", "17")

    def test_a_blank_title_is_refused(self, team):
        with pytest.raises(HTTPException) as exc:
            make(team, title="   ")
        assert exc.value.status_code == 400

    def test_an_unknown_priority_is_refused(self, team):
        with pytest.raises(HTTPException):
            make(team, priority="urgent")

    def test_an_assignee_from_another_organisation_is_dropped(self, team):
        """The tenant boundary for assignment. Dropped silently: an error naming the id would
        confirm that a user with that id exists."""
        other_org = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = user("x@other.test", "editor", org_id=other_org["id"])
        task = make(team, assignee_ids=[team["member"]["id"], outsider["id"]])
        assert tasks.live_assignee_ids(task["id"]) == {team["member"]["id"]}

    def test_a_deactivated_user_cannot_be_assigned(self, team):
        q("UPDATE users SET active = false WHERE id = %s", (team["other"]["id"],))
        task = make(team, assignee_ids=[team["member"]["id"], team["other"]["id"]])
        assert tasks.live_assignee_ids(task["id"]) == {team["member"]["id"]}

    def test_assignment_notifies_the_assignee_and_not_the_creator(self, team):
        task = make(team)
        rows = q("SELECT user_id, kind FROM notifications WHERE kind = 'task_assigned'")
        assert [r["user_id"] for r in rows] == [team["member"]["id"]]
        assert task["created_by"] == team["manager"]["id"]


# =============================================================================================
# The transition matrix
# =============================================================================================

class TestTransitionRules:
    def test_the_matrix_only_names_known_statuses(self):
        """A typo in a status name would create a transition nobody can reach and a target the
        CHECK constraint would reject at write time."""
        for from_status, moves in tasks.TRANSITIONS.items():
            assert from_status in tasks.STATUSES, from_status
            for to_status, move in moves.items():
                assert to_status in tasks.STATUSES, to_status
                assert move.to == to_status, (from_status, to_status)
                assert move.actor in (tasks.ACTOR_ASSIGNEE, tasks.ACTOR_MANAGER)

    def test_every_status_has_an_entry(self):
        """A status missing from the table would raise a KeyError on the detail page rather than
        rendering as a task with no available actions."""
        missing = [s for s in tasks.STATUSES if s not in tasks.TRANSITIONS]
        assert missing == [], missing

    def test_the_terminal_statuses_are_exactly_the_ones_with_no_way_out(self):
        """TERMINAL is used by the deadline sweep and the dashboards, so it has to agree with
        the matrix rather than be a second opinion about it."""
        dead_ends = {s for s in tasks.STATUSES if not tasks.TRANSITIONS.get(s)}
        assert dead_ends == {"approved", "cancelled"}
        # rejected and revoked are terminal for reporting -- no work is happening -- but
        # reassignable, which is why TERMINAL is the larger set and this is asserted, not
        # assumed.
        assert dead_ends < tasks.TERMINAL
        assert tasks.TERMINAL - dead_ends == {"rejected", "revoked"}

    def test_active_and_terminal_do_not_overlap(self):
        assert tasks.ACTIVE & tasks.TERMINAL == set()

    def test_every_status_is_active_terminal_or_draft(self):
        assert tasks.ACTIVE | tasks.TERMINAL | {"draft"} == set(tasks.STATUSES)

    def test_an_illegal_pair_is_refused_with_the_available_options(self, team):
        """The refusal says what *is* possible, so the message is actionable rather than a
        bare no."""
        task = make(team)
        ok, why = tasks.check_transition(task, "approved", team["manager"])
        assert not ok
        assert "cannot become approved" in why
        assert "Available:" in why
        for offered in ("Accepted", "Rejected", "Revoked", "Cancelled"):
            assert offered in why, offered

    def test_an_unknown_target_is_refused(self, team):
        task = make(team)
        ok, why = tasks.check_transition(task, "teleported", team["manager"])
        assert not ok


class TestWhoMayAct:
    def test_only_an_assignee_can_accept(self, team):
        task = make(team)
        ok, why = tasks.check_transition(task, "accepted", team["other"])
        assert not ok and "assigned to" in why
        assert tasks.check_transition(task, "accepted", team["member"])[0]

    def test_a_manager_cannot_accept_on_the_assignees_behalf(self, team):
        """Acceptance is the assignee's own act -- that is the whole point of the workflow. A
        manager who could accept for them has an acceptance that means nothing."""
        task = make(team)
        ok, _ = tasks.check_transition(task, "accepted", team["manager"])
        assert not ok

    def test_a_member_cannot_revoke(self, team):
        task = make(team)
        ok, why = tasks.check_transition(task, "revoked", team["member"], "because")
        assert not ok and "cannot revoke" in why.lower()

    def test_a_member_cannot_approve_their_own_submission(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        fresh = tasks.get_task(task["id"], 1)
        ok, why = tasks.check_transition(fresh, "approved", team["member"])
        assert not ok and "role" in why.lower()

    def test_a_manager_cannot_approve_work_they_are_assigned(self, team):
        """Self-review refusal. Review exists to be a second pair of eyes; a manager who did
        the work and approved it has had none."""
        acting(team["manager"])
        task = tasks.create_task(org_id=1, creator=team["manager"], title="Mine",
                                 assignee_ids=[team["manager"]["id"]])
        advance(task["id"], team, [("manager", "accepted", ""), ("manager", "in_progress", ""),
                                    ("manager", "submitted_for_review", "")])
        fresh = tasks.get_task(task["id"], 1)
        ok, why = tasks.check_transition(fresh, "approved", team["manager"])
        assert not ok and "submitted this work" in why

    def test_the_owner_may_approve_their_own_submission(self, team):
        """The brief grants the platform owner recovery authority, and a one-person
        organisation would otherwise have no way to close a task at all."""
        acting(team["owner"])
        task = tasks.create_task(org_id=1, creator=team["owner"], title="Solo",
                                 assignee_ids=[team["owner"]["id"]])
        advance(task["id"], team, [("owner", "accepted", ""), ("owner", "in_progress", ""),
                                    ("owner", "submitted_for_review", "")])
        fresh = tasks.get_task(task["id"], 1)
        assert tasks.check_transition(fresh, "approved", team["owner"])[0]

    def test_a_viewer_can_act_on_a_task_assigned_to_them(self, team):
        """Role rank governs manager actions; assignment governs the assignee's own. A viewer
        with an assignment must be able to accept it or the workflow has a hole."""
        task = make(team, assignee_ids=[team["viewer"]["id"]])
        assert tasks.check_transition(task, "accepted", team["viewer"])[0]

    def test_a_removed_assignee_can_no_longer_act(self, team):
        task = make(team, assignee_ids=[team["member"]["id"], team["other"]["id"]])
        acting(team["manager"])
        tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        fresh = tasks.get_task(task["id"], 1)
        assert not tasks.check_transition(fresh, "accepted", team["member"])[0]
        assert tasks.check_transition(fresh, "accepted", team["other"])[0]

    def test_available_transitions_never_offers_a_refused_action(self, team):
        """The property that keeps a button from appearing for something the handler refuses."""
        task = make(team)
        for actor in ("manager", "member", "other", "viewer", "owner"):
            for move in tasks.available_transitions(task, team[actor]):
                ok, why = tasks.check_transition(
                    task, move.to, team[actor],
                    reason="given" if move.requires_reason else "")
                assert ok, (actor, move.to, why)


class TestReasonRequirement:
    @pytest.mark.parametrize("from_status,to_status,actor", [
        ("awaiting_acceptance", "rejected", "member"),
        ("awaiting_acceptance", "revoked", "manager"),
        ("in_progress", "blocked", "member"),
        ("submitted_for_review", "changes_requested", "manager"),
    ])
    def test_a_reason_bearing_transition_is_refused_without_one(self, team, from_status,
                                                                 to_status, actor):
        """"The user must provide a reason" as an enforced precondition, not a form hint."""
        task = make(team)
        q("UPDATE tasks SET status = %s WHERE id = %s", (from_status, task["id"]))
        fresh = tasks.get_task(task["id"], 1)
        ok, why = tasks.check_transition(fresh, to_status, team[actor], reason="   ")
        assert not ok and "reason" in why.lower()
        assert tasks.check_transition(fresh, to_status, team[actor], reason="because")[0]


# =============================================================================================
# The lifecycle, end to end
# =============================================================================================

class TestLifecycle:
    def test_the_happy_path_from_assignment_to_approval(self, team):
        task = make(team, due_at=datetime.now(timezone.utc) + timedelta(days=2))
        acting(team["member"])
        assert tasks.transition(task["id"], "accepted", team["member"])["status"] == "accepted"
        assert tasks.transition(task["id"], "in_progress", team["member"])["status"] == "in_progress"
        tasks.add_update(task["id"], team["member"], kind="progress", body="Half done",
                         progress_pct=50)
        submitted = tasks.transition(task["id"], "submitted_for_review", team["member"])
        assert submitted["status"] == "submitted_for_review"
        assert submitted["submitted_at"] is not None

        acting(team["manager"])
        tasks.add_update(task["id"], team["manager"], kind="admin_feedback", body="Good work")
        approved = tasks.transition(task["id"], "approved", team["manager"])
        assert approved["status"] == "approved"
        assert approved["decided_by"] == team["manager"]["id"]
        assert approved["progress_pct"] == 100, "approval completes the task"
        assert approved["closed_at"] is not None

    def test_acceptance_stamps_the_assignees_own_row(self, team):
        task = make(team)
        acting(team["member"])
        tasks.transition(task["id"], "accepted", team["member"])
        row = one("SELECT accepted_at, declined_at FROM task_assignees WHERE task_id = %s",
                  (task["id"],))
        assert row["accepted_at"] is not None and row["declined_at"] is None

    def test_declining_records_the_reason_on_the_task_and_the_assignee(self, team):
        task = make(team)
        acting(team["member"])
        updated = tasks.transition(task["id"], "rejected", team["member"], "No capacity")
        assert updated["status"] == "rejected"
        assert updated["decline_reason"] == "No capacity"
        row = one("SELECT declined_at, decline_reason FROM task_assignees WHERE task_id = %s",
                  (task["id"],))
        assert row["declined_at"] is not None and row["decline_reason"] == "No capacity"

    def test_changes_requested_goes_back_to_in_progress(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        acting(team["manager"])
        tasks.transition(task["id"], "changes_requested", team["manager"], "Add the numbers")
        acting(team["member"])
        resumed = tasks.transition(task["id"], "in_progress", team["member"])
        assert resumed["status"] == "in_progress"
        assert resumed["review_note"] == "Add the numbers"

    def test_a_blocked_task_can_resume(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "blocked", "waiting on design")])
        acting(team["member"])
        assert tasks.transition(task["id"], "in_progress", team["member"])["status"] == "in_progress"

    def test_an_approved_task_cannot_be_reopened(self, team):
        """Reopening would make "approved" mean "approved for now", and the question "was this
        signed off" would stop having an answer."""
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        acting(team["manager"])
        tasks.transition(task["id"], "approved", team["manager"])
        fresh = tasks.get_task(task["id"], 1)
        assert tasks.available_transitions(fresh, team["owner"]) == []

    def test_a_concurrent_second_decision_is_rejected_not_applied_twice(self, team):
        """Two managers approving the same submission: the guarded UPDATE means the second
        changes no row and is told so, rather than writing a second history entry."""
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        stale = tasks.get_task(task["id"], 1)
        acting(team["manager"])
        tasks.transition(task["id"], "approved", team["manager"])
        # The second caller holds the pre-approval row, exactly as a second browser tab would.
        acting(team["owner"])
        with pytest.raises(HTTPException) as exc:
            tasks.transition(stale["id"], "approved", team["owner"])
        assert exc.value.status_code in (403, 409)
        assert len([h for h in tasks.status_history(task["id"])
                    if h["to_status"] == "approved"]) == 1

    def test_every_transition_appears_in_the_history_and_the_timeline(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", "")])
        history = [(h["from_status"], h["to_status"]) for h in tasks.status_history(task["id"])]
        assert history == [(None, "awaiting_acceptance"),
                           ("awaiting_acceptance", "accepted"),
                           ("accepted", "in_progress")]
        statuses = [u for u in tasks.task_timeline(task["id"]) if u["kind"] == "status"]
        assert [(u["from_status"], u["to_status"]) for u in statuses] == history[1:]

    def test_every_transition_writes_an_audit_record(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", "")])
        assert one("SELECT 1 FROM audit_log WHERE action = 'task_accepted'")


# =============================================================================================
# Progress updates and attachments
# =============================================================================================

class TestUpdates:
    def test_a_progress_update_moves_the_task_percentage(self, team):
        task = make(team)
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="progress", body="40%",
                         progress_pct=40)
        assert tasks.get_task(task["id"], 1)["progress_pct"] == 40

    def test_history_is_never_overwritten(self, team):
        """The append-only property. Three progress updates leave three rows, each keeping the
        percentage it reported, while the task column holds only the latest."""
        task = make(team)
        acting(team["member"])
        for pct in (10, 50, 90):
            tasks.add_update(task["id"], team["member"], kind="progress", body=f"at {pct}",
                             progress_pct=pct)
        rows = [u for u in tasks.task_timeline(task["id"]) if u["kind"] == "progress"]
        assert [r["progress_pct"] for r in rows] == [10, 50, 90]
        assert tasks.get_task(task["id"], 1)["progress_pct"] == 90

    def test_an_update_carries_its_author_and_timestamp(self, team):
        task = make(team)
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="note", body="Note")
        row = [u for u in tasks.task_timeline(task["id"]) if u["kind"] == "note"][0]
        assert row["who"] == "Dev" and row["at"]

    def test_a_stranger_cannot_post_an_update(self, team):
        task = make(team)
        acting(team["other"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_update(task["id"], team["other"], kind="note", body="hello")
        assert exc.value.status_code == 403

    def test_a_manager_can_post_on_any_task(self, team):
        task = make(team)
        acting(team["manager"])
        assert tasks.add_update(task["id"], team["manager"], kind="note", body="Checking in")

    def test_only_a_manager_can_leave_review_feedback(self, team):
        task = make(team)
        acting(team["member"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_update(task["id"], team["member"], kind="admin_feedback", body="ok")
        assert exc.value.status_code == 403

    def test_an_update_kind_that_is_not_postable_is_refused(self, team):
        """'status' and 'system' rows are written by the transition path only. Accepting them
        here would let someone forge a status change in the timeline without one happening."""
        task = make(team)
        acting(team["member"])
        for kind in ("status", "system", "nonsense"):
            with pytest.raises(HTTPException):
                tasks.add_update(task["id"], team["member"], kind=kind, body="x")

    def test_an_empty_update_is_refused(self, team):
        task = make(team)
        acting(team["member"])
        with pytest.raises(HTTPException):
            tasks.add_update(task["id"], team["member"], kind="note", body="   ")

    @pytest.mark.parametrize("pct", [-1, 101, 1000])
    def test_an_out_of_range_percentage_is_refused(self, team, pct):
        task = make(team)
        acting(team["member"])
        with pytest.raises(HTTPException):
            tasks.add_update(task["id"], team["member"], kind="progress", body="x",
                             progress_pct=pct)

    def test_a_clarification_does_not_change_the_status(self, team):
        """"Request clarification" is a question, not a state change: the assignee still holds
        the task and is still working."""
        task = make(team)
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="clarification",
                         body="Which audience?")
        assert tasks.get_task(task["id"], 1)["status"] == "awaiting_acceptance"

    def test_an_update_notifies_the_other_side(self, team):
        task = make(team)
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="progress", body="going well",
                         progress_pct=20)
        recipients = {r["user_id"] for r in
                      q("SELECT user_id FROM notifications WHERE kind = 'task_progress'")}
        assert team["manager"]["id"] in recipients
        assert team["member"]["id"] not in recipients, "no self-notification"

    def test_a_mention_reaches_someone_otherwise_uninvolved(self, team):
        task = make(team)
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="note",
                         body="@dev2 can you look at this?")
        rows = q("SELECT user_id FROM notifications WHERE kind = 'task_mention'")
        assert [r["user_id"] for r in rows] == [team["other"]["id"]]


class TestAttachments:
    def _upload(self, name="evidence.png", data=None):
        import io

        from fastapi import UploadFile

        payload = data if data is not None else b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        return UploadFile(filename=name, file=io.BytesIO(payload))

    def test_an_attachment_is_stored_and_linked_to_its_update(self, team, tmp_path,
                                                               monkeypatch):
        from growth_api.app import storage

        monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
        task = make(team)
        acting(team["member"])
        update = tasks.add_update(task["id"], team["member"], kind="progress",
                                  body="Here is the draft", progress_pct=60,
                                  upload=self._upload())
        row = one("SELECT * FROM task_attachments WHERE update_id = %s", (update["id"],))
        assert row["filename"] == "evidence.png"
        assert row["mime"] == "image/png"
        assert row["org_id"] == 1
        assert row["uploaded_by"] == team["member"]["id"]
        assert storage.exists(row["storage_key"])

    def test_an_attachment_appears_in_the_timeline(self, team, tmp_path, monkeypatch):
        from growth_api.app import storage

        monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
        task = make(team)
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="note", body="see attached",
                         upload=self._upload("report.pdf", b"%PDF-1.7\n" + b"x" * 64))
        row = [u for u in tasks.task_timeline(task["id"]) if u["kind"] == "note"][0]
        assert [f["filename"] for f in row["files"]] == ["report.pdf"]

    def test_a_disallowed_file_type_is_refused_and_nothing_is_recorded(self, team, tmp_path,
                                                                       monkeypatch):
        from growth_api.app import storage

        monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
        task = make(team)
        acting(team["member"])
        with pytest.raises(storage.StorageError):
            tasks.add_update(task["id"], team["member"], kind="note", body="x",
                             upload=self._upload("payload.exe", b"MZ\x90\x00"))
        assert one("SELECT count(*) n FROM task_attachments")["n"] == 0
        assert one("SELECT count(*) n FROM task_updates WHERE kind = 'note'")["n"] == 0


# =============================================================================================
# Administrative control
# =============================================================================================

class TestRevocation:
    def test_revoking_keeps_every_note_attachment_and_transition(self, team, tmp_path,
                                                                  monkeypatch):
        """The requirement is explicit: revoking must not erase history, notes or attachments.
        Implemented as an absence of delete statements, asserted here as a count."""
        from growth_api.app import storage

        monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", "")])
        acting(team["member"])
        tasks.add_update(task["id"], team["member"], kind="progress", body="work done",
                         progress_pct=70,
                         upload=self._png())
        before_updates = len(tasks.task_timeline(task["id"]))
        before_history = len(tasks.status_history(task["id"]))
        attachment = one("SELECT storage_key FROM task_attachments")

        acting(team["manager"])
        revoked = tasks.transition(task["id"], "revoked", team["manager"], "Priorities changed")
        assert revoked["status"] == "revoked"
        assert len(tasks.task_timeline(task["id"])) == before_updates + 1
        assert len(tasks.status_history(task["id"])) == before_history + 1
        assert one("SELECT count(*) n FROM task_attachments")["n"] == 1
        assert storage.exists(attachment["storage_key"])
        assert tasks.get_task(task["id"], 1)["progress_pct"] == 70, "progress is not reset"

    def _png(self):
        import io

        from fastapi import UploadFile

        return UploadFile(filename="e.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64))

    def test_the_revocation_reason_is_recorded(self, team):
        task = make(team)
        acting(team["manager"])
        tasks.transition(task["id"], "revoked", team["manager"], "Deprioritised")
        row = [h for h in tasks.status_history(task["id"]) if h["to_status"] == "revoked"][0]
        assert row["reason"] == "Deprioritised"
        assert row["who"] == "Manager"

    def test_a_revoked_task_can_be_reassigned(self, team):
        task = make(team)
        acting(team["manager"])
        tasks.transition(task["id"], "revoked", team["manager"], "Changed my mind")
        updated = tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        assert updated["status"] == "awaiting_acceptance"
        assert tasks.live_assignee_ids(task["id"]) == {team["other"]["id"]}


class TestReassignment:
    def test_the_previous_holder_is_kept_as_history(self, team):
        task = make(team)
        acting(team["manager"])
        tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        rows = tasks.task_assignees(task["id"])
        assert {r["name"] for r in rows} == {"Dev", "Dev Two"}
        removed = [r for r in rows if r["removed_at"] is not None]
        assert [r["name"] for r in removed] == ["Dev"]

    def test_the_new_assignee_is_notified_and_must_accept(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", "")])
        acting(team["manager"])
        tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        assert q("SELECT 1 FROM notifications WHERE kind = 'task_assigned' AND user_id = %s",
                 (team["other"]["id"],))
        row = one("SELECT accepted_at FROM task_assignees WHERE task_id = %s AND user_id = %s",
                  (task["id"], team["other"]["id"]))
        assert row["accepted_at"] is None

    def test_re_adding_a_removed_person_clears_their_stale_acceptance(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", "")])
        acting(team["manager"])
        tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        tasks.set_assignees(task["id"], team["manager"], [team["member"]["id"]])
        row = one("""SELECT accepted_at, removed_at FROM task_assignees
                      WHERE task_id = %s AND user_id = %s""",
                  (task["id"], team["member"]["id"]))
        assert row["removed_at"] is None
        assert row["accepted_at"] is None, "they are asked to accept again"

    def test_reassignment_does_not_resurrect_an_approved_task(self, team):
        task = make(team)
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        acting(team["manager"])
        tasks.transition(task["id"], "approved", team["manager"])
        updated = tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        assert updated["status"] == "approved"

    def test_a_member_cannot_reassign(self, team):
        task = make(team)
        acting(team["member"])
        with pytest.raises(HTTPException) as exc:
            tasks.set_assignees(task["id"], team["member"], [team["other"]["id"]])
        assert exc.value.status_code == 403

    def test_reassigning_to_nobody_is_refused(self, team):
        task = make(team)
        acting(team["manager"])
        with pytest.raises(HTTPException):
            tasks.set_assignees(task["id"], team["manager"], [])

    def test_reassignment_is_audited(self, team):
        task = make(team)
        acting(team["manager"])
        tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        assert one("SELECT 1 FROM audit_log WHERE action = 'task_reassigned'")


class TestRescheduleAndPriority:
    def test_rescheduling_moves_the_deadline_and_tells_the_assignee(self, team):
        task = make(team, due_at=datetime.now(timezone.utc) + timedelta(days=1))
        new_due = datetime.now(timezone.utc) + timedelta(days=9)
        acting(team["manager"])
        updated = tasks.reschedule(task["id"], team["manager"], due_at=new_due, reason="Slipped")
        assert abs((updated["due_at"] - new_due).total_seconds()) < 2
        assert q("SELECT 1 FROM notifications WHERE kind = 'task_rescheduled' AND user_id = %s",
                 (team["member"]["id"],))

    def test_a_member_cannot_reschedule_or_reprioritise(self, team):
        task = make(team)
        acting(team["member"])
        with pytest.raises(HTTPException):
            tasks.reschedule(task["id"], team["member"], due_at=datetime.now(timezone.utc))
        with pytest.raises(HTTPException):
            tasks.set_priority(task["id"], team["member"], "critical")

    def test_priority_change_is_recorded_in_the_timeline(self, team):
        task = make(team)
        acting(team["manager"])
        tasks.set_priority(task["id"], team["manager"], "critical", reason="Launch moved")
        assert tasks.get_task(task["id"], 1)["priority"] == "critical"
        bodies = [u["body"] for u in tasks.task_timeline(task["id"])]
        assert any("Medium to Critical" in b for b in bodies), bodies

    def test_an_unknown_priority_is_refused(self, team):
        task = make(team)
        acting(team["manager"])
        with pytest.raises(HTTPException):
            tasks.set_priority(task["id"], team["manager"], "later")


# =============================================================================================
# Dependencies
# =============================================================================================

class TestDependencies:
    def test_a_dependency_is_recorded_in_both_directions(self, team):
        first, second = make(team, title="Design"), make(team, title="Build")
        acting(team["manager"])
        tasks.add_dependency(second["id"], first["id"], team["manager"])
        assert [d["id"] for d in dependencies_of(second["id"])["blocked_by"]] == [first["id"]]
        assert [d["id"] for d in dependencies_of(first["id"])["blocks"]] == [second["id"]]

    def test_self_dependency_is_refused(self, team):
        task = make(team)
        acting(team["manager"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_dependency(task["id"], task["id"], team["manager"])
        assert "itself" in exc.value.detail

    def test_a_direct_cycle_is_refused(self, team):
        a, b = make(team, title="A"), make(team, title="B")
        acting(team["manager"])
        tasks.add_dependency(b["id"], a["id"], team["manager"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_dependency(a["id"], b["id"], team["manager"])
        assert "circular" in exc.value.detail

    def test_a_long_cycle_is_refused(self, team):
        """A CHECK constraint sees one row, so the graph is walked before the insert."""
        a, b, c = make(team, title="A"), make(team, title="B"), make(team, title="C")
        acting(team["manager"])
        tasks.add_dependency(b["id"], a["id"], team["manager"])
        tasks.add_dependency(c["id"], b["id"], team["manager"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_dependency(a["id"], c["id"], team["manager"])
        assert "circular" in exc.value.detail

    def test_a_diamond_is_allowed(self, team):
        """Two tasks depending on the same prerequisite is not a cycle, and a reachability
        check that used UNION ALL without care would loop on it."""
        base = make(team, title="Base")
        left, right = make(team, title="Left"), make(team, title="Right")
        top = make(team, title="Top")
        acting(team["manager"])
        tasks.add_dependency(left["id"], base["id"], team["manager"])
        tasks.add_dependency(right["id"], base["id"], team["manager"])
        tasks.add_dependency(top["id"], left["id"], team["manager"])
        tasks.add_dependency(top["id"], right["id"], team["manager"])
        assert len(dependencies_of(top["id"])["blocked_by"]) == 2

    def test_unmet_dependencies_are_the_unapproved_ones(self, team):
        first, second = make(team, title="First"), make(team, title="Second")
        acting(team["manager"])
        tasks.add_dependency(second["id"], first["id"], team["manager"])
        assert [d["id"] for d in tasks.unmet_dependencies(second["id"])] == [first["id"]]
        advance(first["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                     ("member", "submitted_for_review", "")])
        acting(team["manager"])
        tasks.transition(first["id"], "approved", team["manager"])
        assert tasks.unmet_dependencies(second["id"]) == []

    def test_a_cancelled_dependency_is_still_unmet(self, team):
        """A prerequisite that was abandoned is not satisfied, and treating it as satisfied
        would let work start on a foundation nobody built."""
        first, second = make(team, title="First"), make(team, title="Second")
        acting(team["manager"])
        tasks.add_dependency(second["id"], first["id"], team["manager"])
        tasks.transition(first["id"], "cancelled", team["manager"])
        assert [d["id"] for d in tasks.unmet_dependencies(second["id"])] == [first["id"]]

    def test_a_member_cannot_change_dependencies(self, team):
        a, b = make(team, title="A"), make(team, title="B")
        acting(team["member"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_dependency(b["id"], a["id"], team["member"])
        assert exc.value.status_code == 403


def dependencies_of(task_id):
    return tasks.dependencies(task_id)


# =============================================================================================
# Deadlines
# =============================================================================================

class TestOverdue:
    def test_a_passed_deadline_on_active_work_is_overdue(self, team):
        task = make(team, due_at=datetime.now(timezone.utc) - timedelta(hours=1))
        assert tasks.is_overdue(tasks.get_task(task["id"], 1))

    def test_a_closed_task_is_never_overdue(self, team):
        """The reason overdue is derived rather than stored: an approved task with a passed
        deadline is finished, not late."""
        task = make(team, due_at=datetime.now(timezone.utc) - timedelta(days=5))
        advance(task["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        acting(team["manager"])
        tasks.transition(task["id"], "approved", team["manager"])
        assert not tasks.is_overdue(tasks.get_task(task["id"], 1))

    def test_a_task_with_no_deadline_is_never_overdue(self, team):
        task = make(team, due_at=None)
        assert not tasks.is_overdue(tasks.get_task(task["id"], 1))

    def test_the_python_and_sql_definitions_agree(self, team):
        """One rule in two languages is a real risk, so the two are checked against the same
        rows rather than trusted to stay in step."""
        now = datetime.now(timezone.utc)
        make(team, title="late", due_at=now - timedelta(hours=2))
        make(team, title="soon", due_at=now + timedelta(hours=2))
        make(team, title="none", due_at=None)
        closed = make(team, title="done", due_at=now - timedelta(days=1))
        advance(closed["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                      ("member", "submitted_for_review", "")])
        acting(team["manager"])
        tasks.transition(closed["id"], "approved", team["manager"])

        from_sql = {r["id"] for r in tasks.list_tasks(1, overdue_only=True)}
        from_python = {t["id"] for t in q("SELECT * FROM tasks WHERE org_id = 1")
                       if tasks.is_overdue(t)}
        assert from_sql == from_python


class TestDeadlineSweep:
    def _due_in(self, team, hours, title="T"):
        return make(team, title=title,
                    due_at=datetime.now(timezone.utc) + timedelta(hours=hours))

    @pytest.mark.parametrize("hours,threshold", [
        (40, "48h"), (20, "24h"), (3, "6h"), (-0.5, "due"),
    ])
    def test_each_threshold_fires_for_its_own_window(self, team, hours, threshold):
        self._due_in(team, hours)
        result = tasks.deadline_sweep()
        assert result["notified"][threshold] == 1, result
        assert result["total"] == 1, "exactly one threshold fires per task per sweep"

    def test_a_deeply_overdue_task_fires_the_overdue_threshold(self, team):
        self._due_in(team, -48)
        result = tasks.deadline_sweep()
        assert result["notified"]["overdue"] == 1
        assert result["total"] == 1

    def test_a_second_sweep_sends_nothing_new(self, team):
        """The property the whole design turns on: the sweep runs every quarter hour and the
        24-hour warning is due for a quarter of a day."""
        self._due_in(team, 20)
        assert tasks.deadline_sweep()["total"] == 1
        for _ in range(5):
            assert tasks.deadline_sweep()["total"] == 0
        assert one("SELECT count(*) n FROM notifications WHERE kind LIKE 'task_deadline%%'")["n"] == 1

    def test_the_warning_reaches_the_assignee(self, team):
        task = self._due_in(team, 20)
        tasks.deadline_sweep()
        rows = q("SELECT user_id, kind, link FROM notifications WHERE kind LIKE 'task_deadline%%'")
        assert [r["user_id"] for r in rows] == [team["member"]["id"]]
        assert rows[0]["link"] == f"/admin/tasks/{task['id']}"

    def test_overdue_escalates_to_managers_and_the_creator(self, team):
        """The requirement's "notify authorized managers about overdue work". Escalation happens
        on the overdue threshold only -- escalating a 48-hour warning would train everyone to
        ignore the channel."""
        self._due_in(team, -30)
        tasks.deadline_sweep()
        recipients = {r["user_id"] for r in
                      q("SELECT user_id FROM notifications WHERE kind = 'task_deadline_overdue'")}
        assert team["member"]["id"] in recipients
        assert team["manager"]["id"] in recipients
        assert team["owner"]["id"] in recipients, "owner outranks manager, so is in the set"
        assert team["viewer"]["id"] not in recipients

    def test_an_earlier_warning_does_not_suppress_a_later_one(self, team):
        task = self._due_in(team, 40)
        assert tasks.deadline_sweep()["notified"]["48h"] == 1
        q("UPDATE tasks SET due_at = now() + interval '3 hours' WHERE id = %s", (task["id"],))
        # The deadline did not move, the clock did: same due_at, tighter window. The 6h
        # threshold has its own alert row, so it fires.
        result = tasks.deadline_sweep()
        assert result["notified"]["6h"] == 1

    def test_rescheduling_re_arms_every_threshold(self, team):
        """`task_deadline_alerts` is keyed on the deadline as well as the threshold, so a
        postponed task warns again. A key of (task, threshold) alone would mean a task warned at
        24 hours and then moved by a week never warns again."""
        task = self._due_in(team, 20)
        assert tasks.deadline_sweep()["notified"]["24h"] == 1
        acting(team["manager"])
        tasks.reschedule(task["id"], team["manager"],
                         due_at=datetime.now(timezone.utc) + timedelta(hours=23))
        assert tasks.deadline_sweep()["notified"]["24h"] == 1
        assert one("SELECT count(*) n FROM task_deadline_alerts")["n"] == 2

    def test_a_closed_task_is_not_warned_about(self, team):
        task = self._due_in(team, 20)
        acting(team["manager"])
        tasks.transition(task["id"], "cancelled", team["manager"])
        assert tasks.deadline_sweep()["total"] == 0

    def test_a_draft_is_not_warned_about(self, team):
        """A draft has not been assigned, so there is nobody to warn."""
        make(team, assign_now=False, due_at=datetime.now(timezone.utc) + timedelta(hours=3))
        assert tasks.deadline_sweep()["total"] == 0

    def test_a_task_with_no_deadline_is_not_warned_about(self, team):
        make(team, due_at=None)
        assert tasks.deadline_sweep()["total"] == 0

    def test_the_sweep_runs_as_a_job(self, team):
        from growth_api.app import jobs

        self._due_in(team, 20)
        jobs.register_handlers()
        jobs.enqueue("task_deadline_sweep", {})
        assert jobs.run_one(jobs.claim(1)[0]) == "done"
        assert one("SELECT result FROM jobs")["result"]["total"] == 1

    def test_a_notification_preference_suppresses_the_warning(self, team):
        """Respecting user notification preferences, as the requirement asks."""
        notify.set_preference(team["member"]["id"], "task", in_app=False, email=False)
        self._due_in(team, 20)
        tasks.deadline_sweep()
        assert one("SELECT count(*) n FROM notifications")["n"] == 0


# =============================================================================================
# Tenant isolation
# =============================================================================================

class TestTenantIsolation:
    @pytest.fixture
    def two_orgs(self, team):
        other = one("INSERT INTO organisations (name, slug) VALUES ('Other','other') RETURNING id")
        outsider = user("boss@other.test", "owner", org_id=other["id"], name="Outsider")
        acting(team["manager"])
        mine = make(team, title="Our secret launch plan")
        acting(outsider)
        theirs = tasks.create_task(org_id=other["id"], creator=outsider, title="Their plan",
                                   assignee_ids=[outsider["id"]])
        return {"outsider": outsider, "mine": mine, "theirs": theirs, "other_org": other["id"]}

    def test_a_task_from_another_organisation_does_not_resolve(self, two_orgs):
        assert tasks.get_task(two_orgs["theirs"]["id"], 1) is None
        assert tasks.get_task(two_orgs["mine"]["id"], two_orgs["other_org"]) is None

    def test_a_listing_never_crosses_the_boundary(self, two_orgs):
        titles = {t["title"] for t in tasks.list_tasks(1)}
        assert titles == {"Our secret launch plan"}
        other = {t["title"] for t in tasks.list_tasks(two_orgs["other_org"])}
        assert other == {"Their plan"}

    def test_an_outsider_cannot_transition_our_task_however_senior(self, two_orgs, team):
        """The outsider is an owner in their own organisation, which is the highest rank there
        is. Rank does not cross the boundary."""
        mine = tasks.get_task(two_orgs["mine"]["id"], 1)
        ok, why = tasks.check_transition(mine, "cancelled", two_orgs["outsider"])
        assert not ok
        assert why == "No such task.", "the refusal must not confirm the task exists"

    def test_an_outsider_cannot_post_an_update_on_our_task(self, two_orgs):
        acting(two_orgs["outsider"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_update(two_orgs["mine"]["id"], two_orgs["outsider"], kind="note", body="x")
        assert exc.value.status_code == 404

    def test_an_outsider_cannot_reassign_our_task(self, two_orgs, team):
        acting(two_orgs["outsider"])
        with pytest.raises(HTTPException) as exc:
            tasks.set_assignees(two_orgs["mine"]["id"], two_orgs["outsider"],
                                [two_orgs["outsider"]["id"]])
        assert exc.value.status_code == 404

    def test_an_outsider_cannot_reschedule_our_task(self, two_orgs):
        acting(two_orgs["outsider"])
        with pytest.raises(HTTPException) as exc:
            tasks.reschedule(two_orgs["mine"]["id"], two_orgs["outsider"],
                             due_at=datetime.now(timezone.utc))
        assert exc.value.status_code == 404

    def test_a_dependency_cannot_span_organisations(self, two_orgs, team):
        acting(team["manager"])
        with pytest.raises(HTTPException) as exc:
            tasks.add_dependency(two_orgs["mine"]["id"], two_orgs["theirs"]["id"],
                                 team["manager"])
        assert exc.value.status_code == 404

    def test_the_summary_counts_only_our_organisation(self, two_orgs, team):
        assert tasks.summary(1, team["manager"]["id"])["open_total"] == 1

    def test_workload_lists_only_our_people(self, two_orgs):
        names = {w["name"] for w in tasks.workload(1)}
        assert "Outsider" not in names

    def test_the_deadline_sweep_notifies_within_each_organisation(self, two_orgs, team):
        acting(team["manager"])
        tasks.reschedule(two_orgs["mine"]["id"], team["manager"],
                         due_at=datetime.now(timezone.utc) + timedelta(hours=20))
        tasks.deadline_sweep()
        rows = q("""SELECT n.org_id, n.user_id FROM notifications n
                     WHERE n.kind LIKE 'task_deadline%%'""")
        assert {r["org_id"] for r in rows} == {1}
        assert two_orgs["outsider"]["id"] not in {r["user_id"] for r in rows}


# =============================================================================================
# Listing, filtering, sorting
# =============================================================================================

class TestListing:
    def test_a_multi_assignee_task_appears_once_in_one_persons_list(self, team):
        """EXISTS rather than a JOIN: a JOIN would return the task once per assignee, and
        DISTINCT would then fight the ORDER BY."""
        make(team, assignee_ids=[team["member"]["id"], team["other"]["id"]])
        rows = tasks.list_tasks(1, assignee_id=team["member"]["id"])
        assert len(rows) == 1

    def test_a_removed_assignee_no_longer_sees_the_task(self, team):
        task = make(team)
        acting(team["manager"])
        tasks.set_assignees(task["id"], team["manager"], [team["other"]["id"]])
        assert tasks.list_tasks(1, assignee_id=team["member"]["id"]) == []
        assert len(tasks.list_tasks(1, assignee_id=team["other"]["id"])) == 1

    def test_open_only_excludes_the_terminal_statuses(self, team):
        keep = make(team, title="Open")
        gone = make(team, title="Gone")
        acting(team["manager"])
        tasks.transition(gone["id"], "cancelled", team["manager"])
        titles = {t["title"] for t in tasks.list_tasks(1, open_only=True)}
        assert titles == {"Open"}
        assert keep["id"]

    def test_search_matches_the_title_and_the_description(self, team):
        make(team, title="Quarterly report", description="nothing special")
        make(team, title="Something else", description="mentions quarterly inside")
        assert len(tasks.list_tasks(1, search="quarterly")) == 2
        assert len(tasks.list_tasks(1, search="Quarterly report")) == 1

    @pytest.mark.parametrize("needle", ["%", "_", "%%", "\\"])
    def test_search_treats_like_syntax_as_a_literal(self, team, needle):
        """A `%` or `_` typed into the search box must be searched for, not interpreted.

        Never a safety problem -- the needle is a bound parameter either way -- but a bare `%`
        otherwise matches every task, which is a confusing answer to a reasonable query.
        """
        make(team, title="Plain")
        assert tasks.list_tasks(1, search=needle) == []

    def test_search_finds_a_literal_percent_when_one_is_present(self, team):
        make(team, title="Hit 80% of target")
        assert len(tasks.list_tasks(1, search="80%")) == 1

    def test_search_underscore_does_not_match_any_single_character(self, team):
        make(team, title="abc")
        assert tasks.list_tasks(1, search="a_c") == []
        make(team, title="a_c literal")
        assert len(tasks.list_tasks(1, search="a_c")) == 1

    def test_priority_sort_is_by_rank_not_alphabet(self, team):
        """Alphabetically 'critical' precedes 'low' by luck and 'high' precedes 'medium'
        wrongly, so the rank is an explicit CASE."""
        for priority in ("low", "critical", "medium", "high"):
            make(team, title=priority, priority=priority)
        order = [t["priority"] for t in tasks.list_tasks(1, sort="priority")]
        assert order == ["critical", "high", "medium", "low"]

    def test_an_unknown_sort_falls_back_rather_than_reaching_the_sql(self, team):
        """ORDER BY cannot be a bound parameter, so the whitelist is what stands between a
        query-string value and the SQL text."""
        make(team)
        assert len(tasks.list_tasks(1, sort="id; DROP TABLE tasks")) == 1
        assert one("SELECT count(*) n FROM tasks")["n"] == 1

    def test_pagination_does_not_repeat_or_skip(self, team):
        for i in range(7):
            make(team, title=f"T{i}")
        first = tasks.list_tasks(1, sort="created", limit=3, offset=0)
        second = tasks.list_tasks(1, sort="created", limit=3, offset=3)
        third = tasks.list_tasks(1, sort="created", limit=3, offset=6)
        ids = [t["id"] for t in first + second + third]
        assert len(ids) == 7 and len(set(ids)) == 7

    def test_the_limit_is_bounded(self, team):
        make(team)
        assert len(tasks.list_tasks(1, limit=100000)) == 1  # does not raise

    def test_status_and_priority_filters_compose(self, team):
        make(team, title="a", priority="critical")
        make(team, title="b", priority="low")
        rows = tasks.list_tasks(1, status="awaiting_acceptance", priority="critical")
        assert [t["title"] for t in rows] == ["a"]

    def test_the_listing_reports_assignee_names_and_overdue(self, team):
        make(team, due_at=datetime.now(timezone.utc) - timedelta(hours=1))
        row = tasks.list_tasks(1)[0]
        assert row["assignee_names"] == "Dev"
        assert row["overdue"] is True


class TestWorkload:
    def test_someone_with_nothing_assigned_still_appears(self, team):
        """A LEFT JOIN from users, so an even distribution and an idle team do not look the
        same."""
        make(team)
        rows = {w["name"]: w for w in tasks.workload(1)}
        assert rows["Dev"]["open_tasks"] == 1
        assert rows["Dev Two"]["open_tasks"] == 0

    def test_overdue_and_review_counts_are_separate(self, team):
        late = make(team, title="late", due_at=datetime.now(timezone.utc) - timedelta(days=1))
        advance(late["id"], team, [("member", "accepted", ""), ("member", "in_progress", ""),
                                    ("member", "submitted_for_review", "")])
        row = {w["name"]: w for w in tasks.workload(1)}["Dev"]
        assert row["overdue_tasks"] == 1 and row["in_review"] == 1
