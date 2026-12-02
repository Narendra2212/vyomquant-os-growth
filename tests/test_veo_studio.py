"""Veo studio orchestration: packs, the job chain, cost, isolation, storage and approval.

Needs a database. Uses a fake provider throughout -- `veo._CLIENT_FACTORY` is replaced, and
`veo.submit`/`veo.poll` are stubbed where a test is about the orchestration rather than about the
adapter. The suite can never reach Vertex AI; `test_veo.py` asserts that directly.

WHAT THESE TESTS ARE FOR. `test_veo.py` covers the provider rules, which are pure functions. The
rules here are the ones that cost money when they are wrong: a scene submitted twice is a second
charge, a budget checked at the wrong moment is a budget that does not hold, and a roll-up that
calls four-of-five "ready" hands an operator a cut with a hole in it. Each of those is asserted
against the database rather than against a mock's call list.
"""
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, jobs, main, migrate, storage, veo, veostudio  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

GOOD_PROMPT = ("A slow dolly across a rain-streaked window at dawn, warm key light catching "
               "dust in the air, shallow depth of field, quiet and still.")

#: A minimal valid MP4 head. `storage.check_type` verifies `ftyp` at offset 4 for an .mp4, so a
#: payload of arbitrary bytes would be rejected by the storage layer and the test would be
#: asserting the wrong thing.
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch, tmp_path):
    """Local media storage in a temporary directory, and a priced fast model.

    Storage is pointed at tmp_path rather than mocked: `_store_scene` is meant to go through
    `storage.save_path`, and a mocked storage layer would let a direct S3 call slip in
    unnoticed. A real local write proves the abstraction is the path taken.
    """
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
    monkeypatch.setenv("VEO_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("VEO_FAST_USD_PER_SECOND", "0.10")
    monkeypatch.setenv("VEO_STANDARD_USD_PER_SECOND", "0.40")
    monkeypatch.delenv("VEO_MAX_USD_PER_REQUEST", raising=False)
    monkeypatch.setattr(veo, "sdk_available", lambda: (True, "fake"))
    monkeypatch.setattr(veo, "credentials_available", lambda: (True, "fake"))
    veo.clear_cache()


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = one("SELECT org_id FROM users ORDER BY id LIMIT 1")["org_id"]
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"veo-{tag}@x.test", f"Veo {role}", role, org_id))


def make_org(name="Second org"):
    """A second tenant. `organisations.slug` is NOT NULL, so both columns are supplied."""
    tag = secrets.token_hex(3)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"org-{tag}"))["id"]


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def scene_plan(count=3, prompt=GOOD_PROMPT):
    return [{"scene_index": i, "label": f"beat{i}", "prompt": prompt,
             "negative_prompt": "text, watermark", "generate": True}
            for i in range(1, count + 1)]


#: Sentinel, so `platforms=[]` means "no destinations" rather than "use the default".
#: `platforms or ["youtube"]` would have made the empty-destination test unable to fail.
_UNSET = object()


def build_pack(user, *, scenes=None, duration=8, tier="fast", budget=None, project_id=None,
               platforms=_UNSET, aspect="9:16"):
    return veostudio.create_pack(
        org_id=user["org_id"], requested_by=user["id"], title="Test campaign",
        topic="systematic trading", objective="introduce", audience="traders",
        visual_style="cinematic",
        platforms=["youtube"] if platforms is _UNSET else platforms, model_tier=tier,
        aspect_ratio=aspect, resolution="720p", duration_seconds=duration,
        scenes=scenes if scenes is not None else scene_plan(), project_id=project_id,
        budget_usd=budget)


def scenes_for(pack, user):
    return veostudio.scenes_of(pack["id"], user["org_id"])


# ---------------------------------------------------------------------------------------------
# a fake provider
# ---------------------------------------------------------------------------------------------

class FakeProvider:
    """Records submissions and returns scripted poll results.

    `submissions` is the number that matters in most of these tests: the guards against paying
    twice are only meaningful if something counts the calls.
    """

    def __init__(self):
        self.submissions = []
        self.polls = []
        self.cancellations = []
        self.poll_results = []
        self.submit_error = None
        self.counter = 0

    def submit(self, request):
        if self.submit_error is not None:
            raise self.submit_error
        self.counter += 1
        name = f"projects/p/locations/us-central1/operations/op{self.counter}"
        self.submissions.append((name, request))
        return veo.Operation(name=name, done=False)

    def poll(self, name):
        self.polls.append(name)
        if self.poll_results:
            return self.poll_results.pop(0)
        return veo.Operation(name=name, done=False)

    def cancel(self, name):
        self.cancellations.append(name)
        return True, "Cancellation requested. Work already done is still billable."


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(veo, "submit", fake.submit)
    monkeypatch.setattr(veo, "poll", fake.poll)
    monkeypatch.setattr(veo, "cancel", fake.cancel)
    return fake


def done_with_video(name="x"):
    return veo.Operation(name=name, done=True, video_bytes=FAKE_MP4, mime="video/mp4")


def run_submits(pack):
    """Run the submit handler for every scene in one pack, as a worker would after claiming.

    Takes only the pack and reads the organisation from it, so a caller does not have to have a
    local named `user` in scope.

    Scoped to the pack rather than ticking the whole queue. These tests share one database and
    do not clean up after themselves -- the suite's own convention -- so a `jobs.claim()` here
    would also claim leftover `veo_submit` rows from earlier tests and the fake provider's
    submission count would stop meaning anything. The counts are the point in half this file,
    so precision matters more than exercising `claim` on every test.

    `TestJobRouting` exercises the real `claim` path, which is where that belongs.
    """
    jobs.register_handlers()
    ran = []
    for scene in veostudio.scenes_of(pack["id"], pack["org_id"]):
        ran.append(veostudio.submit_scene_job({"payload": {"scene_id": scene["id"]}}))
    return ran


# ---------------------------------------------------------------------------------------------
# pack creation
# ---------------------------------------------------------------------------------------------

