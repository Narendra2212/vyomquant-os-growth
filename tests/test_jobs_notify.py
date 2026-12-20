"""Job queue and notification tests. These need a live PostgreSQL.

Both modules are infrastructure that three other modules depend on, so the properties asserted
here are the ones whose failure would be silent: a retry that duplicates work, a notification
that arrives twice, a preference that is ignored, a dead worker that strands a job forever.
"""
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import jobs, notify  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    # Migration 043 seeds enabled crypto news sources for organisation 1, so the
    # `crypto_news.jobs.sweep` producer in `jobs._SWEEPS` would enqueue its six jobs into every
    # tick measured here, and `crypto_news_ingest` would fetch live publisher feeds from a test
    # run. This module tests queue mechanics -- what a tick reports, how a lease is reaped -- so
    # the producer stays off, the same way the autopilot suite gates AUTOPILOT_ENABLED.
    # `crypto_news` reads the flag from the environment on each call, and
    # tests/test_crypto_news_integration.py covers the sweep itself.
    monkeypatch.setenv("CRYPTO_NEWS_ENABLED", "false")
    q("TRUNCATE jobs, notifications, notification_preferences, users RESTART IDENTITY CASCADE")
    # Organisation 1 is seeded by the migration and must survive; anything a test created must
    # not, or a second run collides on organisations_slug_key. DELETE rather than TRUNCATE for
    # that reason -- TRUNCATE would take the seeded row with it and every org_id default would
    # then violate its foreign key.
    q("DELETE FROM organisations WHERE id > 1")
    yield
    jobs.HANDLERS.pop("test_kind", None)
    jobs.HANDLERS.pop("test_boom", None)


def make_user(email="a@vyomquant.in", role="member_placeholder", org_id=1):
    role = "editor" if role == "member_placeholder" else role
    return one("""INSERT INTO users (email, name, role, org_id, password_hash)
                  VALUES (%s, %s, %s, %s, 'x') RETURNING *""",
               (email, email.split("@")[0], role, org_id))


# ---------------- the queue ----------------

class TestEnqueue:
    def test_a_job_is_queued_and_due_immediately_by_default(self):
        job = jobs.enqueue("test_kind", {"a": 1})
        assert job["status"] == "queued"
        assert job["attempts"] == 0
        assert jobs.claim(10)[0]["id"] == job["id"]

    def test_an_idempotency_key_makes_a_second_enqueue_return_the_first_row(self):
        """The duplicate-work guard. Two requests asking for the same work must produce one job,
        or a retried publish becomes two posts."""
        first = jobs.enqueue("test_kind", {"n": 1}, idempotency_key="same")
        second = jobs.enqueue("test_kind", {"n": 2}, idempotency_key="same")
        assert first["id"] == second["id"]
        assert second["payload"] == {"n": 1}, "the second call must not overwrite the payload"
        assert one("SELECT count(*) n FROM jobs")["n"] == 1

    def test_jobs_without_a_key_do_not_collide_on_null(self):
        """The unique index is partial for this reason: most jobs carry no key."""
        jobs.enqueue("test_kind", {})
        jobs.enqueue("test_kind", {})
        assert one("SELECT count(*) n FROM jobs")["n"] == 2

    def test_a_future_job_is_not_claimed(self):
        jobs.enqueue("test_kind", {}, run_after_seconds=3600)
        assert jobs.claim(10) == []


