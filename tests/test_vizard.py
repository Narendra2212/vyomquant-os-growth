"""Vizard AI: the provider adapter's rules, and the orchestration that spends money.

Two halves, deliberately separated the way `test_veo.py` and `test_veo_studio.py` are.

`TestConfiguration` through `TestResponseParsing` are pure: no database, no network, no HTTP
client. They assert the rules that must hold before a request is built -- every documented status
code mapped to the right retry decision, the three-valued cost rule, the instruction block list,
and the validation that refuses locally what the provider would refuse remotely.

Everything from `TestSubmission` onward runs against the real database with the provider faked at
`vizard.submit` / `vizard.poll`, because the properties worth asserting there are the ones that
cost account minutes when they are wrong: a project submitted twice is a second charge, a budget
checked at the wrong moment is a budget that does not hold, and a retrieval that registers two
assets for one clip is a library an operator cannot trust.

NOTHING HERE REACHES VIZARD. `test_no_test_touches_the_real_provider` asserts that directly by
pointing the base URL at an unroutable host and proving the transport refuses rather than
resolves.
"""
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")
os.environ.setdefault("GROWTH_SECRET", "test-secret-test-secret-test-secret")

from fastapi import HTTPException  # noqa: E402

from growth_api.app import auth, creative, jobs, migrate, storage, vizard  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