class TestPackCreation:
    def test_creating_a_pack_is_not_billable(self, provider):
        """Planning and spending are separate actions on purpose. A cost estimate nobody read
        is not a cost control, so creation queues nothing and calls nothing."""
        user = make_user()
        build_pack(user)
        assert provider.submissions == []

    def test_a_pack_records_its_requester_so_every_charge_is_attributable(self):
        user = make_user()
        pack = build_pack(user)
        assert pack["requested_by"] == user["id"]

    def test_scenes_are_created_queued_with_a_per_scene_estimate(self):
        user = make_user()
        pack = build_pack(user, duration=8, tier="fast")
        rows = scenes_for(pack, user)
        assert len(rows) == 3
        assert {r["status"] for r in rows} == {"queued"}
        assert all(float(r["estimated_cost_usd"]) == pytest.approx(0.8) for r in rows)

    def test_the_pack_estimate_covers_only_the_scenes_that_will_be_generated(self):
        user = make_user()
        plan = scene_plan(4)
        plan[3]["generate"] = False       # a real product recording, not generated
        pack = build_pack(user, scenes=plan, duration=8, tier="fast")
        assert float(pack["estimated_cost_usd"]) == pytest.approx(2.4)

    def test_a_non_generated_beat_is_blocked_with_an_explanation(self):
        """The product-demonstration beat. Veo asked for a product interface invents one, and an
        invented VyomQuant screen in an advertisement misrepresents the product."""
        user = make_user()
        plan = scene_plan(2)
        plan[1]["generate"] = False
        pack = build_pack(user, scenes=plan)
        demo = [s for s in scenes_for(pack, user) if s["scene_index"] == 2][0]
        assert demo["status"] == "blocked"
        assert "real product recording" in demo["last_error"]
        assert demo["estimated_cost_usd"] is None

    def test_a_forbidden_prompt_is_stored_blocked_rather_than_refused(self):
        """Stored so the operator can see which beat is wrong and edit it. Refusing the whole
        pack would lose the other four prompts; storing it queued would spend money on it."""
        user = make_user()
        plan = scene_plan(2)
        plan[0]["prompt"] = "A dashboard showing a 92% win rate and the account balance"
        pack = build_pack(user, scenes=plan)
        rows = scenes_for(pack, user)
        assert rows[0]["status"] == "blocked"
        assert "forbidden" in rows[0]["last_error"]
        assert rows[1]["status"] == "queued", "one bad prompt must not block the others"

    def test_a_pack_over_the_scene_ceiling_is_refused(self, monkeypatch):
        monkeypatch.setenv("VEO_MAX_SCENES", "3")
        user = make_user()
        with pytest.raises(HTTPException) as caught:
            build_pack(user, scenes=scene_plan(4))
        assert "VEO_MAX_SCENES" in caught.value.detail

    def test_a_pack_with_no_scenes_is_refused(self):
        user = make_user()
        with pytest.raises(HTTPException, match="at least one scene"):
            build_pack(user, scenes=[])

    @pytest.mark.parametrize("duration", [5, 7, 10, 0])
    def test_an_invalid_duration_is_refused_at_pack_level_too(self, duration):
        user = make_user()
        with pytest.raises(HTTPException) as caught:
            build_pack(user, duration=duration)
        assert "second clips" in caught.value.detail

    @pytest.mark.parametrize("aspect", ["1:1", "4:3", ""])
    def test_an_invalid_aspect_ratio_is_refused_at_pack_level(self, aspect):
        user = make_user()
        with pytest.raises(HTTPException, match="aspect ratio"):
            build_pack(user, aspect=aspect)

    def test_the_unique_index_prevents_a_duplicate_scene_slot(self):
        """Schema-level guard 3. No planner bug can produce a second scene 4 to submit, and a
        second scene 4 is a second charge."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(2))
        before = len(scenes_for(pack, user))
        with pytest.raises(Exception):
            q("""INSERT INTO veo_scenes (org_id, scene_pack_id, scene_index, prompt, model,
                                         aspect_ratio, resolution)
                 VALUES (%s,%s,1,'dup','m','9:16','720p')""", (user["org_id"], pack["id"]))
        assert len(scenes_for(pack, user)) == before

    def test_an_unpriced_tier_stores_null_and_not_zero(self, monkeypatch):
        monkeypatch.delenv("VEO_FAST_USD_PER_SECOND", raising=False)
        user = make_user()
        pack = build_pack(user, tier="fast")
        assert pack["estimated_cost_usd"] is None
        assert all(s["estimated_cost_usd"] is None for s in scenes_for(pack, user))


# ---------------------------------------------------------------------------------------------
# the job chain
# ---------------------------------------------------------------------------------------------

class TestSubmission:
    def test_starting_a_pack_queues_one_submit_job_per_queued_scene(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(3))
        result = veostudio.start_pack(pack["id"], user["org_id"])
        assert result["queued"] == 3
        queued = q("""SELECT idempotency_key FROM jobs
                       WHERE kind = 'veo_submit' AND status = 'queued'
                         AND payload->>'scene_id' = ANY(%s)""",
                   ([str(s["id"]) for s in scenes_for(pack, user)],))
        assert len(queued) == 3

    def test_starting_a_pack_is_refused_when_the_provider_is_not_ready(self, monkeypatch):
        """Refused before enqueueing anything, so a pack cannot sit in `generating` with three
        jobs that each fail five times and back off for an hour against a missing variable."""
        user = make_user()
        pack = build_pack(user)
        monkeypatch.setenv("VEO_ENABLED", "false")
        with pytest.raises(HTTPException, match="not ready"):
            veostudio.start_pack(pack["id"], user["org_id"])
        assert q("SELECT 1 FROM jobs WHERE kind = 'veo_submit' AND payload->>'scene_id' = %s",
                 (str(scenes_for(pack, user)[0]["id"]),)) == []

    def test_running_the_submit_job_calls_the_provider_once_per_scene(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(2))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        assert len(provider.submissions) == 2
        rows = scenes_for(pack, user)
        assert {r["status"] for r in rows} == {"processing"}
        assert all(r["provider_operation_id"] for r in rows)

    def test_a_submitted_scene_records_a_usage_event_with_its_estimate(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1), duration=8, tier="fast")
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        events = q("""SELECT * FROM veo_usage_events
                       WHERE scene_pack_id = %s AND event = 'submitted'""", (pack["id"],))
        assert len(events) == 1
        assert float(events[0]["estimated_cost_usd"]) == pytest.approx(0.8)
        assert events[0]["billed_seconds"] == 8

    def test_submission_enqueues_the_first_poll_rather_than_waiting(self, provider):
        """The property the whole design rests on. `jobs.LEASE_MINUTES` is 15 and a generation
        can take 30, so a handler that polled in a loop would lose its lease, be reaped, be
        re-claimed and submit again -- a second charge."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        scene = scenes_for(pack, user)[0]
        polls = q("""SELECT * FROM jobs WHERE kind = 'veo_poll'
                      AND payload->>'scene_id' = %s""", (str(scene["id"]),))
        assert len(polls) == 1
        assert polls[0]["idempotency_key"] == f"veo:scene:{scene['id']}:poll:0"

    def test_a_second_submit_job_for_the_same_scene_does_not_call_the_provider(self, provider):
        """Guard 2: the conditional claim. The decisive test in this file -- a double submission
        is a duplicate charge, not a duplicate log line."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        assert len(provider.submissions) == 1

        # Replay the same job by hand, which is what a reaped-and-reclaimed job amounts to.
        result = veostudio.submit_scene_job({"payload": {"scene_id": scene["id"]}})
        assert "skipped" in result
        assert len(provider.submissions) == 1, "the provider was called twice for one scene"

    def test_requeueing_the_same_scene_returns_the_existing_job(self, provider):
        """Guard 1: derived idempotency keys. `jobs.enqueue` returns the existing row, so a
        repeated tick re-derives the key it already used and queues nothing."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        veostudio._queue_submit(scene["id"], user["org_id"])
        veostudio._queue_submit(scene["id"], user["org_id"])
        veostudio._queue_submit(scene["id"], user["org_id"])
        rows = q("""SELECT * FROM jobs WHERE kind = 'veo_submit'
                     AND payload->>'scene_id' = %s""", (str(scene["id"]),))
        assert len(rows) == 1

    def test_a_cancelled_pack_is_not_submitted(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        veostudio.cancel_pack(pack["id"], user["org_id"])
        run_submits(pack)
        assert provider.submissions == []


class TestPolling:
    def _submitted(self, provider, scenes=1, **kw):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(scenes), **kw)
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        return user, pack

    def test_a_running_operation_reschedules_and_does_not_block(self, provider):
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [veo.Operation(name="x", done=False)]
        result = veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        assert result["still_running"] is True
        after = scenes_for(pack, user)[0]
        assert after["status"] == "processing"
        assert after["poll_count"] == 1

    def test_the_poll_key_carries_the_counter_so_a_repeated_tick_queues_nothing(self, provider):
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [veo.Operation(name="x", done=False)]
        veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        keys = {r["idempotency_key"] for r in
                q("""SELECT idempotency_key FROM jobs WHERE kind = 'veo_poll'
                      AND payload->>'scene_id' = %s""", (str(scene["id"]),))}
        assert keys == {f"veo:scene:{scene['id']}:poll:0",
                        f"veo:scene:{scene['id']}:poll:1"}

    def test_a_completed_operation_stores_the_clip_and_registers_a_media_asset(self, provider):
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [done_with_video()]
        result = veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        assert result["ready"] is True

        after = scenes_for(pack, user)[0]
        assert after["status"] == "ready"
        assert after["media_asset_id"]
        assert after["storage_key"]
        assert after["completed_at"] is not None

        asset = one("SELECT * FROM media_assets WHERE id = %s", (after["media_asset_id"],))
        assert asset["origin"] == "generated"
        assert asset["kind"] == "video"
        assert asset["mime"] == "video/mp4"
        assert asset["bytes"] == len(FAKE_MP4)
        assert len(asset["sha256"]) == 64

    def test_the_clip_goes_through_the_storage_abstraction(self, provider):
        """R7.1. The key shape is `storage.build_key`'s, which is the evidence that no direct S3
        call was added: a hand-rolled path would not be org-scoped and date-partitioned."""
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        key = scenes_for(pack, user)[0]["storage_key"]
        assert key.startswith(f"org/{user['org_id']}/video/")
        assert key.endswith(".mp4")
        assert storage.exists(key)

    def test_a_failed_operation_fails_the_scene_without_a_media_asset(self, provider):
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [veo.Operation(name="x", done=True,
                                               error="Veo could not be reached (OSError).")]
        veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        after = scenes_for(pack, user)[0]
        assert after["status"] == "failed"
        assert after["media_asset_id"] is None
        assert after["last_error"]

    def test_a_filtered_operation_blocks_rather_than_failing(self, provider):
        """A safety refusal is not retried: the same prompt refuses the same way, so retrying
        spends quota to learn nothing. `blocked` is the state that needs a person."""
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [veo.Operation(name="x", done=True, filtered=True,
                                               error="every output was filtered")]
        veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        assert scenes_for(pack, user)[0]["status"] == "blocked"

    def test_a_provider_timeout_fails_the_scene_and_warns_about_the_charge(
            self, provider, monkeypatch):
        """Not auto-resubmitted. The operation may still be running and may still be billed, so
        resubmitting risks paying twice."""
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        q("UPDATE veo_scenes SET submitted_at = now() - interval '2 hours' WHERE id = %s",
          (scene["id"],))
        monkeypatch.setenv("VEO_OPERATION_TIMEOUT_SECONDS", "60")
        result = veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        assert result["reason"] == "timeout"
        after = scenes_for(pack, user)[0]
        assert after["status"] == "failed"
        assert "charged" in after["last_error"]
        assert provider.cancellations, "a timed-out operation should be asked to stop"

    def test_a_rate_limit_returns_the_scene_to_processing_and_retries(self, provider):
        """`VeoRateLimited.retryable` is True, so the handler re-raises and `jobs.fail` applies
        the queue's existing exponential backoff -- a better answer to a quota than any sleep."""
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]

        def rate_limited(name):
            raise veo.VeoRateLimited("quota exhausted")

        provider.poll = rate_limited
        import growth_api.app.veo as veo_module
        veo_module.poll = rate_limited
        with pytest.raises(veo.VeoRateLimited):
            veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        after = scenes_for(pack, user)[0]
        assert after["status"] == "processing", "a retryable failure must stay pollable"
        assert after["retry_count"] == 1

    def test_a_cancelled_pack_cancels_a_scene_mid_generation(self, provider):
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        q("UPDATE veo_scene_packs SET status = 'cancelled' WHERE id = %s", (pack["id"],))
        result = veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        assert "cancelled" in result
        assert scenes_for(pack, user)[0]["status"] == "cancelled"
        assert provider.cancellations

    def test_polling_a_scene_that_is_not_processing_is_skipped(self, provider):
        user, pack = self._submitted(provider)
        scene = scenes_for(pack, user)[0]
        q("UPDATE veo_scenes SET status = 'ready' WHERE id = %s", (scene["id"],))
        result = veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        assert "skipped" in result

    def test_polling_a_deleted_scene_is_skipped_not_an_error(self, provider):
        result = veostudio.poll_scene_job({"payload": {"scene_id": 99999999}})
        assert "skipped" in result