class TestClaim:
    def test_claiming_marks_running_and_increments_attempts_at_claim_time(self):
        """Incremented on claim, not on failure, so a job that kills its worker still runs out
        of attempts instead of being retried forever."""
        jobs.enqueue("test_kind", {})
        claimed = jobs.claim(1)[0]
        assert claimed["status"] == "running"
        assert claimed["attempts"] == 1
        assert claimed["locked_by"] and claimed["locked_at"]

    def test_a_claimed_job_is_not_claimed_again(self):
        jobs.enqueue("test_kind", {})
        assert len(jobs.claim(10)) == 1
        assert jobs.claim(10) == []

    def test_claim_respects_the_limit(self):
        for _ in range(5):
            jobs.enqueue("test_kind", {})
        assert len(jobs.claim(2)) == 2
        assert len(jobs.claim(10)) == 3

    def test_claim_order_is_by_due_time(self):
        late = jobs.enqueue("test_kind", {"which": "late"}, run_after_seconds=2)
        early = jobs.enqueue("test_kind", {"which": "early"})
        q("UPDATE jobs SET run_after = now() WHERE id = %s", (late["id"],))
        q("UPDATE jobs SET run_after = now() - interval '1 minute' WHERE id = %s", (early["id"],))
        assert [j["id"] for j in jobs.claim(10)] == [early["id"], late["id"]]


class TestRunOne:
    def test_a_successful_handler_marks_the_job_done_and_stores_its_result(self):
        jobs.HANDLERS["test_kind"] = lambda job: {"echo": job["payload"]["x"]}
        jobs.enqueue("test_kind", {"x": 7})
        assert jobs.run_one(jobs.claim(1)[0]) == "done"
        row = one("SELECT status, result, last_error FROM jobs")
        assert row["status"] == "done"
        assert row["result"] == {"echo": 7}
        assert row["last_error"] is None

    def test_a_failing_handler_requeues_with_backoff_and_records_the_error(self):
        def boom(job):
            raise ValueError("nope")

        jobs.HANDLERS["test_boom"] = boom
        jobs.enqueue("test_boom", {}, max_attempts=3)
        assert jobs.run_one(jobs.claim(1)[0]) == "queued"
        row = one("SELECT status, attempts, last_error, run_after > now() AS deferred FROM jobs")
        assert row["status"] == "queued"
        assert row["attempts"] == 1
        assert "ValueError: nope" in row["last_error"]
        assert row["deferred"], "a retry must be deferred, not immediately re-claimable"

    def test_a_job_that_exhausts_its_attempts_fails_rather_than_looping(self):
        def boom(job):
            raise ValueError("nope")

        jobs.HANDLERS["test_boom"] = boom
        jobs.enqueue("test_boom", {}, max_attempts=2)
        jobs.run_one(jobs.claim(1)[0])
        q("UPDATE jobs SET run_after = now()")
        assert jobs.run_one(jobs.claim(1)[0]) == "failed"
        assert one("SELECT status FROM jobs")["status"] == "failed"

    def test_an_unregistered_kind_fails_loudly_rather_than_being_skipped(self):
        """A skip would leave the row running forever and the work silently undone."""
        jobs.enqueue("no_such_handler_kind", {}, max_attempts=1)
        assert jobs.run_one(jobs.claim(1)[0]) == "failed"
        assert "No handler registered" in one("SELECT last_error FROM jobs")["last_error"]

    def test_backoff_grows_and_is_capped(self):
        assert jobs._backoff_seconds(1) == 60
        assert jobs._backoff_seconds(2) == 120
        assert jobs._backoff_seconds(3) == 240
        assert jobs._backoff_seconds(99) == jobs.MAX_BACKOFF_MINUTES * 60


class TestReap:
    def test_a_stranded_job_returns_to_the_queue(self):
        """A row left in 'running' by a dead process must not sit there forever."""
        jobs.enqueue("test_kind", {}, max_attempts=5)
        jobs.claim(1)
        q("UPDATE jobs SET locked_at = now() - interval '999 minutes'")
        assert jobs.reap() == 1
        row = one("SELECT status, locked_by, last_error FROM jobs")
        assert row["status"] == "queued"
        assert row["locked_by"] is None
        assert "lease expired" in row["last_error"]

    def test_a_stranded_job_with_no_attempts_left_fails_instead_of_looping(self):
        jobs.enqueue("test_kind", {}, max_attempts=1)
        jobs.claim(1)
        q("UPDATE jobs SET locked_at = now() - interval '999 minutes'")
        jobs.reap()
        assert one("SELECT status FROM jobs")["status"] == "failed"

    def test_a_freshly_claimed_job_is_not_reaped(self):
        """The lease must outlast a running handler or long work is requeued mid-flight."""
        jobs.enqueue("test_kind", {})
        jobs.claim(1)
        assert jobs.reap() == 0