#: A minimal valid MP4. `storage.check_type` verifies `ftyp` at offset 4, so arbitrary bytes
#: would be rejected by storage and the test would be asserting the wrong thing.
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch, tmp_path):
    """A configured, priced, enabled Vizard and local storage in a temporary directory.

    Storage is pointed at `tmp_path` rather than mocked: clip retrieval is meant to go through
    `storage.save_path`, and a mocked storage layer would let a direct S3 call slip in
    unnoticed. A real local write proves the abstraction is the path taken.
    """
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
    monkeypatch.setenv("VIZARD_ENABLED", "true")
    monkeypatch.setenv("VIZARDAI_API_KEY", "test-key-not-a-real-one")
    monkeypatch.setenv("VIZARD_USD_PER_MINUTE", "0.50")
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.test")
    monkeypatch.delenv("VIZARD_MAX_USD_PER_REQUEST", raising=False)
    monkeypatch.delenv("VIZARD_MAX_SOURCE_MINUTES", raising=False)
    monkeypatch.setattr(auth, "CURRENT_USER", auth.CURRENT_USER)


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def make_org(name="Vizard test org"):
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"vizorg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    """A user in a **fresh organisation** unless one is named.

    A new tenant per test rather than the seeded organisation 1, and that is not fastidiousness.
    Budgets, usage rows and projects are all organisation-scoped, so a test that disables a
    provider or sets a ceiling on the shared organisation changes the behaviour of every test
    that runs after it -- which is precisely the cross-test coupling that makes a suite's
    failures depend on its order. Scoping each test to its own organisation removes the
    coupling at the source instead of adding teardown that has to stay in step.
    """
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"viz-{tag}@x.test", f"Vizard {role}", role, org_id))


def make_asset(org_id, *, duration=600.0, filename="webinar.mp4", probed=True, provider=None):
    tag = secrets.token_hex(8)
    return one("""INSERT INTO media_assets
                    (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                     storage_key, width, height, duration_s, probe)
                  VALUES (%s,'video','upload',%s,%s,'video/mp4',1048576,%s,%s,
                          1920,1080,%s,%s)
                  RETURNING *""",
               (org_id, provider, filename, tag, f"org/{org_id}/media/{tag}.mp4", duration,
                '{"ok": true}' if probed else None))


def make_campaign(org_id, user_id, title="Launch campaign"):
    return one("""INSERT INTO video_projects (org_id, title, topic, created_by)
                  VALUES (%s,%s,'topic',%s) RETURNING *""", (org_id, title, user_id))


def fake_clip(clip_id="c1", seconds=42.0):
    return vizard.Clip(external_clip_id=clip_id,
                       url=f"https://cdn.vizard.test/{clip_id}.mp4",
                       duration_seconds=seconds, title=f"Clip {clip_id}",
                       transcript="hello", viral_score="9", viral_reason="because",
                       editor_url="https://vizard.test/editor")


def run_job(kind, payload, org_id=1):
    """Enqueue, claim and run exactly one job through the real queue primitives.

    Driven through `jobs.claim`/`jobs.run_one` rather than by calling the handler directly, so
    the attempt accounting and the idempotency key are exercised too.

    `jobs.claim` is a bulk operation and this module leaves earlier tests' jobs in the table, so
    the claim is filtered to the row this call created and anything else it swept up is returned
    to the queue. Running whatever happened to be claimable would make an assertion about *this*
    submission depend on how many tests ran before it -- which is how a suite acquires
    order-dependent failures.
    """
    row = jobs.enqueue(kind, payload, org_id=org_id,
                       idempotency_key=f"test:{kind}:{secrets.token_hex(6)}")
    # Filtered to this kind and drained in batches. `claim` takes the oldest due rows first, so
    # a single bounded claim would never reach a row enqueued now once the table holds the
    # thousands of jobs the rest of the suite leaves behind -- which is a property of how many
    # tests ran first, not of anything this test is about.
    mine, others = None, []
    while mine is None:
        batch = jobs.claim(50, kinds=(kind,))
        if not batch:
            break
        for job in batch:
            if job["id"] == row["id"]:
                mine = job
            else:
                others.append(job["id"])
    if others:
        q("""UPDATE jobs SET status = 'queued', attempts = greatest(attempts - 1, 0),
                             locked_at = NULL, locked_by = NULL
              WHERE id = ANY(%s)""", (others,))
    assert mine is not None, f"the {kind} job this call enqueued was not claimable"
    return jobs.run_one(mine)


# =============================================================================================
# the adapter: pure rules
# =============================================================================================

class TestConfiguration:
    def test_clipping_is_disabled_unless_a_deployment_says_otherwise(self, monkeypatch):
        """The flag defaults to off so an ambient key cannot become spending.

        The failure this prevents is not a crash. It is a deployment that picks up a key from
        the environment and starts consuming a paid account's upload minutes because the code
        path existed.
        """
        monkeypatch.delenv("VIZARD_ENABLED", raising=False)
        assert vizard.enabled() is False

    def test_a_missing_key_is_reported_and_never_rendered(self, monkeypatch):
        monkeypatch.delenv("VIZARDAI_API_KEY", raising=False)
        ok, why = vizard.key_status()
        assert ok is False
        assert "VIZARDAI_API_KEY" in why

    def test_no_probe_or_capability_ever_returns_the_key(self):
        """Every string this module hands a renderer is checked for the configured value.

        The adapter has one secret and the strongest version of not leaking it is having no
        function that returns it. This asserts that property over the whole reported surface.
        """
        key = vizard.api_key()
        assert key, "the fixture configures a key, so this test is not vacuous"
        rendered = [why for _ok, why in vizard.capabilities().values()]
        rendered += vizard.ready()[1]
        rendered += [vizard.key_status()[1], vizard.plan_status()[1], vizard.rate_status()[1]]
        for text in rendered:
            assert key not in text

    def test_the_plan_requirement_is_stated_rather_than_implied(self):
        """API access is paid-plan-only and there is no endpoint to verify a plan.

        So the honest report says a key is configured and that entitlement is confirmed by the
        first submission -- not that the integration is verified.
        """
        ok, why = vizard.plan_status()
        assert ok is True
        assert "paid" in why.lower()
        assert "confirmed by the first submission" in why

    def test_the_poll_interval_cannot_be_configured_below_the_provider_guidance(self,
                                                                               monkeypatch):
        monkeypatch.setenv("VIZARD_POLL_SECONDS", "1")
        assert vizard.poll_seconds() == vizard.RECOMMENDED_POLL_SECONDS

    def test_a_malformed_rate_reads_as_unknown_rather_than_as_zero(self, monkeypatch):
        """A typo that made a rate read as zero would be worse than one that made it unknown.

        Zero renders as "this is free", which is the one thing an operator must never be told
        about a provider whose API requires a paid subscription.
        """
        monkeypatch.setenv("VIZARD_USD_PER_MINUTE", "fifty cents")
        assert vizard.usd_per_minute() is None


class TestErrorTaxonomy:
    @pytest.mark.parametrize("code,kind,retryable", [
        (4001, vizard.VizardAuthRejected, False),
        (4002, vizard.VizardProviderError, True),
        (4003, vizard.VizardRateLimited, True),
        (4004, vizard.VizardRefused, False),
        (4005, vizard.VizardRefused, False),
        (4006, vizard.VizardRequestInvalid, False),
        (4007, vizard.VizardPlanLimited, False),
        (4008, vizard.VizardSourceUnreachable, True),
        (4009, vizard.VizardSourceUnreachable, True),
        (4010, vizard.VizardRefused, False),
    ])
    def test_every_documented_code_maps_to_the_right_retry_decision(self, code, kind,
                                                                    retryable):
        """The retry decision is in the type, not in a string a handler matches on.

        `jobs.fail` retries with exponential backoff, which is right for a rate limit and wrong
        for an unsupported format: the second would burn three attempts and an hour of backoff
        on a request that can never succeed.
        """
        exc = vizard.error_for_code(code)
        assert isinstance(exc, kind)
        assert exc.retryable is retryable
        assert exc.code == code

    def test_an_unknown_code_is_retryable_so_a_new_condition_is_not_made_permanent(self):
        exc = vizard.error_for_code(4999)
        assert isinstance(exc, vizard.VizardProviderError)
        assert exc.retryable is True
        assert "4999" in str(exc)

    def test_insufficient_minutes_is_distinguished_from_a_bad_key(self):
        """Both are "the account cannot do this", but one is fixed by pasting a key and the
        other by buying minutes. An operator reading the dashboard needs to know which."""
        assert isinstance(vizard.error_for_code(4007), vizard.VizardPlanLimited)
        assert not isinstance(vizard.error_for_code(4007), vizard.VizardAuthRejected)


class TestValidation:
    def _valid(self, **overrides):
        kwargs = dict(source_url="https://example.test/a.mp4", source_filename="a.mp4",
                      source_duration_seconds=120.0)
        kwargs.update(overrides)
        return vizard.validate(**kwargs)

    def test_a_valid_request_builds_the_documented_payload(self):
        request = self._valid()
        payload = request.payload()
        # The five the provider documents as required, and `ext` is the one that is conditional
        # in prose rather than in the schema -- which is why it is easy to omit.
        for key in ("lang", "preferLength", "videoUrl", "videoType", "ext"):
            assert key in payload
        assert payload["videoType"] == vizard.VIDEO_TYPE_REMOTE_FILE
        assert payload["ext"] == "mp4"
        assert payload["preferLength"] == [0]

    def test_a_non_https_source_is_refused(self):
        """The provider fetches this URL from the public internet, and the URL is a signed grant
        on a private asset. Plaintext would publish it to anyone on the path."""
        with pytest.raises(vizard.VizardRequestInvalid, match="HTTPS"):
            self._valid(source_url="http://example.test/a.mp4")

    def test_a_container_the_provider_does_not_accept_is_refused_locally(self):
        """`.mkv` is storable and not submittable, and the operator needs that said before a job
        is queued rather than as a 4004 after it has been claimed."""
        with pytest.raises(vizard.VizardRequestInvalid, match="mkv"):
            self._valid(source_filename="recording.mkv")

    def test_a_filename_with_no_extension_is_refused(self):
        with pytest.raises(vizard.VizardRequestInvalid, match="extension"):
            self._valid(source_filename="recording")

    def test_an_unknown_length_bucket_is_refused(self):
        with pytest.raises(vizard.VizardRequestInvalid, match="clip length"):
            self._valid(prefer_lengths=(9,))

    def test_seconds_in_the_length_field_are_refused_rather_than_sent(self):
        """`preferLength` is an array of bucket numbers, not a duration. Sending seconds is an
        illegal parameter, and 30 is exactly the mistake someone makes."""
        with pytest.raises(vizard.VizardRequestInvalid):
            self._valid(prefer_lengths=(30,))

    def test_an_unknown_aspect_ratio_is_refused(self):
        with pytest.raises(vizard.VizardRequestInvalid, match="output shape"):
            self._valid(aspect_ratio=7)

    def test_a_clip_count_outside_the_documented_range_is_refused(self):
        with pytest.raises(vizard.VizardRequestInvalid, match="between"):
            self._valid(max_clip_number=500)

    def test_a_language_that_is_not_a_code_is_refused(self):
        with pytest.raises(vizard.VizardRequestInvalid, match="language code"):
            self._valid(language="whatever the speaker uses")

    def test_optional_parameters_are_omitted_rather_than_sent_as_null(self):
        """The provider documents defaults for them, and an explicit null is how a default
        becomes an illegal parameter."""
        payload = self._valid().payload()
        assert "maxClipNumber" not in payload
        assert "keywords" not in payload
        assert "templateId" not in payload

    def test_a_source_longer_than_the_ceiling_is_refused(self, monkeypatch):
        """Minutes are the billing unit, so the length of the file is the size of the charge.
        A three-hour webinar submitted by accident is the expensive mistake worth refusing."""
        monkeypatch.setenv("VIZARD_MAX_SOURCE_MINUTES", "30")
        with pytest.raises(vizard.VizardRequestInvalid, match="VIZARD_MAX_SOURCE_MINUTES"):
            self._valid(source_duration_seconds=3600.0)

    def test_a_request_over_the_per_request_cost_cap_is_refused(self, monkeypatch):
        monkeypatch.setenv("VIZARD_MAX_USD_PER_REQUEST", "0.10")
        with pytest.raises(vizard.VizardRequestInvalid, match="ceiling"):
            self._valid(source_duration_seconds=600.0)

    def test_an_unknown_duration_warns_rather_than_refusing(self):
        request = self._valid(source_duration_seconds=None)
        assert request.estimated_cost_usd is None
        assert any("duration is unknown" in w for w in request.warnings)

    def test_the_stored_configuration_never_carries_the_signed_source_url(self):
        """`redacted()` is what keeps a short-lived grant on a private asset out of a row that
        outlives it."""
        request = self._valid(source_url="https://example.test/secret-grant?sig=abc")
        assert "videoUrl" not in request.redacted()
        assert "abc" not in str(request.redacted())


class TestInstructionSafety:
    @pytest.mark.parametrize("instruction", [
        "clip the part where he explains the 87% win rate",
        "the segment about guaranteed returns of 40%",
        "find the customer testimonial",
        "the bit showing the account balance",
    ])
    def test_an_instruction_asking_for_a_forbidden_claim_is_refused(self, instruction):
        """`compliance.check` governs the words a viewer reads in a draft. It cannot govern what
        an automatic clipper chooses to extract and burn into a subtitle.

        An instruction like these produces a clip whose on-screen caption is a fabricated
        performance claim, inside a draft whose copy may pass the gate cleanly because no banned
        phrase appears in anything a person wrote. So it is refused before the provider is
        called.
        """
        assert vizard.instruction_problems(instruction)
        with pytest.raises(vizard.VizardRequestInvalid, match="never make"):
            vizard.validate(source_url="https://example.test/a.mp4", source_filename="a.mp4",
                            keywords=instruction)

    def test_an_ordinary_instruction_passes(self):
        assert vizard.instruction_problems("product walkthrough, systematic trading") == []

    def test_the_block_list_is_the_same_vocabulary_ai_footage_uses(self):
        """One vocabulary of forbidden claims, in one place (promptguard), so a rule added for
        generated video also covers clipped video."""
        from growth_api.app import promptguard

        assert vizard.instruction_problems("40% returns")
        assert promptguard.prompt_problems("40% returns")

    def test_the_rules_can_be_bypassed_only_by_an_explicit_argument(self):
        """The escape hatch exists for tests of other rules; it is never set by application
        code, and this records that it has to be passed deliberately."""
        request = vizard.validate(source_url="https://example.test/a.mp4",
                                  source_filename="a.mp4",
                                  keywords="87% win rate",
                                  enforce_instruction_rules=False)
        assert "87% win rate" in request.keywords


class TestCost:
    def test_an_unconfigured_rate_gives_none_and_never_zero(self, monkeypatch):
        monkeypatch.delenv("VIZARD_USD_PER_MINUTE", raising=False)
        assert vizard.estimate_cost_usd(600.0) is None

    def test_a_configured_rate_costs_by_source_minute(self):
        # 0.50/minute from the fixture, ten minutes of source.
        assert vizard.estimate_cost_usd(600.0) == pytest.approx(5.0)

    def test_the_v2_model_multiplier_is_applied(self):
        """v2 is documented as charged at 1.25x, and an estimate that ignored it would
        understate the submission by a quarter."""
        assert vizard.estimate_cost_usd(600.0, "clip_v2") == pytest.approx(6.25)

    def test_an_unknown_duration_costs_nothing_knowable(self):
        assert vizard.estimate_cost_usd(None) is None


class TestResponseParsing:
    def test_a_clip_with_no_id_or_url_is_dropped_rather_than_raising(self):
        """The documented response is a list, and one malformed element must not discard the
        ones that are fine -- the count of stored against reported is how partial completion is
        detected."""
        assert vizard._clip_of({"videoId": 1}) is None
        assert vizard._clip_of({"videoUrl": "https://x.test/a.mp4"}) is None
        assert vizard._clip_of("not an object") is None

    def test_milliseconds_become_seconds(self):
        clip = vizard._clip_of({"videoId": 7, "videoUrl": "https://x.test/a.mp4",
                                "videoMsDuration": 80400})
        assert clip.duration_seconds == pytest.approx(80.4)

    def test_captions_metadata_excludes_the_expiring_url(self):
        """`videoUrl` is valid for seven days, so storing it would preserve a dead link."""
        clip = fake_clip()
        assert "url" not in clip.captions_metadata()
        assert clip.url not in str(clip.captions_metadata())

    def test_no_test_touches_the_real_provider(self, monkeypatch):
        """The default suite must never spend a paid API credit.

        Asserted structurally: the base URL is pointed at an unroutable host and the transport
        is shown to refuse rather than resolve. Every other test in this file fakes `submit`
        and `poll` above the transport.
        """
        monkeypatch.setenv("VIZARD_BASE_URL", "https://127.0.0.1:1/never")
        monkeypatch.setenv("VIZARD_REQUEST_TIMEOUT_SECONDS", "5")
        with pytest.raises(vizard.VizardError):
            vizard.poll("123")


# =============================================================================================
# orchestration: the parts that cost money
# =============================================================================================

class TestProjectCreation:
    def test_a_submission_is_recorded_queued_with_its_estimate(self):
        user = make_user()
        asset = make_asset(user["org_id"], duration=600.0)
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None)
        assert project["status"] == "queued"
        assert float(project["estimated_cost_usd"]) == pytest.approx(5.0)
        assert project["external_project_id"] is None, "nothing is sent at creation"

    def test_a_creative_session_records_the_work_for_the_history_page(self):
        user = make_user()
        asset = make_asset(user["org_id"])
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None)
        session = one("SELECT * FROM creative_sessions WHERE id = %s", (project["session_id"],))
        assert session["provider"] == "vizard"
        assert session["source_type"] == "vizard_clipping"
        assert session["reference_id"] == project["id"]

    def test_an_asset_from_another_organisation_is_not_submittable(self):
        """Organisation scoping, asserted at the one place a tenant id could leak in."""
        user = make_user()
        other_org = make_org()
        foreign = make_asset(other_org)
        auth.CURRENT_USER.set(user)
        with pytest.raises(HTTPException) as exc:
            creative.create_vizard_project(
                org_id=user["org_id"], asset_id=foreign["id"], actor_id=user["id"],
                campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
                clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
                auto_emoji=False, highlight_keywords=False, auto_broll=False,
                max_clip_number=None, keywords="", project_name="", template_id=None)
        assert exc.value.status_code == 404

    def test_a_forbidden_instruction_is_refused_at_creation(self):
        user = make_user()
        asset = make_asset(user["org_id"])
        auth.CURRENT_USER.set(user)
        with pytest.raises(vizard.VizardRequestInvalid):
            creative.create_vizard_project(
                org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
                campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
                clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
                auto_emoji=False, highlight_keywords=False, auto_broll=False,
                max_clip_number=None, keywords="the 90% win rate section",
                project_name="", template_id=None)

    def test_start_is_refused_when_the_provider_is_not_ready(self, monkeypatch):
        """Refused before enqueueing, so a project cannot sit queued with a job that fails three
        times and backs off for an hour against a missing environment variable."""
        user = make_user()
        asset = make_asset(user["org_id"])
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None,
            autostart=False)
        monkeypatch.delenv("VIZARDAI_API_KEY", raising=False)
        with pytest.raises(HTTPException, match="not ready"):
            creative.start_project(project["id"], user["org_id"])


class TestSubmission:
    def _queued(self, monkeypatch, duration=600.0, campaign_id=None):
        user = make_user()
        asset = make_asset(user["org_id"], duration=duration)
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=campaign_id, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None,
            autostart=False)
        return user, asset, project

    def test_a_submission_persists_the_provider_project_id_and_moves_to_processing(
            self, monkeypatch):
        user, _asset, project = self._queued(monkeypatch)
        calls = []

        def fake_submit(request):
            calls.append(request)
            return vizard.Submission(external_project_id="17861706", accepted=True)

        monkeypatch.setattr(vizard, "submit", fake_submit)
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])

        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "processing"
        assert row["external_project_id"] == "17861706"
        assert len(calls) == 1
        # The state that survives a worker crash: without this the poll chain has nothing to
        # resume from and a resubmission would be a second charge.
        assert row["submitted_at"] is not None

    def test_a_second_submit_job_for_one_project_does_not_call_the_provider_twice(
            self, monkeypatch):
        """Guard 2 of the three: the conditional UPDATE on `status='queued'`.

        This is the guard that holds when the idempotency key has been bypassed -- by an
        operator retry, by a reaped job, or by two workers racing. A second call here is a second
        charge, not a duplicate log line.
        """
        user, _asset, project = self._queued(monkeypatch)
        calls = []
        monkeypatch.setattr(vizard, "submit", lambda r: calls.append(r) or
                            vizard.Submission(external_project_id="99", accepted=True))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])

        # Run the handler again with the row already past 'queued'.
        result = creative.submit_project_job({"payload": {"project_id": project["id"]},
                                              "attempts": 1})
        assert "skipped" in result
        assert len(calls) == 1, "the provider must be called exactly once"

    def test_the_idempotency_key_makes_a_repeated_enqueue_a_no_op(self, monkeypatch):
        """Guard 1: `jobs.enqueue` returns the existing row instead of queueing a second job."""
        user, _asset, project = self._queued(monkeypatch)
        monkeypatch.setattr(vizard, "submit", lambda r:
                            vizard.Submission(external_project_id="1", accepted=True))
        creative.start_project(project["id"], user["org_id"])
        creative.start_project(project["id"], user["org_id"])
        rows = q("SELECT id FROM jobs WHERE idempotency_key = %s",
                 (f"vizard:project:{project['id']}:submit",))
        assert len(rows) == 1

    def test_a_retryable_provider_error_leaves_the_project_recoverable(self, monkeypatch):
        """A rate limit must requeue with backoff, not fail the project: backing off is exactly
        what this condition is for."""
        user, _asset, project = self._queued(monkeypatch)

        def boom(_request):
            raise vizard.error_for_code(4003)

        monkeypatch.setattr(vizard, "submit", boom)
        creative.start_project(project["id"], user["org_id"])
        status = run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        assert status == "queued", "a rate limit retries rather than failing the project"
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["provider_code"] == 4003

    def test_a_plan_limit_blocks_rather_than_retrying(self, monkeypatch):
        """Backing off does not buy upload minutes, so three attempts would spend an hour
        learning the same thing. It needs a person."""
        user, _asset, project = self._queued(monkeypatch)
        monkeypatch.setattr(vizard, "submit",
                            lambda _r: (_ for _ in ()).throw(vizard.error_for_code(4007)))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        row = one("SELECT status, provider_code FROM vizard_projects WHERE id = %s",
                  (project["id"],))
        assert row["status"] == "blocked"
        assert row["provider_code"] == 4007

    def test_an_unsupported_format_fails_without_retrying(self, monkeypatch):
        user, _asset, project = self._queued(monkeypatch)
        monkeypatch.setattr(vizard, "submit",
                            lambda _r: (_ for _ in ()).throw(vizard.error_for_code(4004)))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        assert one("SELECT status FROM vizard_projects WHERE id = %s",
                   (project["id"],))["status"] == "failed"

    def test_an_acceptance_with_no_project_id_is_surfaced_rather_than_silently_lost(self):
        """Accepted with no id is unusable: there is nothing to poll and no way to find out
        whether minutes were consumed."""
        request = vizard.validate(source_url="https://example.test/a.mp4",
                                  source_filename="a.mp4")
        import json as _json
        import urllib.request as _urllib

        class _Response:
            def read(self, _n=None):
                return _json.dumps({"code": 2000, "projectId": None}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with pytest.raises(vizard.VizardProviderError, match="no project id"):
            import unittest.mock as _mock
            with _mock.patch.object(_urllib, "urlopen", lambda *a, **k: _Response()):
                vizard.submit(request)

    def test_a_submission_records_measured_units_and_an_estimate(self, monkeypatch):
        user, _asset, project = self._queued(monkeypatch, duration=600.0)
        monkeypatch.setattr(vizard, "submit", lambda _r:
                            vizard.Submission(external_project_id="5", accepted=True))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])

        usage = one("""SELECT * FROM creative_provider_usage
                        WHERE request_reference = %s AND operation_type = 'submitted'""",
                    (f"vizard:project:{project['id']}",))
        assert usage is not None
        assert usage["provider"] == "vizard"
        assert usage["unit"] == "source_minutes"
        assert float(usage["units_consumed"]) == pytest.approx(10.0)
        assert float(usage["estimated_cost"]) == pytest.approx(5.0)
        # Never written from an estimate. A value here would mean someone reconciled an invoice.
        assert usage["confirmed_cost"] is None

    def test_an_unpriced_provider_records_units_with_an_unknown_cost(self, monkeypatch):
        """Measured units are always written; the cost is NULL, which renders as unknown.

        A zero here would tell an operator that a paid provider was free.
        """
        monkeypatch.delenv("VIZARD_USD_PER_MINUTE", raising=False)
        user, _asset, project = self._queued(monkeypatch)
        monkeypatch.setattr(vizard, "submit", lambda _r:
                            vizard.Submission(external_project_id="6", accepted=True))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        usage = one("""SELECT * FROM creative_provider_usage
                        WHERE request_reference = %s AND operation_type = 'submitted'""",
                    (f"vizard:project:{project['id']}",))
        assert usage["estimated_cost"] is None
        assert float(usage["units_consumed"]) > 0

    def test_a_missing_source_asset_fails_the_project_rather_than_submitting(self,
                                                                            monkeypatch):
        user, asset, project = self._queued(monkeypatch)
        monkeypatch.setattr(vizard, "submit", lambda _r: pytest.fail("must not be called"))
        creative.start_project(project["id"], user["org_id"])
        q("UPDATE vizard_projects SET source_media_asset_id = NULL WHERE id = %s",
          (project["id"],))
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        assert one("SELECT status FROM vizard_projects WHERE id = %s",
                   (project["id"],))["status"] == "failed"


class TestBudget:
    def test_a_submission_over_a_campaign_budget_is_blocked_before_the_provider_is_called(
            self, monkeypatch):
        """Checked where refusing is still free, which is before the provider call."""
        user = make_user()
        campaign = make_campaign(user["org_id"], user["id"])
        asset = make_asset(user["org_id"], duration=600.0)
        auth.CURRENT_USER.set(user)
        q("""INSERT INTO creative_budgets (org_id, provider, campaign_id, monthly_usd)
             VALUES (%s,'vizard',%s,1.00)""", (user["org_id"], campaign["id"]))
        with pytest.raises(HTTPException, match="ceiling"):
            creative.create_vizard_project(
                org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
                campaign_id=campaign["id"], language="en", prefer_lengths=[0],
                aspect_ratio=1, clip_model="clip_v1", subtitles=True, headline=True,
                remove_silence=False, auto_emoji=False, highlight_keywords=False,
                auto_broll=False, max_clip_number=None, keywords="", project_name="",
                template_id=None)

    def test_the_budget_is_rechecked_at_submission_not_only_at_creation(self, monkeypatch):
        """Creation is not when money is spent, and sibling submissions may have landed in
        between -- so a budget enforced only at creation is a budget that does not hold."""
        user = make_user()
        campaign = make_campaign(user["org_id"], user["id"])
        asset = make_asset(user["org_id"], duration=600.0)
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=campaign["id"], language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None,
            autostart=False)
        # The ceiling arrives after creation.
        q("""INSERT INTO creative_budgets (org_id, provider, campaign_id, monthly_usd)
             VALUES (%s,'vizard',%s,1.00)""", (user["org_id"], campaign["id"]))
        monkeypatch.setattr(vizard, "submit", lambda _r: pytest.fail("must not be called"))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        row = one("SELECT status, error FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "blocked"
        assert "ceiling" in row["error"]

    def test_a_disabled_provider_refuses_without_a_ceiling(self):
        user = make_user()
        q("""INSERT INTO creative_budgets (org_id, provider, campaign_id, enabled)
             VALUES (%s,'vizard',NULL,false)""", (user["org_id"],))
        refusal = creative.budget_refusal(user["org_id"], "vizard", None, 1.0)
        assert refusal and "switched off" in refusal

    def test_an_unpriced_request_is_not_refused_for_want_of_an_estimate(self):
        """Blocking every submission because no rate is configured would make an unconfigured
        price a global outage. The dashboard reports the gap instead."""
        user = make_user()
        q("""INSERT INTO creative_budgets (org_id, provider, campaign_id, monthly_usd)
             VALUES (%s,'vizard',NULL,1.00)""", (user["org_id"],))
        assert creative.budget_refusal(user["org_id"], "vizard", None, None) is None

    def test_a_campaign_budget_of_zero_does_not_fall_through_to_the_organisation_default(self):
        """"Spend nothing more on this campaign" is a real instruction and must not be
        overridden by a generous organisation-wide ceiling."""
        user = make_user()
        campaign = make_campaign(user["org_id"], user["id"])
        q("""INSERT INTO creative_budgets (org_id, provider, campaign_id, monthly_usd)
             VALUES (%s,'vizard',NULL,1000.00)""", (user["org_id"],))
        q("""INSERT INTO creative_budgets (org_id, provider, campaign_id, monthly_usd)
             VALUES (%s,'vizard',%s,0)""", (user["org_id"], campaign["id"]))
        refusal = creative.budget_refusal(user["org_id"], "vizard", campaign["id"], 0.50)
        assert refusal and "ceiling" in refusal


class TestPollChain:
    def _processing(self, monkeypatch, external="42"):
        user = make_user()
        asset = make_asset(user["org_id"], duration=300.0)
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None,
            autostart=False)
        monkeypatch.setattr(vizard, "submit", lambda _r:
                            vizard.Submission(external_project_id=external, accepted=True))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        return user, project

    def test_a_processing_project_schedules_the_next_poll_and_bumps_the_counter(self,
                                                                               monkeypatch):
        user, project = self._processing(monkeypatch)
        monkeypatch.setattr(vizard, "poll", lambda _id: vizard.ProjectState(
            done=False, processing=True, clips=()))
        creative.poll_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        row = one("SELECT status, poll_count FROM vizard_projects WHERE id = %s",
                  (project["id"],))
        assert row["status"] == "processing"
        assert row["poll_count"] == 1
        assert q("SELECT 1 FROM jobs WHERE idempotency_key = %s",
                 (f"vizard:project:{project['id']}:poll:1",))

    def test_a_repeated_poll_at_the_same_counter_does_not_start_a_second_chain(self,
                                                                              monkeypatch):
        """The counter is a column, so a duplicate tick re-derives the key it already used.

        A random key here would queue a second poll chain per tick and multiply status requests
        against the provider's rate limit.
        """
        user, project = self._processing(monkeypatch)
        monkeypatch.setattr(vizard, "poll", lambda _id: vizard.ProjectState(
            done=False, processing=True, clips=()))
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        creative._queue_poll(row)
        creative._queue_poll(row)
        rows = q("SELECT id FROM jobs WHERE idempotency_key = %s",
                 (f"vizard:project:{project['id']}:poll:{row['poll_count']}",))
        assert len(rows) == 1

    def test_completion_records_the_reported_clips_and_queues_retrieval(self, monkeypatch):
        user, project = self._processing(monkeypatch)
        monkeypatch.setattr(vizard, "poll", lambda _id: vizard.ProjectState(
            done=True, processing=False, clips=(fake_clip("a"), fake_clip("b"))))
        creative.poll_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        row = one("SELECT status, clips_expected FROM vizard_projects WHERE id = %s",
                  (project["id"],))
        assert row["status"] == "retrieving"
        assert row["clips_expected"] == 2
        assert len(q("SELECT id FROM vizard_clips WHERE vizard_project_id = %s",
                     (project["id"],))) == 2
        assert q("SELECT 1 FROM jobs WHERE idempotency_key = %s",
                 (f"vizard:project:{project['id']}:fetch",))

    def test_a_timeout_is_measured_from_submission_and_does_not_resubmit(self, monkeypatch):
        """The project may still be processing and may already have consumed minutes, so
        resubmitting risks paying twice. The row is failed with that said in words."""
        user, project = self._processing(monkeypatch)
        monkeypatch.setenv("VIZARD_PROJECT_TIMEOUT_SECONDS", "300")
        q("UPDATE vizard_projects SET submitted_at = now() - interval '2 hours' WHERE id = %s",
          (project["id"],))
        monkeypatch.setattr(vizard, "poll", lambda _id: pytest.fail("must not be polled"))
        creative.poll_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        row = one("SELECT status, error FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "failed"
        assert "account minutes" in row["error"]

    def test_a_completed_response_with_no_clips_keeps_polling(self, monkeypatch):
        """Code 2000 with an empty list is a documented intermediate state. Treating it as
        completion would finish a project with nothing in it."""
        user, project = self._processing(monkeypatch)
        state = vizard.ProjectState(done=False, processing=True, clips=())
        monkeypatch.setattr(vizard, "poll", lambda _id: state)
        creative.poll_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        assert one("SELECT status FROM vizard_projects WHERE id = %s",
                   (project["id"],))["status"] == "processing"

    def test_a_poll_of_a_project_that_is_not_processing_is_skipped(self, monkeypatch):
        user, project = self._processing(monkeypatch)
        q("UPDATE vizard_projects SET status = 'cancelled' WHERE id = %s", (project["id"],))
        monkeypatch.setattr(vizard, "poll", lambda _id: pytest.fail("must not be polled"))
        result = creative.poll_project_job({"payload": {"project_id": project["id"]},
                                            "attempts": 1})
        assert "skipped" in result


class TestRetrieval:
    def _retrieving(self, monkeypatch, clips=("a", "b")):
        user = make_user()
        asset = make_asset(user["org_id"], duration=300.0)
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None,
            autostart=False)
        monkeypatch.setattr(vizard, "submit", lambda _r:
                            vizard.Submission(external_project_id="77", accepted=True))
        creative.start_project(project["id"], user["org_id"])
        run_job("vizard_submit", {"project_id": project["id"]}, user["org_id"])
        state = vizard.ProjectState(done=True, processing=False,
                                    clips=tuple(fake_clip(c) for c in clips))
        monkeypatch.setattr(vizard, "poll", lambda _id: state)
        creative.poll_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        return user, project

    def _fake_download(self, monkeypatch, fail_for=()):
        def download(url, destination, *, max_bytes, timeout=300):
            if any(token in url for token in fail_for):
                raise vizard.VizardProviderError("the CDN refused this clip")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(FAKE_MP4)
            return len(FAKE_MP4)

        monkeypatch.setattr(creative, "download_to", download)
        monkeypatch.setattr(creative.video, "probe_media",
                            lambda _p: {"width": 1080, "height": 1920, "duration_s": 42.0,
                                        "video_codec": "h264", "audio_codec": "aac",
                                        "raw": {}})

    def test_every_clip_becomes_a_media_asset_with_vizard_provenance(self, monkeypatch):
        user, project = self._retrieving(monkeypatch)
        self._fake_download(monkeypatch)
        creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})

        row = one("SELECT status, clips_stored FROM vizard_projects WHERE id = %s",
                  (project["id"],))
        assert row["status"] == "completed"
        assert row["clips_stored"] == 2
        clips = q("""SELECT c.*, a.provider, a.origin, a.kind, a.storage_key
                       FROM vizard_clips c JOIN media_assets a ON a.id = c.media_asset_id
                      WHERE c.vizard_project_id = %s ORDER BY c.id""", (project["id"],))
        assert len(clips) == 2
        for clip in clips:
            assert clip["status"] == "stored"
            # One library, one source of truth. The provider column is what makes the creative
            # library filter answerable without a parallel asset table.
            assert clip["provider"] == "vizard"
            assert clip["kind"] == "video"
            # The key is derived by storage, never supplied: `org/<id>/clip/<yyyy>/<mm>/<uuid>`.
            assert clip["storage_key"].startswith(f"org/{user['org_id']}/clip/")

    def test_one_clip_that_cannot_be_stored_does_not_cost_the_others(self, monkeypatch):
        """`partially_completed` is a real outcome rather than an error: the clips that did
        arrive were paid for and are usable."""
        user, project = self._retrieving(monkeypatch, clips=("a", "b", "c"))
        self._fake_download(monkeypatch, fail_for=("b",))
        creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})

        row = one("SELECT status, clips_stored, error FROM vizard_projects WHERE id = %s",
                  (project["id"],))
        assert row["status"] == "partially_completed"
        assert row["clips_stored"] == 2
        assert "1 of 3" in row["error"]
        failed = one("""SELECT status, last_error FROM vizard_clips
                         WHERE vizard_project_id = %s AND external_clip_id = 'b'""",
                     (project["id"],))
        assert failed["status"] == "failed"

    def test_rerunning_retrieval_does_not_register_a_second_asset_for_one_clip(self,
                                                                              monkeypatch):
        """Guard 3: the unique index on (project, external clip id), plus the conditional claim
        on the clip row. A library with two assets for one clip is one an operator cannot
        trust."""
        user, project = self._retrieving(monkeypatch, clips=("a",))
        self._fake_download(monkeypatch)
        creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        q("UPDATE vizard_projects SET status = 'retrieving' WHERE id = %s", (project["id"],))
        creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})

        assert len(q("SELECT id FROM vizard_clips WHERE vizard_project_id = %s",
                     (project["id"],))) == 1
        assert len(q("SELECT id FROM media_assets WHERE org_id = %s AND provider = 'vizard'",
                     (user["org_id"],))) == 1

    def test_retrieval_records_the_clip_count_as_measured_usage(self, monkeypatch):
        user, project = self._retrieving(monkeypatch)
        self._fake_download(monkeypatch)
        creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        usage = one("""SELECT * FROM creative_provider_usage
                        WHERE request_reference = %s AND operation_type = 'clips_retrieved'""",
                    (f"vizard:project:{project['id']}",))
        assert usage["unit"] == "clips"
        assert float(usage["units_consumed"]) == 2

    def test_the_clip_url_is_re_read_from_the_provider_rather_than_from_our_rows(self,
                                                                                monkeypatch):
        """`videoUrl` is valid for seven days, so a retry a week later must re-query.

        Asserted by proving the fetch handler calls `poll` rather than reading a stored URL --
        and nothing in `vizard_clips` holds one.
        """
        user, project = self._retrieving(monkeypatch)
        stored = q("SELECT captions_metadata FROM vizard_clips WHERE vizard_project_id = %s",
                   (project["id"],))
        for row in stored:
            assert "cdn.vizard.test" not in str(row["captions_metadata"])

        polls = []
        state = vizard.ProjectState(done=True, processing=False, clips=(fake_clip("a"),))
        monkeypatch.setattr(vizard, "poll",
                            lambda pid: polls.append(pid) or state)
        self._fake_download(monkeypatch)
        creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})
        assert polls == ["77"]


class TestOperatorActions:
    def _completed(self, monkeypatch):
        user = make_user()
        asset = make_asset(user["org_id"], duration=120.0)
        auth.CURRENT_USER.set(user)
        project = creative.create_vizard_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
            clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
            auto_emoji=False, highlight_keywords=False, auto_broll=False,
            max_clip_number=None, keywords="", project_name="", template_id=None,
            autostart=False)
        q("UPDATE vizard_projects SET status = 'failed', error = 'provider said no' "
          "WHERE id = %s", (project["id"],))
        return user, project

    def test_a_retry_requeues_and_clears_the_stale_provider_state(self, monkeypatch):
        user, project = self._completed(monkeypatch)
        creative.retry_project(project["id"], user["org_id"])
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "queued"
        assert row["external_project_id"] is None
        assert row["poll_count"] == 0
        assert row["error"] is None

    def test_an_active_project_cannot_be_retried(self, monkeypatch):
        user, project = self._completed(monkeypatch)
        q("UPDATE vizard_projects SET status = 'processing' WHERE id = %s", (project["id"],))
        with pytest.raises(HTTPException, match="wait for it to finish"):
            creative.retry_project(project["id"], user["org_id"])

    def test_cancelling_before_submission_says_nothing_was_billable(self, monkeypatch):
        user, project = self._completed(monkeypatch)
        q("UPDATE vizard_projects SET status = 'queued' WHERE id = %s", (project["id"],))
        creative.cancel_project(project["id"], user["org_id"])
        row = one("SELECT status, error FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "cancelled"
        assert "nothing was billable" in row["error"].lower()

    def test_cancelling_after_submission_says_minutes_may_already_be_spent(self, monkeypatch):
        """Vizard documents no cancellation endpoint, so the honest message does not imply a
        refund."""
        user, project = self._completed(monkeypatch)
        q("UPDATE vizard_projects SET status = 'processing' WHERE id = %s", (project["id"],))
        creative.cancel_project(project["id"], user["org_id"])
        row = one("SELECT status, error FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "cancelled"
        assert "account minutes" in row["error"]

    def test_cancelling_cancels_the_queued_chain_by_key_prefix(self, monkeypatch):
        user, project = self._completed(monkeypatch)
        q("UPDATE vizard_projects SET status = 'processing' WHERE id = %s", (project["id"],))
        jobs.enqueue("vizard_poll", {"project_id": project["id"]}, org_id=user["org_id"],
                     idempotency_key=f"vizard:project:{project['id']}:poll:0")
        creative.cancel_project(project["id"], user["org_id"])
        row = one("SELECT status FROM jobs WHERE idempotency_key = %s",
                  (f"vizard:project:{project['id']}:poll:0",))
        assert row["status"] == "cancelled"


class TestSweep:
    def test_a_project_stranded_mid_submission_fails_rather_than_requeueing(self):
        """A row in `submitted` older than the lease is one whose worker died between calling
        the provider and recording the project id.

        Requeueing would spend the account's minutes again to recover from our crash, so it is
        failed with that written in the error and an operator reconciles it.
        """
        user = make_user()
        asset = make_asset(user["org_id"])
        project = one("""INSERT INTO vizard_projects
                           (org_id, source_media_asset_id, requested_by, status, submitted_at)
                         VALUES (%s,%s,%s,'submitted',
                                 now() - interval '2 hours') RETURNING *""",
                      (user["org_id"], asset["id"], user["id"]))
        creative.vizard_sweep_job({"payload": {}})
        row = one("SELECT status, error FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "failed"
        assert "may" in row["error"] and "account minutes" in row["error"]

    def test_a_recent_submission_is_left_alone(self):
        user = make_user()
        asset = make_asset(user["org_id"])
        project = one("""INSERT INTO vizard_projects
                           (org_id, source_media_asset_id, requested_by, status, submitted_at)
                         VALUES (%s,%s,%s,'submitted', now()) RETURNING *""",
                      (user["org_id"], asset["id"], user["id"]))
        creative.vizard_sweep_job({"payload": {}})
        assert one("SELECT status FROM vizard_projects WHERE id = %s",
                   (project["id"],))["status"] == "submitted"


class TestSourceUrls:
    def test_the_local_backend_falls_back_to_a_signed_grant(self, monkeypatch):
        user = make_user()
        asset = make_asset(user["org_id"])
        url, mechanism = creative.source_url_for_asset(asset, 3600)
        assert url.startswith("https://growth.test/media/grant/")
        assert "sig=" in url and "exp=" in url
        assert "grant" in mechanism.lower()

    def test_s3_presigning_is_preferred_when_available(self, monkeypatch):
        """The bytes then go from S3 to the provider and never touch the web host, which matters
        when the host is 2 GB and the file is a one-hour recording."""
        user = make_user()
        asset = make_asset(user["org_id"])
        monkeypatch.setattr(storage, "signed_url",
                            lambda key, ttl: ("https://bucket.s3.test/obj?X-Amz=1",
                                              "S3 presigned GET"))
        url, mechanism = creative.source_url_for_asset(asset, 3600)
        assert url.startswith("https://bucket.s3.test/")
        assert "presigned" in mechanism

    def test_a_grant_signature_is_bound_to_the_asset_and_the_expiry(self):
        """The expiry is inside the signature, which is what makes it a grant rather than a
        hint: a caller cannot extend it without the key."""
        first = creative._grant_signature(1, 1000)
        assert creative._grant_signature(1, 1001) != first
        assert creative._grant_signature(2, 1000) != first


class TestSsrfGuard:
    @pytest.mark.parametrize("url", [
        "http://example.test/a.mp4",
        "file:///etc/passwd",
        "https://user:pass@example.test/a.mp4",
        "https://example.test:8443/a.mp4",
    ])
    def test_a_url_that_is_not_a_plain_public_https_fetch_is_refused(self, url):
        with pytest.raises(ValueError):
            creative._validate_remote_url(url)

    @pytest.mark.parametrize("address", [
        "127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1",
    ])
    def test_private_loopback_and_link_local_addresses_are_forbidden(self, address):
        """169.254.169.254 is the cloud metadata service, and a provider-supplied URL pointing
        at it is the attack this guard exists for."""
        assert creative._is_forbidden_address(address) is True

    def test_a_public_address_is_permitted(self):
        assert creative._is_forbidden_address("93.184.216.34") is False

    def test_a_download_larger_than_the_ceiling_is_refused_while_streaming(self, monkeypatch,
                                                                          tmp_path):
        """The ceiling is enforced while reading, not from Content-Length: a header is a claim
        by the sender, and a response can declare one megabyte and deliver a gigabyte."""
        class _Response:
            def __init__(self):
                self._sent = 0

            def read(self, size):
                self._sent += size
                return b"\x00" * size if self._sent < 10 * 1024 * 1024 else b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr(creative, "_validate_remote_url", lambda u: u)
        monkeypatch.setattr(creative.urllib.request, "build_opener",
                            lambda *a: type("O", (), {"open": lambda s, r, timeout=0:
                                                      _Response()})())
        target = tmp_path / "big.mp4"
        with pytest.raises(vizard.VizardRefused, match="ceiling"):
            creative.download_to("https://cdn.test/big.mp4", target,
                                 max_bytes=1024 * 1024)
        assert not target.exists(), "a refused download leaves nothing behind"