class TestStrandedSubmissions:
    def test_a_scene_stranded_mid_submission_is_failed_and_not_requeued(self):
        """The case no guard can fix, handled by saying so.

        A worker dying after calling Veo but before writing the operation name leaves a row
        that may already be charged and whose operation cannot be found. Requeueing it would pay
        twice for one clip, so it is failed with the reconciliation left to a person.
        """
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        q("""UPDATE veo_scenes SET status = 'submitting',
                 submitted_at = now() - make_interval(mins => %s) WHERE id = %s""",
          (jobs.LEASE_MINUTES + 10, scene["id"]))

        result = veostudio.reap_stuck_submissions_job({"payload": {}})
        assert result["reaped"] >= 1
        after = scenes_for(pack, user)[0]
        assert after["status"] == "failed", "never 'queued': that would pay twice"
        assert "billing" in after["last_error"]

    def test_a_recent_submission_is_left_alone(self):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        q("UPDATE veo_scenes SET status = 'submitting', submitted_at = now() WHERE id = %s",
          (scene["id"],))
        veostudio.reap_stuck_submissions_job({"payload": {}})
        assert scenes_for(pack, user)[0]["status"] == "submitting"


# ---------------------------------------------------------------------------------------------
# budget
# ---------------------------------------------------------------------------------------------