class TestTick:
    def test_a_tick_reports_what_it_did(self):
        jobs.HANDLERS["test_kind"] = lambda job: {"ok": True}
        for _ in range(3):
            jobs.enqueue("test_kind", {})
        result = jobs.tick(10)
        assert result["ran"] == 3 and result["succeeded"] == 3
        assert result["failed"] == 0 and result["retrying"] == 0

    def test_a_tick_registers_handlers_before_claiming(self, monkeypatch):
        """tick() must not depend on the lifespan having run: n8n can call POST /jobs/run
        against a process whose startup hook never fired.

        Asserted as ordering rather than by clearing HANDLERS and checking it refills.
        `register_handlers` uses `importlib.import_module`, which returns the cached module
        without re-executing it, so a cleared registry would stay empty -- and that is fine,
        because nothing clears it in production. What has to hold is that registration is
        attempted before any job is claimed.
        """
        calls = []
        real_register = jobs.register_handlers
        real_claim = jobs.claim
        monkeypatch.setattr(jobs, "register_handlers",
                            lambda: calls.append("register") or real_register())
        # The stub mirrors `claim`'s real signature, keyword arguments included. `tick` passes
        # `kinds` and `exclude_kinds` so an API process and a worker can share one queue, and a
        # stub that accepted only `limit` would make this test fail on the signature rather than
        # on the ordering it is about.
        monkeypatch.setattr(
            jobs, "claim",
            lambda limit=1, **kwargs: calls.append("claim") or real_claim(limit, **kwargs))
        jobs.tick(1)
        assert calls.index("register") < calls.index("claim")

    def test_register_handlers_leaves_the_declared_kinds_present(self):
        """The wiring check: every module named in _HANDLER_MODULES contributes its kinds."""
        jobs.register_handlers()
        assert "notification_email" in jobs.HANDLERS
        assert "video_render" in jobs.HANDLERS
        # Creative production. A kind named in HEAVY_KINDS with no handler would make the worker
        # claim work nothing can run, so the whole label is checked rather than a sample.
        for kind in ("vizard_submit", "vizard_poll", "vizard_fetch", "vizard_sweep",
                     "obs_upload_finalise", "obs_sweep", "adobe_asset_import",
                     "creative_remux", "creative_usage_rollup"):
            assert kind in jobs.HANDLERS, kind
        for kind in jobs.HEAVY_KINDS:
            assert kind in jobs.HANDLERS, kind

    def test_a_handler_module_that_cannot_import_does_not_stop_the_tick(self, monkeypatch):
        """One broken module must not stop the notification queue. The consequence is contained:
        its kinds are missing and `run_one` reports that on /admin/jobs."""
        monkeypatch.setattr(jobs, "_HANDLER_MODULES", ("notify", "no_such_module_here"))
        jobs.HANDLERS["test_kind"] = lambda job: {"ok": True}
        jobs.enqueue("test_kind", {})
        assert jobs.tick(5)["succeeded"] == 1


# ---------------- notifications ----------------