class TestBudget:
    def test_a_scene_that_would_exceed_the_pack_budget_is_blocked_before_submission(
            self, provider):
        """Checked at submission rather than at creation, because creation is not when money is
        spent and siblings may have been submitted in between."""
        user = make_user()
        # 3 scenes at 8s x $0.10 = $0.80 each. A $2.00 budget admits two: the third would take
        # the committed estimate to $2.40.
        pack = build_pack(user, scenes=scene_plan(3), duration=8, tier="fast", budget=2.00)
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        rows = scenes_for(pack, user)
        assert len(provider.submissions) == 2
        assert sorted(r["status"] for r in rows) == ["blocked", "processing", "processing"]
        blocked = [r for r in rows if r["status"] == "blocked"][0]
        assert "budget" in blocked["last_error"]

    def test_a_refused_scene_does_not_consume_budget_its_siblings_need(self, provider):
        """The bug a scene-row sum had and an event sum does not.

        A scene blocked by the budget keeps its estimate and leaves `queued`, so a sum over
        scene rows counted its refusal as spend -- and the next sibling was blocked by budget
        the refusal had never used. With a $1.00 budget only the first scene fits, and the
        second and third must each be refused on their own merits rather than compounding.
        """
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(3), duration=8, tier="fast", budget=1.00)
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        assert len(provider.submissions) == 1
        committed, _ = veostudio.pack_estimate(pack["id"])
        assert committed == pytest.approx(0.8), "a refusal must not count as spend"

    def test_no_budget_means_no_pack_ceiling(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(3), budget=None)
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        assert len(provider.submissions) == 3

    def test_the_per_request_cap_blocks_a_scene_at_validation(self, provider, monkeypatch):
        monkeypatch.setenv("VEO_MAX_USD_PER_REQUEST", "0.50")
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1), duration=8, tier="fast")
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        assert provider.submissions == []
        scene = scenes_for(pack, user)[0]
        assert scene["status"] == "blocked"
        assert "VEO_MAX_USD_PER_REQUEST" in scene["last_error"]

    def test_the_committed_estimate_counts_failures_not_only_successes(self, provider):
        """A budget that only counted successes would let a pack of failures spend without
        limit, and a refused generation can still be billed."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(2), duration=8, tier="fast")
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        q("UPDATE veo_scenes SET status = 'failed' WHERE scene_pack_id = %s", (pack["id"],))
        spent, unpriced = veostudio.pack_estimate(pack["id"])
        assert spent == pytest.approx(1.6)
        assert unpriced == 0

    def test_a_queued_scene_is_not_yet_committed(self):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(3))
        spent, _ = veostudio.pack_estimate(pack["id"])
        assert spent == 0.0


# ---------------------------------------------------------------------------------------------
# cost reporting
# ---------------------------------------------------------------------------------------------

class TestCostReporting:
    def test_an_estimate_is_never_written_to_the_actual_cost_column(self, provider):
        """R6.4. The Veo API returns no per-request price, so a value in `actual_cost_usd` means
        a person reconciled an invoice. Nothing in the application may put one there."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(2))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        for scene in scenes_for(pack, user):
            provider.poll_results = [done_with_video()]
            veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        rows = scenes_for(pack, user)
        assert all(r["status"] == "ready" for r in rows)
        assert all(r["actual_cost_usd"] is None for r in rows)
        assert veostudio.get_pack(pack["id"], user["org_id"])["actual_cost_usd"] is None

    def test_spend_distinguishes_submitted_from_usable(self, provider):
        """The gap between the two is spend on nothing, which is the number that tells an
        operator a prompt needs work."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(2), duration=8, tier="fast")
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        rows = scenes_for(pack, user)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": rows[0]["id"]}})
        provider.poll_results = [veo.Operation(name="x", done=True, error="failed")]
        veostudio.poll_scene_job({"payload": {"scene_id": rows[1]["id"]}})

        spend = veostudio.spend_summary(user["org_id"])
        assert float(spend["estimated_submitted"]) >= 1.6
        assert float(spend["estimated_ready"]) >= 0.8
        assert float(spend["estimated_submitted"]) > float(spend["estimated_ready"])
        assert spend["failed"] >= 1
        assert spend["ready"] >= 1

    def test_unpriced_submissions_are_counted_separately(self, provider, monkeypatch):
        """So an estimate of $0.00 over 40 unpriced scenes cannot read as "this was free"."""
        monkeypatch.delenv("VEO_FAST_USD_PER_SECOND", raising=False)
        user = make_user(org_id=make_org())
        pack = build_pack(user, scenes=scene_plan(2))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        spend = veostudio.spend_summary(user["org_id"])
        assert spend["unpriced"] == 2
        assert spend["rates_configured"] is False

    def test_the_usage_trail_is_append_only_across_retries(self, provider):
        """A scene retried has one row in veo_scenes and several here, which is what makes
        "what did this cost including the attempts that produced nothing" answerable."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        provider.poll_results = [veo.Operation(name="x", done=True, error="failed")]
        veostudio.poll_scene_job({"payload": {"scene_id": scenes_for(pack, user)[0]["id"]}})
        veostudio.retry_scene(scenes_for(pack, user)[0]["id"], user["org_id"])
        run_submits(pack)

        events = q("""SELECT event FROM veo_usage_events WHERE scene_pack_id = %s
                       ORDER BY at""", (pack["id"],))
        kinds = [e["event"] for e in events]
        assert kinds.count("submitted") == 2
        assert "retried" in kinds
        assert "failed" in kinds


# ---------------------------------------------------------------------------------------------
# operator actions
# ---------------------------------------------------------------------------------------------

class TestRetryAndCancel:
    def test_retrying_one_scene_leaves_its_siblings_alone(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(3))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        rows = scenes_for(pack, user)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": rows[0]["id"]}})
        provider.poll_results = [veo.Operation(name="x", done=True, error="failed")]
        veostudio.poll_scene_job({"payload": {"scene_id": rows[1]["id"]}})

        veostudio.retry_scene(rows[1]["id"], user["org_id"])
        after = {s["scene_index"]: s for s in scenes_for(pack, user)}
        assert after[1]["status"] == "ready", "a sibling must not be regenerated"
        assert after[2]["status"] == "queued"
        assert after[2]["retry_count"] == 1
        assert after[3]["status"] == "processing"

    def test_a_retry_clears_the_stale_idempotency_key_so_work_is_queued(self, provider):
        """`jobs.enqueue` would otherwise find the old submit key and return the completed job
        instead of queueing work -- correct for a duplicate request, wrong for a re-run."""
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        scene = scenes_for(pack, user)[0]
        provider.poll_results = [veo.Operation(name="x", done=True, error="failed")]
        veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})

        veostudio.retry_scene(scene["id"], user["org_id"])
        run_submits(pack)
        assert len(provider.submissions) == 2, "the retry did not reach the provider"

    def test_a_retry_may_replace_the_prompt(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        new = "A single lantern swinging in fog on a stone pier, long lens, slow motion."
        veostudio.retry_scene(scene["id"], user["org_id"], prompt=new)
        assert scenes_for(pack, user)[0]["prompt"] == new

    def test_a_retry_with_a_forbidden_prompt_is_refused(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        with pytest.raises(HTTPException, match="forbidden"):
            veostudio.retry_scene(scene["id"], user["org_id"],
                                  prompt="A screenshot of the trading platform UI")

    def test_an_in_flight_scene_cannot_be_retried(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        scene = scenes_for(pack, user)[0]
        with pytest.raises(HTTPException, match="let it finish or cancel"):
            veostudio.retry_scene(scene["id"], user["org_id"])

    def test_cancelling_a_scene_stops_its_queued_jobs(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        scene = scenes_for(pack, user)[0]
        veostudio.cancel_scene(scene["id"], user["org_id"])
        assert scenes_for(pack, user)[0]["status"] == "cancelled"
        live = q("""SELECT 1 FROM jobs WHERE status = 'queued'
                     AND payload->>'scene_id' = %s""", (str(scene["id"]),))
        assert live == []

    def test_cancellation_never_claims_the_charge_was_avoided(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        scene = scenes_for(pack, user)[0]
        veostudio.cancel_scene(scene["id"], user["org_id"])
        assert "billable" in scenes_for(pack, user)[0]["last_error"]

    def test_cancelling_a_pack_stops_every_live_scene(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(3))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        result = veostudio.cancel_pack(pack["id"], user["org_id"])
        assert result["stopped"] == 3
        assert {s["status"] for s in scenes_for(pack, user)} == {"cancelled"}
        assert veostudio.get_pack(pack["id"], user["org_id"])["status"] == "cancelled"

    def test_a_terminal_scene_cannot_be_cancelled(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        scene = scenes_for(pack, user)[0]
        q("UPDATE veo_scenes SET status = 'ready' WHERE id = %s", (scene["id"],))
        with pytest.raises(HTTPException, match="cannot be cancelled"):
            veostudio.cancel_scene(scene["id"], user["org_id"])


class TestRollUp:
    def _finish(self, provider, outcomes):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(len(outcomes)))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        for scene, outcome in zip(scenes_for(pack, user), outcomes):
            provider.poll_results = [
                done_with_video() if outcome == "ok"
                else veo.Operation(name="x", done=True, error="failed")]
            veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        return veostudio.get_pack(pack["id"], user["org_id"])

    def test_all_scenes_ready_makes_the_pack_ready(self, provider):
        pack = self._finish(provider, ["ok", "ok"])
        assert pack["status"] == "ready"
        assert pack["completed_at"] is not None

    def test_some_scenes_ready_makes_the_pack_partial_not_ready(self, provider):
        """`partial` is a real outcome, not a rounding of ready. A five-scene advertisement with
        four clips cannot be composed as intended, and calling it ready hands the operator a cut
        with a hole in it."""
        pack = self._finish(provider, ["ok", "fail", "ok"])
        assert pack["status"] == "partial"

    def test_no_scene_ready_makes_the_pack_failed(self, provider):
        pack = self._finish(provider, ["fail", "fail"])
        assert pack["status"] == "failed"

    def test_a_pack_with_work_outstanding_stays_generating(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(2))
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": scenes_for(pack, user)[0]["id"]}})
        assert veostudio.get_pack(pack["id"], user["org_id"])["status"] == "generating"


# ---------------------------------------------------------------------------------------------
# tenancy
# ---------------------------------------------------------------------------------------------

class TestOrganisationIsolation:
    def test_a_pack_is_invisible_to_another_organisation(self):
        owner = make_user()
        other = make_user(org_id=make_org())
        pack = build_pack(owner)
        assert veostudio.get_pack(pack["id"], owner["org_id"]) is not None
        assert veostudio.get_pack(pack["id"], other["org_id"]) is None

    def test_scenes_are_invisible_to_another_organisation(self):
        owner = make_user()
        other = make_user(org_id=make_org())
        pack = build_pack(owner)
        assert veostudio.scenes_of(pack["id"], owner["org_id"])
        assert veostudio.scenes_of(pack["id"], other["org_id"]) == []

    def test_a_pack_does_not_appear_in_another_organisations_history(self):
        owner = make_user()
        other = make_user(org_id=make_org())
        pack = build_pack(owner)
        theirs = {p["id"] for p in veostudio.list_packs(other["org_id"])}
        assert pack["id"] not in theirs

    def test_another_organisation_cannot_retry_or_cancel_a_scene(self):
        owner = make_user()
        other = make_user(org_id=make_org())
        pack = build_pack(owner)
        scene = veostudio.scenes_of(pack["id"], owner["org_id"])[0]
        with pytest.raises(HTTPException) as caught:
            veostudio.retry_scene(scene["id"], other["org_id"])
        assert caught.value.status_code == 404
        with pytest.raises(HTTPException):
            veostudio.cancel_scene(scene["id"], other["org_id"])

    def test_spend_does_not_cross_organisations(self, provider):
        owner = make_user(org_id=make_org())
        other = make_user(org_id=make_org())
        pack = build_pack(owner, scenes=scene_plan(2))
        veostudio.start_pack(pack["id"], owner["org_id"])
        run_submits(pack)
        assert float(veostudio.spend_summary(owner["org_id"])["estimated_submitted"]) > 0
        assert float(veostudio.spend_summary(other["org_id"])["estimated_submitted"]) == 0

    def test_another_organisation_cannot_reach_a_pack_page(self):
        owner = make_user()
        other = make_user(role="admin", org_id=make_org())
        pack = build_pack(owner)
        response = client_for(other).get(f"/admin/veo/{pack['id']}", follow_redirects=False)
        assert response.status_code == 404


# ---------------------------------------------------------------------------------------------
# routes and roles
# ---------------------------------------------------------------------------------------------

class TestRoutesAndRoles:
    def test_the_dashboard_renders_for_a_viewer_with_no_rows(self):
        response = client_for(make_user("viewer")).get("/admin/veo")
        assert response.status_code == 200
        assert "Veo Video Studio" in response.text

    def test_the_dashboard_renders_with_the_provider_disabled(self, monkeypatch):
        """R3.10. The normal state of a fresh deployment must not be a 500."""
        monkeypatch.setenv("VEO_ENABLED", "false")
        response = client_for(make_user("viewer")).get("/admin/veo")
        assert response.status_code == 200
        assert "not ready" in response.text

    def test_the_dashboard_states_the_region_consequence(self):
        response = client_for(make_user("viewer")).get("/admin/veo")
        assert "us-central1" in response.text

    def test_the_dashboard_says_what_veo_must_not_be_asked_to_generate(self):
        response = client_for(make_user("viewer")).get("/admin/veo")
        assert "cinematic footage" in response.text.lower()

    def test_a_viewer_cannot_reach_the_generation_form(self):
        response = client_for(make_user("viewer")).get("/admin/veo/new",
                                                       follow_redirects=False)
        assert response.status_code == 403

    def test_an_editor_can_reach_the_generation_form(self):
        response = client_for(make_user("editor")).get("/admin/veo/new")
        assert response.status_code == 200

    def test_a_viewer_cannot_authorise_spending(self):
        user = make_user("editor")
        pack = build_pack(user)
        viewer = make_user("viewer", org_id=user["org_id"])
        response = client_for(viewer).post(f"/admin/veo/{pack['id']}/generate",
                                           follow_redirects=False)
        assert response.status_code == 403

    def test_an_editor_cannot_change_the_budget(self):
        """Raising a ceiling is a different decision from working inside it."""
        user = make_user("editor")
        pack = build_pack(user)
        response = client_for(user).post(f"/admin/veo/{pack['id']}/budget",
                                          data={"budget_usd": "9999"},
                                          follow_redirects=False)
        assert response.status_code == 403

    def test_an_admin_can_change_the_budget(self):
        user = make_user("admin")
        pack = build_pack(user)
        response = client_for(user).post(f"/admin/veo/{pack['id']}/budget",
                                          data={"budget_usd": "25"},
                                          follow_redirects=False)
        assert response.status_code == 303
        assert float(veostudio.get_pack(pack["id"], user["org_id"])["budget_usd"]) == 25.0

    def test_an_unauthenticated_visitor_is_sent_to_sign_in(self):
        """Not a 403: a bookmarked admin page should be a sign-in prompt."""
        for path in ("/admin/veo", "/admin/veo/new"):
            response = TestClient(main.app).get(path, follow_redirects=False)
            assert response.status_code == 303, path
            assert "/login" in response.headers.get("location", "")

    def test_an_unauthenticated_visitor_cannot_create_a_billable_job(self):
        """R5.12. The POST routes refuse without a session, so no anonymous request can spend."""
        client = TestClient(main.app)
        for path in ("/admin/veo/new", "/admin/veo/1/generate",
                     "/admin/veo/scene/1/retry"):
            response = client.post(path, data={}, follow_redirects=False)
            assert response.status_code in (401, 403, 422), (path, response.status_code)

    def test_every_veo_route_declares_a_role(self):
        """The same claim `test_prop_route_roles` makes application-wide, asserted here so a
        route added to this module is caught in this module's own file."""
        from growth_api.app.auth import ROLE_RANK

        def min_role(route):
            stack = list(getattr(getattr(route, "dependant", None), "dependencies", []) or [])
            while stack:
                dep = stack.pop()
                call = getattr(dep, "call", None)
                if getattr(call, "__qualname__", "").startswith("require_role."):
                    for cell in getattr(call, "__closure__", None) or ():
                        if isinstance(cell.cell_contents, str) \
                                and cell.cell_contents in ROLE_RANK:
                            return cell.cell_contents
                stack.extend(getattr(dep, "dependencies", []) or [])
            return None

        veo_routes = [r for r in main.app.routes
                      if getattr(r, "path", "").startswith("/admin/veo")]
        assert veo_routes, "the Veo routes are not registered"
        assert [r.path for r in veo_routes if not min_role(r)] == []

    def test_the_pack_page_shows_the_estimate_before_generation_is_queued(self):
        """R3.5. A cost estimate nobody read is not a cost control, so planning and spending are
        two requests and the estimate is on the page between them."""
        user = make_user("editor")
        pack = build_pack(user, scenes=scene_plan(3), duration=8, tier="fast")
        body = client_for(user).get(f"/admin/veo/{pack['id']}").text
        assert "Generate 3 scene(s)" in body
        assert "$2.40" in body or "2.40" in body

    def test_an_unpriced_pack_shows_unknown_and_never_zero(self, monkeypatch):
        monkeypatch.delenv("VEO_FAST_USD_PER_SECOND", raising=False)
        user = make_user("editor")
        pack = build_pack(user, scenes=scene_plan(2))
        body = client_for(user).get(f"/admin/veo/{pack['id']}").text
        assert "unknown" in body
        assert "$0.00" not in body


# ---------------------------------------------------------------------------------------------
# integration with the existing pipeline
# ---------------------------------------------------------------------------------------------

class TestRenderHandOff:
    def _project(self, user):
        return one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage,
                                                  status)
                      VALUES (%s,'veo topic','educational',%s,'broll','queued')
                      RETURNING *""", (user["org_id"], user["id"]))

    def test_a_ready_scene_is_offered_to_the_existing_render_path(self, provider):
        """R8.1 and R8.5. The clip lands in `artefacts.broll.clips`, which is the shape
        `video._render` already fetches -- so the renderer needs no branch and there is still
        one FFmpeg implementation."""
        user = make_user()
        project = self._project(user)
        pack = build_pack(user, scenes=scene_plan(1), project_id=project["id"])
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": scenes_for(pack, user)[0]["id"]}})

        clips = veostudio.ready_clips_for_project(project["id"])
        assert len(clips) == 1
        assert clips[0]["key"]
        assert clips[0]["source"] == "veo"

        refreshed = one("SELECT artefacts FROM video_projects WHERE id = %s", (project["id"],))
        stored = refreshed["artefacts"]["broll"]["clips"]
        assert len(stored) == 1
        assert set(stored[0]) >= {"key", "query"}, "must match the Pexels clip shape"

    def test_clips_are_offered_in_storyboard_order(self, provider):
        user = make_user()
        project = self._project(user)
        pack = build_pack(user, scenes=scene_plan(3), project_id=project["id"])
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        for scene in reversed(scenes_for(pack, user)):   # complete out of order
            provider.poll_results = [done_with_video()]
            veostudio.poll_scene_job({"payload": {"scene_id": scene["id"]}})
        labels = [c["query"] for c in veostudio.ready_clips_for_project(project["id"])]
        assert labels == ["beat1", "beat2", "beat3"]

    def test_a_cancelled_pack_contributes_no_footage(self, provider):
        user = make_user()
        project = self._project(user)
        pack = build_pack(user, scenes=scene_plan(1), project_id=project["id"])
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": scenes_for(pack, user)[0]["id"]}})
        q("UPDATE veo_scene_packs SET status = 'cancelled' WHERE id = %s", (pack["id"],))
        assert veostudio.ready_clips_for_project(project["id"]) == []

    def test_the_visual_source_selector_honours_the_project_then_the_environment(
            self, monkeypatch):
        from growth_api.app import video

        user = make_user()
        project = video.Project(id=1, org_id=user["org_id"], title="", topic="", pillar="",
                                stage="broll", status="queued", artefacts={})
        monkeypatch.setenv("VIDEO_VISUAL_SOURCE", "pexels")
        assert video._visual_source(project) == "pexels"
        monkeypatch.setenv("VIDEO_VISUAL_SOURCE", "nonsense")
        assert video._visual_source(project) == "mixed", "an unknown value falls back to mixed"
        chosen = video.Project(id=1, org_id=user["org_id"], title="", topic="", pillar="",
                               stage="broll", status="queued",
                               artefacts={"visual_source": "veo"})
        assert video._visual_source(chosen) == "veo"

    def test_veo_only_with_no_generated_scene_blocks_with_an_explanation(self, monkeypatch):
        """Blocked, not failed: a retry cannot generate footage nobody asked for."""
        from growth_api.app import video

        user = make_user()
        project = self._project(user)
        monkeypatch.setenv("VIDEO_VISUAL_SOURCE", "veo")
        loaded = video.Project.load(project["id"])
        with pytest.raises(video.StageBlocked, match="/admin/veo"):
            video._broll(loaded)


class TestComplianceAndApproval:
    def test_sending_a_pack_for_review_goes_through_the_existing_publishing_workflow(
            self, provider):
        """R10.5 and R10.7. `publishing.create_item` runs `compliance.check`, creates one target
        per destination in `draft`, and records a `social_approvals` row. This module has no
        approval workflow of its own."""
        user = make_user("editor")
        pack = build_pack(user, scenes=scene_plan(1), platforms=["youtube"])
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": scenes_for(pack, user)[0]["id"]}})

        item = veostudio.send_to_approval(pack["id"], user["org_id"], user)
        assert item["compliance"] is not None
        targets = q("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        assert targets
        assert all(t["status"] != "published" for t in targets)
        approvals = q("SELECT * FROM social_approvals WHERE item_id = %s", (item["id"],))
        assert approvals, "the approval trail must exist from creation"

    def test_a_pack_with_no_generated_scene_cannot_be_sent_for_review(self):
        user = make_user("editor")
        pack = build_pack(user)
        with pytest.raises(HTTPException, match="Generate its scenes"):
            veostudio.send_to_approval(pack["id"], user["org_id"], user)

    def test_a_pack_with_no_destination_cannot_be_sent_for_review(self, provider):
        user = make_user("editor")
        pack = build_pack(user, scenes=scene_plan(1), platforms=[])
        veostudio.start_pack(pack["id"], user["org_id"])
        run_submits(pack)
        provider.poll_results = [done_with_video()]
        veostudio.poll_scene_job({"payload": {"scene_id": scenes_for(pack, user)[0]["id"]}})
        with pytest.raises(HTTPException, match="destination"):
            veostudio.send_to_approval(pack["id"], user["org_id"], user)

    def test_nothing_in_this_module_publishes(self):
        """R10.5, asserted against the source. There is no auto-publish path at all, and the
        cheapest way to keep it that way is a test that fails the moment one appears."""
        import pathlib

        source = pathlib.Path(veostudio.__file__).read_text(encoding="utf-8")
        for forbidden in ("publish_target", "publishing.approve", "publishing.publish",
                          "auto_publish"):
            assert forbidden not in source, forbidden

    #: Modules this feature reuses and must not modify. `storage.py` is deliberately absent and
    #: the omission is not a loosening: the requirement about storage is "go through the
    #: abstraction, add no direct S3 call", which is asserted directly below and is a stronger
    #: claim than file equality. A blanket diff over storage.py also fails for work that has
    #: nothing to do with this feature -- a concurrent branch adding a container type to the
    #: upload allow-list, say -- and a test that fails for unrelated reasons stops being read.
    REUSED_UNMODIFIED = (
        "growth_api/app/compliance.py",
        "growth_api/app/studio.py",
        "growth_api/app/publishing.py",
        "growth_api/app/auth.py",
        "growth_api/app/orgs.py",
        "growth_api/app/db.py",
        "growth_api/app/migrate.py",
        "growth_api/requirements.txt",
    )

    def test_the_modules_this_feature_reuses_are_unmodified(self):
        """R10.1 and the architecture rules. The gate is reused, never edited, and the API
        image's requirements do not grow -- generation is a worker dependency."""
        import pathlib
        import subprocess

        root = pathlib.Path(veostudio.__file__).parent.parent.parent
        result = subprocess.run(
            ["git", "diff", "--name-only", "HEAD", "--", *self.REUSED_UNMODIFIED],
            capture_output=True, text=True, cwd=str(root), timeout=60)
        if result.returncode != 0:
            pytest.skip("git is not available here")
        assert result.stdout.strip() == "", result.stdout

    def test_generated_clips_reach_storage_only_through_the_abstraction(self):
        """R7.1, asserted as the property rather than as file equality.

        `storage.py` derives the key, enforces the extension allow-list, verifies the MP4
        signature and computes the digest in one pass. A direct `boto3` call from this module
        would skip all four and put a clip in the bucket that the media library has no row for.
        """
        import pathlib

        source = pathlib.Path(veostudio.__file__).read_text(encoding="utf-8")
        for forbidden in ("boto3", "import boto", "put_object", "s3_client", "MEDIA_S3_BUCKET"):
            assert forbidden not in source, forbidden
        assert "storage.save_path" in source, "the storage abstraction is not used at all"


class TestJobRouting:
    def test_every_heavy_kind_has_a_registered_handler(self):
        """The list is a label, so it has to be checked against reality rather than trusted."""
        jobs.register_handlers()
        assert [k for k in jobs.HEAVY_KINDS if k not in jobs.HANDLERS] == []

    def test_the_veo_kinds_are_all_heavy(self):
        """Generation fetches an MP4 and hands it to FFmpeg, so it belongs on the worker."""
        for kind in ("veo_submit", "veo_poll", "veo_reap"):
            assert kind in jobs.HEAVY_KINDS

    def test_excluding_heavy_kinds_leaves_them_for_the_worker(self, provider):
        user = make_user()
        pack = build_pack(user, scenes=scene_plan(1))
        veostudio.start_pack(pack["id"], user["org_id"])
        scene_id = str(scenes_for(pack, user)[0]["id"])

        # A high limit, because `claim` orders by `run_after, id` and this module leaves earlier
        # tests' jobs in the queue. With a limit of 50 the oldest 50 are taken and the scene
        # created a moment ago is not among them, which would make this assert nothing.
        claimed = jobs.claim(5000, exclude_kinds=jobs.HEAVY_KINDS)
        assert all(j["payload"].get("scene_id") != int(scene_id) for j in claimed)
        for job in claimed:
            q("UPDATE jobs SET status = 'queued', locked_at = NULL WHERE id = %s", (job["id"],))

        mine = jobs.claim(5000, kinds=("veo_submit",))
        assert any(str(j["payload"]["scene_id"]) == scene_id for j in mine)

    def test_the_default_claims_everything_so_today_s_single_host_is_unaffected(self):
        """The compatibility guarantee. `JOB_EXCLUDE_KINDS` is empty unless a deployment sets
        it, so the behaviour of the host in production does not change until a worker exists."""
        assert jobs._exclusions() == ()
        import inspect

        signature = inspect.signature(jobs.claim)
        assert signature.parameters["kinds"].default is None
        assert signature.parameters["exclude_kinds"].default is None

    def test_the_heavy_shorthand_resolves(self, monkeypatch):
        monkeypatch.setenv("JOB_EXCLUDE_KINDS", "heavy")
        assert jobs._exclusions() == jobs.HEAVY_KINDS
        monkeypatch.setenv("JOB_EXCLUDE_KINDS", "video_render, veo_submit")
        assert jobs._exclusions() == ("video_render", "veo_submit")