class TestNotify:
    def test_a_notification_reaches_each_recipient(self):
        a, b = make_user("a@vyomquant.in"), make_user("b@vyomquant.in")
        created = notify.notify([a["id"], b["id"]], category="task", kind="task_assigned",
                                title="New task")
        assert len(created) == 2
        assert notify.unread_count(a["id"]) == 1

    def test_the_actor_is_excluded_from_their_own_notification(self):
        a, b = make_user("a@vyomquant.in"), make_user("b@vyomquant.in")
        created = notify.notify([a["id"], b["id"]], category="task", kind="task_update",
                                title="Progress", exclude_user_id=a["id"])
        assert [r["user_id"] for r in created] == [b["id"]]

    def test_a_dedupe_key_delivers_once_per_person(self):
        """The property the deadline sweep depends on: it runs every fifteen minutes and the
        24-hour warning is due for a quarter of a day."""
        a, b = make_user("a@vyomquant.in"), make_user("b@vyomquant.in")
        for _ in range(5):
            notify.notify([a["id"], b["id"]], category="task", kind="deadline",
                          title="Due soon", dedupe_key="task:1:deadline:24h")
        assert one("SELECT count(*) n FROM notifications")["n"] == 2
        assert notify.unread_count(a["id"]) == 1
        assert notify.unread_count(b["id"]) == 1

    def test_without_a_dedupe_key_every_call_delivers(self):
        a = make_user()
        for _ in range(3):
            notify.notify([a["id"]], category="task", kind="note", title="Note")
        assert notify.unread_count(a["id"]) == 3

    def test_an_unknown_category_is_rejected(self):
        a = make_user()
        with pytest.raises(ValueError):
            notify.notify([a["id"]], category="nonsense", kind="x", title="y")

    def test_both_channels_off_suppresses_the_record_entirely(self):
        a = make_user()
        notify.set_preference(a["id"], "task", in_app=False, email=False)
        assert notify.notify([a["id"]], category="task", kind="x", title="y") == []
        assert one("SELECT count(*) n FROM notifications")["n"] == 0

    def test_a_preference_applies_to_its_category_only(self):
        a = make_user()
        notify.set_preference(a["id"], "task", in_app=False, email=False)
        assert notify.notify([a["id"]], category="content", kind="x", title="y") != []

    def test_email_is_off_by_default_and_queues_no_job(self):
        """Nothing goes out until an operator opts in, per category."""
        a = make_user()
        notify.notify([a["id"]], category="task", kind="x", title="y")
        assert one("SELECT email_state FROM notifications")["email_state"] == "skipped"
        assert one("SELECT count(*) n FROM jobs WHERE kind='notification_email'")["n"] == 0

    def test_enabling_email_queues_exactly_one_send_job(self):
        a = make_user()
        notify.set_preference(a["id"], "task", in_app=True, email=True)
        row = notify.notify([a["id"]], category="task", kind="x", title="y")[0]
        job = one("SELECT * FROM jobs WHERE kind='notification_email'")
        assert job["payload"] == {"notification_id": row["id"]}
        assert job["idempotency_key"] == f"notification_email:{row['id']}"
        assert one("SELECT email_state FROM notifications")["email_state"] == "queued"


class TestEmailHandler:
    def test_an_unconfigured_smtp_server_skips_rather_than_failing(self, monkeypatch):
        """Most installations run without email. A handler that failed would fill the operations
        page with noise for a feature nobody enabled."""
        monkeypatch.delenv("SMTP_HOST", raising=False)
        a = make_user()
        notify.set_preference(a["id"], "task", in_app=True, email=True)
        row = notify.notify([a["id"]], category="task", kind="x", title="y")[0]
        result = notify._send_email({"payload": {"notification_id": row["id"]}})
        assert "SMTP" in result["skipped"]
        assert one("SELECT email_state FROM notifications")["email_state"] == "skipped"

    def test_the_recipient_comes_from_the_user_row_not_the_payload(self, monkeypatch):
        """The boundary that keeps this path off the marketing pipeline: there is no address
        parameter, so it cannot reach a contacts row and bypass suppression and compliance."""
        from growth_api.app import mailer

        monkeypatch.setenv("SMTP_HOST", "smtp.test")
        monkeypatch.setenv("SMTP_FROM", "n@vyomquant.in")
        sent = []
        monkeypatch.setattr(mailer, "send_email",
                            lambda to, s, b, **k: sent.append((to, s)) or "<id>")
        a = make_user("real@vyomquant.in")
        notify.set_preference(a["id"], "task", in_app=True, email=True)
        row = notify.notify([a["id"]], category="task", kind="x", title="Task assigned")[0]
        # A hostile payload carrying an address must have no effect.
        notify._send_email({"payload": {"notification_id": row["id"],
                                        "email": "victim@example.com"}})
        assert sent == [("real@vyomquant.in", "Task assigned")]
        assert one("SELECT email_state FROM notifications")["email_state"] == "sent"

    def test_an_already_sent_notification_is_not_sent_twice(self, monkeypatch):
        monkeypatch.setenv("SMTP_HOST", "smtp.test")
        a = make_user()
        notify.set_preference(a["id"], "task", in_app=True, email=True)
        row = notify.notify([a["id"]], category="task", kind="x", title="y")[0]
        q("UPDATE notifications SET email_state = 'sent' WHERE id = %s", (row["id"],))
        assert notify._send_email({"payload": {"notification_id": row["id"]}}) == \
            {"skipped": "already sent"}


class TestReading:
    def test_mark_read_cannot_touch_another_users_notification(self):
        """The user id is in the WHERE clause, not merely checked first."""
        a, b = make_user("a@vyomquant.in"), make_user("b@vyomquant.in")
        mine = notify.notify([a["id"]], category="task", kind="x", title="mine")[0]
        theirs = notify.notify([b["id"]], category="task", kind="x", title="theirs")[0]
        assert notify.mark_read(a["id"], [mine["id"], theirs["id"]]) == 1
        assert notify.unread_count(b["id"]) == 1

    def test_mark_read_with_no_ids_marks_everything_of_that_user(self):
        a, b = make_user("a@vyomquant.in"), make_user("b@vyomquant.in")
        for i in range(3):
            notify.notify([a["id"]], category="task", kind="x", title=f"n{i}")
        notify.notify([b["id"]], category="task", kind="x", title="theirs")
        assert notify.mark_read(a["id"]) == 3
        assert notify.unread_count(a["id"]) == 0
        assert notify.unread_count(b["id"]) == 1

    def test_the_inbox_is_scoped_by_organisation_as_well_as_user(self):
        """Carrying org_id in the predicate is what a tenant-isolation test can assert on."""
        a = make_user("a@vyomquant.in")
        notify.notify([a["id"]], category="task", kind="x", title="mine")
        assert len(notify.inbox(a["id"], 1)) == 1
        assert notify.inbox(a["id"], 999) == []

    def test_the_inbox_filters_by_category_and_unread(self):
        a = make_user()
        first = notify.notify([a["id"]], category="task", kind="x", title="t")[0]
        notify.notify([a["id"]], category="content", kind="x", title="c")
        notify.mark_read(a["id"], [first["id"]])
        assert len(notify.inbox(a["id"], 1, only_unread=True)) == 1
        assert len(notify.inbox(a["id"], 1, category="task")) == 1
        assert len(notify.inbox(a["id"], 1, category="content")) == 1

    def test_unread_count_returns_zero_rather_than_raising_on_a_broken_query(self, monkeypatch):
        """The badge renders on every page, so a database hiccup must cost the badge only."""
        monkeypatch.setattr(notify, "one", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
        assert notify.unread_count(1) == 0


class TestMentions:
    def test_a_mention_resolves_by_local_part_or_full_address(self):
        a = make_user("narendra@vyomquant.in")
        assert notify.mentioned_user_ids("ping @narendra please", 1) == [a["id"]]
        assert notify.mentioned_user_ids("ping @narendra@vyomquant.in", 1) == [a["id"]]

    def test_a_mention_cannot_reach_another_organisation(self):
        other = one("INSERT INTO organisations (name, slug) VALUES ('Other','other') RETURNING id")
        make_user("x@other.test", org_id=other["id"])
        assert notify.mentioned_user_ids("hi @x", 1) == []

    def test_a_deactivated_user_is_not_mentioned(self):
        a = make_user("gone@vyomquant.in")
        q("UPDATE users SET active = false WHERE id = %s", (a["id"],))
        assert notify.mentioned_user_ids("hi @gone", 1) == []

    def test_text_with_no_mention_costs_no_query(self):
        assert notify.mentioned_user_ids("nothing here", 1) == []
        assert notify.mentioned_user_ids("", 1) == []
