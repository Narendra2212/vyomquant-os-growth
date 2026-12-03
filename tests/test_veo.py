"""Veo provider adapter: configuration, validation, cost, classification, non-disclosure.

No database and no network. `veo.py` imports neither, which is the property that makes this file
possible, so these run in under a second and can afford to be exhaustive about the rules an
attacker or a careless prompt reaches first.

THE SUITE CAN NEVER CALL THE REAL PROVIDER. Generation is billable, so a test that could reach
Vertex AI is a test that can produce an invoice. Two things prevent it: `veo.enabled()` is false
unless a test sets `VEO_ENABLED`, and every provider call goes through `veo._CLIENT_FACTORY`,
which is replaced by a fake here. `test_the_real_provider_is_unreachable_from_the_suite` asserts
both rather than leaving it to convention.
"""
import os
import re

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import veo  # noqa: E402

#: A prompt that breaks none of the generation rules. Used wherever a test needs a valid prompt
#: and is not testing prompt content, so a rule added later does not break unrelated tests.
GOOD_PROMPT = ("A slow dolly across a rain-streaked window at dawn, warm key light catching "
               "dust in the air, shallow depth of field, quiet and still.")


@pytest.fixture
def env(monkeypatch):
    """Set Veo configuration for one test and restore it afterwards.

    `veo` reads `os.environ` on every call rather than caching at import, which is what lets a
    deployment rotate configuration without a restart and what lets these tests set it per case.
    """
    def apply(**pairs):
        for name, value in pairs.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, str(value))
        veo.clear_cache()
    return apply


@pytest.fixture
def ready(env, monkeypatch):
    """A configuration that passes every readiness probe, with a fake SDK and fake credentials.

    The two probes that touch the outside world are stubbed, not satisfied: installing
    google-genai into the test environment would make the suite's behaviour depend on whether a
    developer happens to have Google credentials lying around.
    """
    env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="test-project",
        GOOGLE_CLOUD_LOCATION="us-central1",
        VEO_MODEL_FAST=veo.DEFAULT_MODEL_FAST,
        VEO_MODEL_STANDARD=veo.DEFAULT_MODEL_STANDARD)
    monkeypatch.setattr(veo, "sdk_available", lambda: (True, "fake"))
    monkeypatch.setattr(veo, "credentials_available", lambda: (True, "fake"))


# ---------------- configuration ----------------

class TestConfiguration:
    def test_generation_is_disabled_by_default(self, env):
        """The most important default in the module.

        Not a convenience: Application Default Credentials resolve from a metadata server, a
        gcloud login or a mounted key file *without being asked*, so a deployment could start
        charging simply because the code path existed. An explicit flag makes provider access a
        decision someone made.
        """
        env(VEO_ENABLED=None)
        assert veo.enabled() is False

    @pytest.mark.parametrize("raw,expected", [
        ("true", True), ("TRUE", True), ("1", True), ("yes", True), ("on", True),
        ("false", False), ("0", False), ("no", False), ("", False), ("maybe", False),
    ])
    def test_the_flag_reads_the_obvious_spellings_and_refuses_the_rest(self, env, raw, expected):
        env(VEO_ENABLED=raw)
        assert veo.enabled() is expected

    def test_the_default_models_are_the_ga_identifiers_not_preview_ones(self, env):
        env(VEO_MODEL_FAST=None, VEO_MODEL_STANDARD=None)
        assert veo.model_for("fast") == "veo-3.1-fast-generate-001"
        assert veo.model_for("standard") == "veo-3.1-generate-001"
        for name in veo.models().values():
            assert "preview" not in name

    def test_an_unknown_tier_falls_back_to_fast_rather_than_raising(self, env):
        """A tier typo should cost the cheaper model, not a 500 on a dashboard render."""
        assert veo.model_for("nonsense") == veo.model_for("fast")

    def test_the_documented_defaults_are_the_documented_values(self, env):
        for name in ("VEO_MAX_SCENES", "VEO_OPERATION_TIMEOUT_SECONDS", "VEO_POLL_SECONDS",
                     "VEO_DEFAULT_RESOLUTION", "GOOGLE_CLOUD_LOCATION"):
            env(**{name: None})
        assert veo.max_scenes() == 5
        assert veo.operation_timeout_seconds() == 1800
        assert veo.poll_seconds() == 15
        assert veo.default_resolution() == "720p"
        assert veo.location() == "us-central1"

    def test_a_malformed_numeric_setting_falls_back_instead_of_raising(self, env):
        """These are read on a page render, so a typo must not be a 500."""
        env(VEO_MAX_SCENES="lots", VEO_POLL_SECONDS="soon",
            VEO_OPERATION_TIMEOUT_SECONDS="never")
        assert veo.max_scenes() == 5
        assert veo.poll_seconds() == 15
        assert veo.operation_timeout_seconds() == 1800

    def test_the_poll_interval_has_a_floor(self, env):
        """A one-second poll loop spends the provider's quota on status checks."""
        env(VEO_POLL_SECONDS="1")
        assert veo.poll_seconds() >= 5

    def test_no_credential_variable_exists_to_leak(self):
        """Vertex AI uses Application Default Credentials, so there is no key to put anywhere.

        Asserted against the module source: the strongest version of "this module cannot leak a
        credential" is that it never reads one.
        """
        import pathlib

        source = pathlib.Path(veo.__file__).read_text(encoding="utf-8")
        for forbidden in ("VEO_API_KEY", "GOOGLE_API_KEY", "VEO_SERVICE_ACCOUNT_JSON",
                          "VEO_CREDENTIALS_JSON"):
            assert forbidden not in source, forbidden


# ---------------- cost ----------------

class TestCostEstimation:
    def test_an_unconfigured_rate_yields_unknown_and_never_zero(self, env):
        """The distinction the whole cost surface rests on.

        Zero renders as "this campaign is free", which is the one thing an operator must never
        be told about a billable provider.
        """
        env(VEO_FAST_USD_PER_SECOND=None, VEO_STANDARD_USD_PER_SECOND=None)
        assert veo.estimate_cost_usd("fast", 8, 5) is None
        assert veo.estimate_cost_usd("standard", 8, 5) is None

    def test_a_configured_rate_multiplies_seconds_by_takes(self, env):
        env(VEO_FAST_USD_PER_SECOND="0.20")
        assert veo.estimate_cost_usd("fast", 8, 1) == pytest.approx(1.60)
        assert veo.estimate_cost_usd("fast", 8, 5) == pytest.approx(8.00)
        assert veo.estimate_cost_usd("fast", 4, 3) == pytest.approx(2.40)

    def test_the_two_tiers_are_priced_independently(self, env):
        env(VEO_FAST_USD_PER_SECOND="0.10", VEO_STANDARD_USD_PER_SECOND="0.40")
        assert veo.estimate_cost_usd("fast", 8) == pytest.approx(0.80)
        assert veo.estimate_cost_usd("standard", 8) == pytest.approx(3.20)

    def test_one_tier_priced_does_not_price_the_other(self, env):
        env(VEO_FAST_USD_PER_SECOND="0.10", VEO_STANDARD_USD_PER_SECOND=None)
        assert veo.estimate_cost_usd("fast", 8) is not None
        assert veo.estimate_cost_usd("standard", 8) is None

    @pytest.mark.parametrize("bad", ["free", "-1", "", "0.1.2"])
    def test_a_malformed_or_negative_rate_is_unknown_not_zero(self, env, bad):
        """A typo that made a rate read as zero would be worse than one that made it unknown."""
        env(VEO_FAST_USD_PER_SECOND=bad)
        assert veo.estimate_cost_usd("fast", 8) is None

    def test_a_zero_rate_is_honoured_because_it_may_be_deliberate(self, env):
        """Distinct from unconfigured: a free tier or a committed-use agreement is a real case."""
        env(VEO_FAST_USD_PER_SECOND="0")
        assert veo.estimate_cost_usd("fast", 8) == 0.0

    def test_rate_status_reports_which_tier_is_missing_by_name(self, env):
        env(VEO_FAST_USD_PER_SECOND="0.1", VEO_STANDARD_USD_PER_SECOND=None)
        ok, why = veo.rate_status()
        assert ok is False
        assert "standard" in why
        assert "VEO_STANDARD_USD_PER_SECOND" in why


# ---------------- validation ----------------

class TestRequestValidation:
    def test_a_valid_request_is_built(self, env):
        env(VEO_FAST_USD_PER_SECOND="0.1")
        request = veo.validate(prompt=GOOD_PROMPT, model_tier="fast", duration_seconds=8,
                               aspect_ratio="16:9", resolution="720p")
        assert request.model == veo.DEFAULT_MODEL_FAST
        assert request.duration_seconds == 8
        assert request.sample_count == 1
        assert request.estimated_cost_usd == pytest.approx(0.8)
        assert request.is_image_to_video is False

    @pytest.mark.parametrize("seconds", [0, 1, 3, 5, 7, 9, 10, 12, 30, -4])
    def test_a_duration_veo_does_not_accept_is_refused_locally(self, env, seconds):
        """Refused here rather than by the provider, which would cost a queued job, a claim, an
        attempt and an hour of backoff before saying the same thing."""
        with pytest.raises(veo.VeoRequestInvalid, match="second clips|not a clip length"):
            veo.validate(prompt=GOOD_PROMPT, duration_seconds=seconds)

    @pytest.mark.parametrize("seconds", list(veo.DURATIONS))
    def test_every_documented_duration_is_accepted(self, env, seconds):
        assert veo.validate(prompt=GOOD_PROMPT,
                            duration_seconds=seconds).duration_seconds == seconds

    def test_the_accepted_durations_are_the_documented_three(self):
        assert veo.DURATIONS == (4, 6, 8)

    @pytest.mark.parametrize("ratio", ["1:1", "4:3", "21:9", "16:10", "", "9:16 ", "vertical"])
    def test_an_unsupported_aspect_ratio_is_refused(self, env, ratio):
        with pytest.raises(veo.VeoRequestInvalid, match="aspect ratio"):
            veo.validate(prompt=GOOD_PROMPT, aspect_ratio=ratio)

    @pytest.mark.parametrize("ratio", list(veo.ASPECT_RATIOS))
    def test_both_documented_aspect_ratios_are_accepted(self, env, ratio):
        assert veo.validate(prompt=GOOD_PROMPT, aspect_ratio=ratio).aspect_ratio == ratio

    @pytest.mark.parametrize("resolution", ["480p", "2160p", "8k", "hd", "720", "1080P"])
    def test_an_unsupported_resolution_is_refused(self, env, resolution):
        with pytest.raises(veo.VeoRequestInvalid, match="resolution"):
            veo.validate(prompt=GOOD_PROMPT, resolution=resolution)

    @pytest.mark.parametrize("empty", ["", None])
    def test_an_empty_resolution_means_the_configured_default(self, env, empty):
        """Distinct from an invalid one. The form submits the default as a blank when the
        operator does not choose, and refusing that would make the common path an error."""
        env(VEO_DEFAULT_RESOLUTION="1080p")
        assert veo.validate(prompt=GOOD_PROMPT, resolution=empty).resolution == "1080p"

    def test_an_unknown_model_tier_is_refused(self, env):
        with pytest.raises(veo.VeoRequestInvalid, match="model tier"):
            veo.validate(prompt=GOOD_PROMPT, model_tier="turbo")

    @pytest.mark.parametrize("prompt", ["", "   ", "short", "a" * 11])
    def test_a_prompt_too_short_to_describe_a_shot_is_refused(self, env, prompt):
        with pytest.raises(veo.VeoRequestInvalid, match="at least"):
            veo.validate(prompt=prompt)

    def test_a_whole_script_pasted_into_one_scene_is_refused(self, env):
        """One scene is one shot. A 5,000-character prompt produces an unusable clip at full
        price, which is worse than a refusal."""
        with pytest.raises(veo.VeoRequestInvalid, match="one shot, not a whole script"):
            veo.validate(prompt="A cinematic shot. " * 400)

    @pytest.mark.parametrize("takes", [0, -1, 5, 9, 100])
    def test_a_sample_count_outside_the_provider_range_is_refused(self, env, takes):
        with pytest.raises(veo.VeoRequestInvalid, match="takes of one prompt"):
            veo.validate(prompt=GOOD_PROMPT, sample_count=takes)

    def test_the_output_cap_and_the_scene_cap_are_different_constants(self):
        """The expensive confusion this guards against.

        `sampleCount` asks for several takes of ONE prompt. A five-scene storyboard is five
        requests with five prompts. Conflating them bills four times for one scene and produces
        nothing for the other four, so the adapter never accepts a scene count at all.
        """
        assert veo.MAX_OUTPUTS_PER_REQUEST == 4
        import inspect

        signature = inspect.signature(veo.validate)
        assert "scene_count" not in signature.parameters
        assert "scenes" not in signature.parameters

    def test_the_default_resolution_is_used_when_none_is_given(self, env):
        env(VEO_DEFAULT_RESOLUTION="1080p")
        assert veo.validate(prompt=GOOD_PROMPT).resolution == "1080p"

    def test_an_unconfigured_rate_is_surfaced_as_a_warning_on_the_request(self, env):
        env(VEO_FAST_USD_PER_SECOND=None)
        request = veo.validate(prompt=GOOD_PROMPT)
        assert request.estimated_cost_usd is None
        assert any("unknown rather than zero" in w for w in request.warnings)

    def test_the_region_caveat_rides_on_every_request(self, env):
        """Data residency is a fact an operator should meet before approving a campaign."""
        request = veo.validate(prompt=GOOD_PROMPT)
        assert any("us-central1" in w for w in request.warnings)


class TestReferenceImageRules:
    def test_a_reference_image_forces_eight_seconds(self, env):
        """Veo 3.1 supports reference-image-to-video at 8 seconds only.

        Refused rather than silently re-timed, because the duration is what the cost estimate
        the operator approved was calculated from.
        """
        with pytest.raises(veo.VeoRequestInvalid, match="8 seconds"):
            veo.validate(prompt=GOOD_PROMPT, duration_seconds=4,
                         reference_image=b"\x89PNG\r\n\x1a\n" + b"x" * 100,
                         reference_mime="image/png")

    def test_a_reference_image_at_eight_seconds_is_accepted(self, env):
        request = veo.validate(prompt=GOOD_PROMPT, duration_seconds=8,
                               reference_image=b"\x89PNG" + b"x" * 100,
                               reference_mime="image/png")
        assert request.is_image_to_video is True

    def test_an_oversized_reference_image_is_refused(self, env):
        with pytest.raises(veo.VeoRequestInvalid, match="accepts up to"):
            veo.validate(prompt=GOOD_PROMPT, duration_seconds=8,
                         reference_image=b"x" * (veo.MAX_REFERENCE_IMAGE_BYTES + 1),
                         reference_mime="image/png")

    def test_an_empty_reference_image_is_refused(self, env):
        with pytest.raises(veo.VeoRequestInvalid, match="empty"):
            veo.validate(prompt=GOOD_PROMPT, duration_seconds=8, reference_image=b"",
                         reference_mime="image/png")

    @pytest.mark.parametrize("mime", ["video/mp4", "application/pdf", "", "text/plain"])
    def test_a_reference_that_is_not_an_image_is_refused(self, env, mime):
        with pytest.raises(veo.VeoRequestInvalid, match="image MIME type"):
            veo.validate(prompt=GOOD_PROMPT, duration_seconds=8,
                         reference_image=b"x" * 100, reference_mime=mime)


class TestPerRequestCostCap:
    def test_a_request_over_the_cap_is_refused_before_the_provider_is_called(self, env):
        env(VEO_FAST_USD_PER_SECOND="1.00", VEO_MAX_USD_PER_REQUEST="4.00")
        with pytest.raises(veo.VeoRequestInvalid, match="VEO_MAX_USD_PER_REQUEST"):
            veo.validate(prompt=GOOD_PROMPT, duration_seconds=8)

    def test_a_request_inside_the_cap_passes(self, env):
        env(VEO_FAST_USD_PER_SECOND="0.10", VEO_MAX_USD_PER_REQUEST="4.00")
        assert veo.validate(prompt=GOOD_PROMPT, duration_seconds=8).estimated_cost_usd == 0.8

    def test_an_empty_cap_disables_it(self, env):
        env(VEO_FAST_USD_PER_SECOND="10.00", VEO_MAX_USD_PER_REQUEST=None)
        assert veo.validate(prompt=GOOD_PROMPT, duration_seconds=8) is not None

    def test_the_cap_cannot_bite_when_the_cost_is_unknown(self, env):
        """A cap compared against an unknown cost would refuse everything or nothing; refusing
        everything would make an unconfigured rate a total outage."""
        env(VEO_FAST_USD_PER_SECOND=None, VEO_MAX_USD_PER_REQUEST="0.01")
        assert veo.validate(prompt=GOOD_PROMPT).estimated_cost_usd is None


# ---------------- the prompt gate ----------------

class TestPromptRules:
    """The gate `compliance.check()` structurally cannot be.

    The text gate governs what a viewer reads. It cannot govern what a model draws, and a model
    asked for "a dashboard showing an 87% win rate" will draw one -- a fabricated performance
    claim rendered as footage, inside a video whose narration passes the gate cleanly, because
    no banned phrase ever appears in the narration.
    """

    @pytest.mark.parametrize("prompt,rule", [
        ("A screenshot of the trading platform on a laptop", "ui_or_screenshot"),
        ("The VyomQuant dashboard UI filling the frame", "ui_or_screenshot"),
        ("An order book scrolling on a monitor", "ui_or_screenshot"),
        ("A candlestick chart on a big screen", "ui_or_screenshot"),
        ("A sign that reads Trade Smarter", "readable_text"),
        ("Readable text overlaid on the glass", "readable_text"),
        ("The logo of VyomQuant rotating slowly", "readable_text"),
        ("A phone showing an account balance of 4,00,000", "account_or_balance"),
        ("A portfolio value climbing on screen", "account_or_balance"),
        ("A P&L statement on a desk", "account_or_balance"),
        ("A trader celebrating a 92% win rate", "performance_figures"),
        ("Backtest results projected on a wall", "performance_figures"),
        ("A screen with 40% returns", "performance_figures"),
        ("A happy customer saying it changed their life", "testimonial"),
        ("A testimonial to camera", "testimonial"),
        ("A chart showing profits rising steadily", "chart_with_numbers"),
        ("Green candles going up across the frame", "chart_with_numbers"),
    ])
    def test_a_forbidden_frame_is_detected_with_its_rule(self, prompt, rule):
        problems = veo.prompt_problems(prompt)
        assert rule in {p.rule for p in problems}, (prompt, [p.rule for p in problems])

    @pytest.mark.parametrize("prompt", [
        GOOD_PROMPT,
        "A lone figure walking through monsoon rain in Mumbai at night, neon reflections.",
        "Close on a pair of hands turning a brass compass, warm light, shallow focus.",
        "An aerial drift over fog-covered hills at first light, slow and cinematic.",
        "A quiet office at dawn, empty chairs, dust in a shaft of light, no people.",
        "Abstract ink blooming in water, deep blue and gold, macro lens, slow motion.",
    ])
    def test_a_legitimate_cinematic_prompt_passes(self, prompt):
        """The gate has to stay usable. A rule set that refused ordinary footage would be
        routed around rather than obeyed."""
        assert veo.prompt_problems(prompt) == []

    def test_detection_is_case_insensitive(self):
        assert veo.prompt_problems("A SCREENSHOT OF THE TRADING PLATFORM")
        assert veo.prompt_problems("a ScreenShot of the trading platform")

    def test_every_rule_carries_guidance_telling_the_operator_what_to_do_instead(self):
        """A refusal with no alternative is a dead end, and a dead end gets worked around."""
        assert set(veo.PROMPT_BLOCK_PATTERNS) == set(veo.PROMPT_GUIDANCE)
        for rule, text in veo.PROMPT_GUIDANCE.items():
            assert len(text) > 30, rule

    def test_validate_refuses_a_forbidden_prompt_and_names_the_rule(self, env):
        with pytest.raises(veo.VeoRequestInvalid) as caught:
            veo.validate(prompt="A dashboard showing an 87% win rate and the account balance")
        message = str(caught.value)
        assert "performance_figures" in message or "account_or_balance" in message

    def test_the_rules_can_be_waived_only_by_an_explicit_argument(self, env):
        """`enforce_prompt_rules=False` exists so the rules themselves are testable. It is never
        passed by the application, which this asserts against the source."""
        import pathlib

        assert veo.validate(prompt="A screenshot of the trading platform on a laptop",
                            enforce_prompt_rules=False) is not None
        app = pathlib.Path(veo.__file__).parent
        for path in app.glob("*.py"):
            source = path.read_text(encoding="utf-8")
            for match in re.finditer(r"enforce_prompt_rules\s*=\s*(\w+)", source):
                if path.name == "veo.py":
                    continue
                pytest.fail(f"{path.name} passes enforce_prompt_rules={match.group(1)}")


# ---------------- readiness ----------------

class TestReadiness:
    def test_a_disabled_provider_is_not_ready_and_says_which_variable(self, env):
        env(VEO_ENABLED="false")
        ok, problems = veo.ready()
        assert ok is False
        assert any("VEO_ENABLED" in p for p in problems)

    def test_require_ready_raises_not_configured_when_disabled(self, env):
        env(VEO_ENABLED="false")
        with pytest.raises(veo.VeoNotConfigured, match="VEO_ENABLED"):
            veo.require_ready()

    def test_a_missing_project_is_reported_by_variable_name(self, env):
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT=None)
        ok, why = veo.project_status()
        assert ok is False
        assert "GOOGLE_CLOUD_PROJECT" in why

    @pytest.mark.parametrize("region", ["ap-south-1", "ap-south1", "europe-west4", "asia-south1",
                                        "us-east1", "global"])
    def test_a_region_that_does_not_serve_veo_is_reported(self, env, region):
        """Verified against the model documentation: Veo 3.1 is `us-central1` only, which is not
        the region the rest of this deployment runs in."""
        env(GOOGLE_CLOUD_LOCATION=region)
        ok, why = veo.region_status()
        assert ok is False
        assert "us-central1" in why

    def test_the_supported_region_passes_and_still_states_the_residency_consequence(self, env):
        env(GOOGLE_CLOUD_LOCATION="us-central1")
        ok, why = veo.region_status()
        assert ok is True
        assert "United States" in why

    @pytest.mark.parametrize("model", ["veo-2.0-generate-001", "veo-3.0-generate-preview",
                                        "veo-3.1-generate-preview", "gemini-omni-flash", "veo"])
    def test_a_preview_or_foreign_model_identifier_is_reported(self, env, model):
        env(VEO_MODEL_FAST=model)
        ok, why = veo.model_status()
        assert ok is False
        assert "VEO_MODEL_FAST" in why

    def test_the_ga_identifiers_pass(self, env):
        env(VEO_MODEL_FAST=veo.DEFAULT_MODEL_FAST,
            VEO_MODEL_STANDARD=veo.DEFAULT_MODEL_STANDARD)
        assert veo.model_status()[0] is True

    def test_a_missing_sdk_is_reported_and_names_the_requirements_file(self, env, monkeypatch):
        monkeypatch.setattr(veo, "sdk_available",
                            lambda: (False, "google-genai is not installed in this image. It is "
                                            "in growth_api/requirements-worker.txt"))
        env(VEO_ENABLED="true")
        with pytest.raises(veo.VeoDependencyMissing, match="requirements-worker"):
            veo.require_ready()

    def test_unconfigured_pricing_does_not_block_generation(self, env, ready):
        """An unknown cost is a disclosure problem, not a reason to refuse work. Blocking on it
        would make an unset rate a total outage."""
        env(VEO_FAST_USD_PER_SECOND=None, VEO_STANDARD_USD_PER_SECOND=None)
        assert veo.rate_status()[0] is False
        assert veo.ready()[0] is True

    def test_readiness_reports_every_problem_not_just_the_first(self, env, monkeypatch):
        """An operator fixing configuration wants the whole list. Discovering the missing SDK
        only after setting the project is three deploys instead of one."""
        monkeypatch.setattr(veo, "sdk_available", lambda: (False, "no sdk"))
        monkeypatch.setattr(veo, "credentials_available", lambda: (False, "no creds"))
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT=None, GOOGLE_CLOUD_LOCATION="ap-south-1")
        ok, problems = veo.ready()
        assert ok is False
        assert len(problems) >= 4

    def test_capabilities_renders_variable_names_and_never_values(self, env):
        """The disclosure rule the whole status surface rests on: names are declared in source
        and already public; values never are."""
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="super-secret-project-id-12345",
            VEO_FAST_USD_PER_SECOND="0.1")
        blob = " ".join(why for _ok, why in veo.capabilities().values())
        assert "super-secret-project-id-12345" not in blob

    def test_the_credential_probe_is_cached_so_a_page_render_is_free(self, env, monkeypatch):
        """`google.auth.default()` ends in a doomed metadata lookup on AWS, because this
        deployment is not on Google Cloud. Uncached, every /admin/veo render would pay for it,
        so the dashboard would be slow for exactly the reason it exists to report.

        A real module object is injected rather than a bare class: `import google.auth` consults
        `sys.modules` for the submodule *and* reads `auth` as an attribute of the `google`
        package, so both have to be in place for the import inside the function to resolve.
        """
        import sys
        import types as pytypes

        calls = []
        stub = pytypes.ModuleType("google.auth")
        stub.default = lambda scopes=None: (calls.append(1), (object(), "project"))[1]

        google_pkg = sys.modules.get("google") or pytypes.ModuleType("google")
        monkeypatch.setitem(sys.modules, "google", google_pkg)
        monkeypatch.setitem(sys.modules, "google.auth", stub)
        monkeypatch.setattr(google_pkg, "auth", stub, raising=False)

        veo.clear_cache()
        first = veo.credentials_available()
        veo.credentials_available()
        veo.credentials_available()
        assert first[0] is True
        assert len(calls) == 1, "the probe ran more than once for three reads"

        veo.clear_cache()
        veo.credentials_available()
        assert len(calls) == 2, "clear_cache() must force a fresh probe"


# ---------------- error classification ----------------

class TestErrorClassification:
    """The retry decision lives in the type, because the two outcomes differ in kind.

    `jobs.fail` retries with exponential backoff, which is the right answer to a quota and the
    wrong answer to an invalid duration -- the second burns five attempts and an hour of backoff
    on a request that can never succeed, and in the submit phase each attempt can be a charge.
    """

    @pytest.mark.parametrize("message", [
        "429 Too Many Requests", "RESOURCE_EXHAUSTED: quota exceeded",
        "Quota exceeded for aiplatform.googleapis.com", "rate limit reached",
    ])
    def test_a_quota_failure_is_retryable(self, message):
        error = veo._classify(RuntimeError(message))
        assert isinstance(error, veo.VeoRateLimited)
        assert error.retryable is True

    @pytest.mark.parametrize("message", [
        "blocked by safety filters", "Responsible AI practices refused this prompt",
        "prohibited content", "violates policy", "sensitive content detected",
    ])
    def test_a_safety_refusal_is_not_retryable(self, message):
        error = veo._classify(RuntimeError(message))
        assert isinstance(error, veo.VeoRefused)
        assert error.retryable is False

    @pytest.mark.parametrize("message", [
        "403 PERMISSION_DENIED", "404 model not found", "401 UNAUTHENTICATED",
        "Vertex AI API has not been used in project before", "billing is not enabled",
    ])
    def test_an_access_failure_points_at_configuration_and_is_not_retryable(self, message):
        error = veo._classify(RuntimeError(message))
        assert isinstance(error, veo.VeoNotConfigured)
        assert error.retryable is False
        assert "aiplatform.user" in str(error)

    def test_an_unclassified_failure_is_retryable(self):
        error = veo._classify(OSError("connection reset by peer"))
        assert isinstance(error, veo.VeoProviderError)
        assert error.retryable is True

    def test_an_already_classified_error_passes_through_unchanged(self):
        original = veo.VeoRefused("already classified")
        assert veo._classify(original) is original

    @pytest.mark.parametrize("secret", [
        "ya29.A0ARrdaM-REDACTED-ACCESS-TOKEN-VALUE",
        "https://storage.googleapis.com/b/o?X-Goog-Signature=deadbeefcafe",
        "projects/super-secret-project-98765/locations/us-central1",
    ])
    def test_the_providers_own_error_text_never_survives_classification(self, secret):
        """The channel this closes is real: an upstream client puts a signed URL or a bearer
        token into an exception message, and that message would otherwise reach a log line and
        the `last_error` column an admin page renders.

        Only the exception's type name survives, which is the same bargain `safe.safe_detail`
        makes.
        """
        message = f"request failed: {secret}"
        for exception in (RuntimeError(message), OSError(message),
                          ValueError(f"429 {message}"), KeyError(message)):
            rendered = str(veo._classify(exception))
            assert secret not in rendered, rendered

    def test_the_type_name_does_survive_because_it_is_the_useful_half(self):
        assert "TimeoutError" in str(veo._classify(TimeoutError("x")))

    def test_the_taxonomy_declares_retryability_on_every_member(self):
        for name in dir(veo):
            value = getattr(veo, name)
            if isinstance(value, type) and issubclass(value, veo.VeoError):
                assert isinstance(value.retryable, bool), name

    def test_a_timeout_is_not_retryable_because_it_may_already_be_charged(self):
        assert veo.VeoTimeout.retryable is False


# ---------------- operation parsing ----------------

class _Video:
    def __init__(self, uri="", data=None, mime="video/mp4"):
        self.uri = uri
        self.video_bytes = data
        self.mime_type = mime


class _Generated:
    def __init__(self, video):
        self.video = video


class _Response:
    def __init__(self, videos=None, filtered=0):
        self.generated_videos = videos
        self.rai_media_filtered_count = filtered


class _Op:
    def __init__(self, name="projects/p/locations/us-central1/operations/abc", done=False,
                 response=None, error=None):
        self.name = name
        self.done = done
        self.response = response
        self.error = error


class TestOperationReading:
    def test_a_running_operation_reports_not_done(self):
        assert veo._read(_Op(done=False), "n").done is False

    def test_a_completed_operation_with_a_gcs_uri_is_a_success(self):
        op = _Op(done=True, response=_Response([_Generated(_Video(uri="gs://b/o.mp4"))]))
        result = veo._read(op, "n")
        assert result.succeeded is True
        assert result.gcs_uri == "gs://b/o.mp4"

    def test_a_completed_operation_with_inline_bytes_is_a_success(self):
        op = _Op(done=True, response=_Response([_Generated(_Video(data=b"\x00\x00ftypmp4"))]))
        result = veo._read(op, "n")
        assert result.succeeded is True
        assert result.video_bytes == b"\x00\x00ftypmp4"

    def test_a_failed_operation_carries_a_classified_error_and_not_the_providers_words(self):
        op = _Op(done=True, error={"message": "429 quota exceeded for secret-project-123"})
        result = veo._read(op, "n")
        assert result.done is True
        assert result.error
        assert "secret-project-123" not in result.error

    def test_a_safety_refusal_is_marked_filtered(self):
        op = _Op(done=True, error={"message": "blocked by safety filters"})
        assert veo._read(op, "n").filtered is True

    def test_completed_with_no_video_is_treated_as_a_refusal_not_a_success(self):
        """The documented shape is `raiMediaFilteredCount`: the provider finished and filtered
        every output. Reporting that as a success would mark a scene ready with nothing in it."""
        result = veo._read(_Op(done=True, response=_Response([], filtered=1)), "n")
        assert result.done is True
        assert result.filtered is True
        assert result.succeeded is False
        assert "billable" in result.error

    def test_an_unrecognisable_shape_reports_not_done_rather_than_a_silent_success(self):
        """Defensive on purpose. A terminal outcome decides whether money is recorded as spent,
        so a field that moved between SDK versions must surface as re-pollable."""
        op = _Op(done=True, response=_Response([_Generated(_Video())]))
        assert veo._read(op, "n").done is False

    def test_fetch_video_refuses_an_operation_with_nothing_to_retrieve(self):
        with pytest.raises(veo.VeoProviderError, match="no generated video"):
            veo.fetch_video(veo.Operation(name="n", done=True))

    def test_fetch_video_returns_inline_bytes_without_touching_storage(self):
        op = veo.Operation(name="n", done=True, video_bytes=b"mp4")
        assert veo.fetch_video(op) == b"mp4"

    @pytest.mark.parametrize("uri", ["http://b/o.mp4", "s3://b/o.mp4", "gs://", "gs://bucket",
                                      "/local/path.mp4"])
    def test_a_malformed_output_location_is_refused(self, uri):
        with pytest.raises(veo.VeoProviderError):
            veo.download_gcs(uri)


# ---------------- submission, with a fake provider ----------------

class _FakeModels:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def generate_videos(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _FakeOperations:
    def __init__(self, outcome=None):
        self.outcome = outcome
        self.gets = []
        self.cancels = []

    def get(self, handle):
        self.gets.append(getattr(handle, "name", handle))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def cancel(self, handle):
        self.cancels.append(getattr(handle, "name", handle))


class _FakeClient:
    def __init__(self, submit=None, poll=None):
        self.models = _FakeModels(submit)
        self.operations = _FakeOperations(poll)


@pytest.fixture
def fake_provider(monkeypatch, ready):
    """Install a fake client and a fake config builder.

    `_config` is stubbed because the real one imports `google.genai.types`, which is not
    installed in the test environment -- and installing it would make the suite depend on an
    SDK whose field names have moved between minors.
    """
    monkeypatch.setattr(veo, "_config", lambda request: {"stub": True})

    def install(client):
        monkeypatch.setattr(veo, "_CLIENT_FACTORY", lambda: client)
        return client
    yield install
    monkeypatch.setattr(veo, "_CLIENT_FACTORY", None)


# ---------------------------------------------------------------------------------------------
# a stand-in for the Cloud Quotas client
# ---------------------------------------------------------------------------------------------
#
# `google-cloud-quotas` is not a dependency of this application and is not installed in the test
# environment, so `_quota_check` normally takes its ImportError branch. These shapes mimic only
# the three attributes the function reads, and they are injected into `sys.modules` so the
# `from google.cloud import cloudquotas_v1` inside the function resolves to them.

class _QuotaDetails:
    def __init__(self, value):
        self.value = value


class _QuotaDimension:
    def __init__(self, value):
        self.details = _QuotaDetails(value)


class _QuotaInfo:
    def __init__(self, display_name, value):
        self.metric_display_name = display_name
        self.dimensions_infos = [_QuotaDimension(value)]


def _install_fake_quotas(monkeypatch, *, infos=None, error=None):
    """Make `from google.cloud import cloudquotas_v1` resolve to a scripted stand-in."""
    import sys
    import types

    class FakeClient:
        def list_quota_infos(self, parent):
            if error is not None:
                raise error
            return list(infos or [])

    module = types.ModuleType("google.cloud.cloudquotas_v1")
    module.CloudQuotasClient = FakeClient

    google = sys.modules.get("google") or types.ModuleType("google")
    cloud = sys.modules.get("google.cloud") or types.ModuleType("google.cloud")
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.cloudquotas_v1", module)
    monkeypatch.setattr(cloud, "cloudquotas_v1", module, raising=False)


class TestSubmission:
    def test_submit_returns_the_operation_without_waiting_for_it(self, env, fake_provider):
        """The property the whole job design rests on: `jobs.LEASE_MINUTES` is 15 and a
        generation can take 30, so a submit that waited would lose its lease and be resubmitted
        -- a second charge."""
        client = fake_provider(_FakeClient(submit=_Op(done=False)))
        request = veo.validate(prompt=GOOD_PROMPT)
        operation = veo.submit(request)
        assert operation.done is False
        assert operation.name.endswith("/operations/abc")
        assert len(client.models.calls) == 1

    def test_submit_is_refused_while_the_provider_is_disabled(self, env, fake_provider):
        client = fake_provider(_FakeClient(submit=_Op()))
        request = veo.validate(prompt=GOOD_PROMPT)
        env(VEO_ENABLED="false")
        with pytest.raises(veo.VeoNotConfigured):
            veo.submit(request)
        assert client.models.calls == [], "a disabled provider must not be called at all"

    def test_submit_passes_the_prompt_and_the_resolved_model(self, env, fake_provider):
        client = fake_provider(_FakeClient(submit=_Op()))
        veo.submit(veo.validate(prompt=GOOD_PROMPT, model_tier="standard"))
        call = client.models.calls[0]
        assert call["model"] == veo.DEFAULT_MODEL_STANDARD
        assert call["prompt"] == GOOD_PROMPT

    def test_an_operation_with_no_name_is_a_hard_failure_not_a_retry(self, env, fake_provider):
        """Without a name the generation cannot be followed, so a retry would pay again for work
        that may already be running."""
        fake_provider(_FakeClient(submit=_Op(name="")))
        with pytest.raises(veo.VeoProviderError, match="possibly charged"):
            veo.submit(veo.validate(prompt=GOOD_PROMPT))

    def test_a_provider_exception_at_submission_is_classified(self, env, fake_provider):
        fake_provider(_FakeClient(submit=RuntimeError("429 quota exceeded")))
        with pytest.raises(veo.VeoRateLimited):
            veo.submit(veo.validate(prompt=GOOD_PROMPT))

    def test_poll_takes_only_a_persisted_name(self, env, fake_provider):
        """What makes polling resumable: a fresh worker process holds nothing from the
        submission except the string in `veo_scenes.provider_operation_id`."""
        client = fake_provider(_FakeClient(poll=_Op(done=True, response=_Response(
            [_Generated(_Video(uri="gs://b/o.mp4"))]))))
        result = veo.poll("projects/p/locations/us-central1/operations/xyz")
        assert result.succeeded is True
        assert client.operations.gets == [
            "projects/p/locations/us-central1/operations/xyz"]

    def test_polling_with_no_name_is_refused(self, env, fake_provider):
        fake_provider(_FakeClient())
        with pytest.raises(veo.VeoRequestInvalid, match="No operation name"):
            veo.poll("")

    def test_cancellation_never_raises_and_never_implies_the_charge_was_avoided(
            self, env, fake_provider):
        client = fake_provider(_FakeClient())
        confirmed, why = veo.cancel("projects/p/operations/abc")
        assert confirmed is True
        assert "billable" in why
        assert client.operations.cancels == ["projects/p/operations/abc"]

    def test_cancellation_of_nothing_is_reported_not_raised(self, env, fake_provider):
        fake_provider(_FakeClient())
        confirmed, why = veo.cancel("")
        assert confirmed is False
        assert why

    def test_a_cancellation_failure_is_reported_as_unconfirmed(self, env, fake_provider):
        class Broken(_FakeClient):
            def __init__(self):
                super().__init__()
                self.operations.cancel = lambda handle: (_ for _ in ()).throw(
                    RuntimeError("no"))

        fake_provider(Broken())
        confirmed, why = veo.cancel("projects/p/operations/abc")
        assert confirmed is False
        assert "still billable" in why


class TestPreflight:
    """Verifying provider access without generating. The whole point is that it costs nothing,
    so these assert that no step submits a generation."""

    def test_preflight_submits_nothing(self, env, fake_provider):
        client = fake_provider(_FakeClient(submit=_Op()))
        veo.preflight()
        assert client.models.calls == [], "preflight must never submit a generation"

    def test_a_missing_sdk_skips_the_later_steps_rather_than_failing_them(
            self, env, monkeypatch):
        """'We never got far enough to find out' is a different finding from 'we asked and it
        said no', and an operator reading four failures would chase four causes."""
        monkeypatch.setattr(veo, "sdk_available", lambda: (False, "no sdk"))
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p", GOOGLE_CLOUD_LOCATION="us-central1")
        steps = {s.name: s for s in veo.preflight()}
        assert steps["sdk"].ok is False
        assert steps["credentials"].skipped is True
        assert steps["model"].skipped is True

    def test_a_bad_region_is_caught_by_the_config_step(self, env, monkeypatch):
        monkeypatch.setattr(veo, "sdk_available", lambda: (False, "no sdk"))
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p", GOOGLE_CLOUD_LOCATION="ap-south-1")
        config = next(s for s in veo.preflight() if s.name == "config")
        assert config.ok is False
        assert "us-central1" in config.detail

    def test_a_working_setup_reports_every_step_ok(self, env, fake_provider, monkeypatch):
        """The model read is what distinguishes configured from working: it needs the API
        enabled, billing active and roles/aiplatform.user on the project."""
        monkeypatch.setattr(veo, "_token_check",
                            lambda: (True, "Credentials resolved and minted an access token."))

        class WithGet(_FakeClient):
            def __init__(self):
                super().__init__()
                self.reads = []
                self.models.get = lambda model: self.reads.append(model)

        client = fake_provider(WithGet())
        steps = veo.preflight()
        assert all(s.ok for s in steps), [(s.name, s.detail) for s in steps if not s.ok]
        assert client.reads == [veo.DEFAULT_MODEL_FAST, veo.DEFAULT_MODEL_STANDARD]
        assert client.models.calls == []

    def test_a_permission_failure_on_the_model_read_is_classified(
            self, env, fake_provider, monkeypatch):
        monkeypatch.setattr(veo, "_token_check", lambda: (True, "ok"))

        class Denied(_FakeClient):
            def __init__(self):
                super().__init__()
                self.models.get = lambda model: (_ for _ in ()).throw(
                    RuntimeError("403 PERMISSION_DENIED on project secret-proj-1"))

        fake_provider(Denied())
        step = next(s for s in veo.preflight() if s.name == "model:fast")
        assert step.ok is False
        assert "aiplatform.user" in step.detail
        assert "secret-proj-1" not in step.detail, "the provider's own text must not survive"

    def test_an_sdk_without_a_model_read_says_so_instead_of_guessing(
            self, env, fake_provider, monkeypatch):
        """Honest degradation: if permission cannot be verified for free, say that rather than
        reporting a green check that proves nothing."""
        monkeypatch.setattr(veo, "_token_check", lambda: (True, "ok"))

        class NoGet(_FakeClient):
            def __init__(self):
                super().__init__()
                self.models.get = None

        fake_provider(NoGet())
        step = next(s for s in veo.preflight() if s.name == "model:fast")
        assert step.ok is False
        assert "VEO_MAX_USD_PER_REQUEST" in step.detail

    def test_every_step_carries_a_name_and_an_explanation(self, env):
        for step in veo.preflight():
            assert step.name
            assert step.detail, step.name


class TestQuotaReporting:
    """R3.9. The quota is reported, and reporting it never gates provider access.

    The live read needs `roles/cloudquotas.viewer`, which the generation service account has no
    reason to hold, and `google-cloud-quotas`, which is not a dependency. Both absences are the
    normal case -- so the question these tests answer is whether an unreadable quota degrades
    honestly or blocks a working deployment.
    """

    def test_an_unreadable_quota_never_fails_the_check(self, env):
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p",
            GOOGLE_CLOUD_LOCATION="us-central1")
        ok, detail, skipped = veo._quota_check()
        assert ok is True, "a quota that cannot be read is not a provider failure"
        assert skipped is True
        assert detail

    def test_the_documented_figure_is_presented_as_documentation(self, env):
        """A transcribed default rendered as a measurement is worse than no number: a project
        whose quota was lowered would read as compliant."""
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p")
        _ok, detail, _skipped = veo._quota_check()
        assert str(veo.DOCUMENTED_REQUESTS_PER_MINUTE) in detail
        assert "Google documents a default" in detail
        assert "Not verifiable from this host" in detail or "cannot be read" in detail

    def test_the_detail_says_where_to_confirm_the_real_figure(self, env):
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p")
        _ok, detail, _skipped = veo._quota_check()
        assert "Quotas" in detail

    def test_no_project_is_reported_as_nothing_to_query(self, env, monkeypatch):
        """Needs the stand-in installed to be reachable at all: the missing-library branch
        comes first, because a host without the library cannot query any project."""
        env(VEO_ENABLED="true")
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
        _install_fake_quotas(monkeypatch, infos=[])
        ok, detail, skipped = veo._quota_check()
        assert (ok, skipped) == (True, True)
        assert "no project to query" in detail

    def test_the_quota_step_appears_in_preflight(self, env, fake_provider, monkeypatch):
        monkeypatch.setattr(veo, "_token_check", lambda: (True, "ok"))

        class WithGet(_FakeClient):
            def __init__(self):
                super().__init__()
                self.models.get = lambda model: None

        fake_provider(WithGet())
        names = [s.name for s in veo.preflight()]
        assert "quota" in names

    def test_an_unverified_quota_still_exits_zero(self, env, fake_provider, monkeypatch,
                                                  capsys):
        """The gate in front of flipping VEO_ENABLED. Exiting non-zero because an optional
        client library is absent would teach everyone to ignore the exit code, and an exit code
        nobody trusts is worse than no check at all."""
        monkeypatch.setattr(veo, "_token_check", lambda: (True, "ok"))
        monkeypatch.setattr(veo, "_quota_check",
                            lambda: (True, "cannot be read from here", True))

        class WithGet(_FakeClient):
            def __init__(self):
                super().__init__()
                self.models.get = lambda model: None

        fake_provider(WithGet())
        assert veo._print_preflight() == 0
        printed = capsys.readouterr().out
        assert "SKIP quota" in printed
        assert "Not verified, and not required for generation" in printed

    def test_a_real_failure_still_exits_non_zero(self, env, monkeypatch, capsys):
        monkeypatch.setattr(veo, "sdk_available", lambda: (False, "no sdk"))
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p",
            GOOGLE_CLOUD_LOCATION="us-central1")
        assert veo._print_preflight() == 1
        assert "Leave VEO_ENABLED=false" in capsys.readouterr().out

    def test_a_cascade_is_not_also_reported_as_unverified(self, env, monkeypatch, capsys):
        """Every step skipped in a cascade is skipped because an earlier one FAILED, so the
        failure list already names the cause. Printing both shows one broken deployment as
        several problems."""
        monkeypatch.setattr(veo, "sdk_available", lambda: (False, "no sdk"))
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p",
            GOOGLE_CLOUD_LOCATION="us-central1")
        veo._print_preflight()
        assert "Not verified" not in capsys.readouterr().out

    def test_a_readable_quota_reports_the_live_figure(self, env, monkeypatch):
        """The only branch that is not a graceful degradation, exercised with a stand-in for
        the Cloud Quotas client because the real one needs a project and an IAM grant."""
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p",
            GOOGLE_CLOUD_LOCATION="us-central1")
        _install_fake_quotas(monkeypatch, infos=[
            _QuotaInfo("Veo video generation requests per minute", 37),
            _QuotaInfo("Online prediction requests per minute", 600),
        ])
        ok, detail, skipped = veo._quota_check()
        assert (ok, skipped) == (True, False)
        assert "37" in detail
        assert "Live quota" in detail
        assert "600" not in detail, "only the video quotas are relevant here"

    def test_a_permission_error_on_the_quota_read_degrades_honestly(self, env, monkeypatch):
        """The expected state: the generation identity has no roles/cloudquotas.viewer, and it
        does not need one."""
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p")
        _install_fake_quotas(monkeypatch, error=RuntimeError("403 PERMISSION_DENIED"))
        ok, detail, skipped = veo._quota_check()
        assert (ok, skipped) == (True, True)
        assert "cloudquotas.viewer" in detail
        assert str(veo.DOCUMENTED_REQUESTS_PER_MINUTE) in detail

    def test_no_veo_quota_in_the_response_reads_as_defaults(self, env, monkeypatch):
        env(VEO_ENABLED="true", GOOGLE_CLOUD_PROJECT="p")
        _install_fake_quotas(monkeypatch, infos=[
            _QuotaInfo("Online prediction requests per minute", 600)])
        ok, detail, skipped = veo._quota_check()
        assert (ok, skipped) == (True, True)
        assert "no Veo-specific quota" in detail


class TestTheSuiteCannotReachTheProvider:
    def test_the_real_provider_is_unreachable_from_the_suite(self):
        """Asserted rather than left to convention. Generation is billable, so a suite that
        could call Vertex AI is a suite that can produce an invoice."""
        assert veo._CLIENT_FACTORY is None, "a test leaked a fake client factory"
        assert os.getenv("VEO_ENABLED", "false").lower() not in ("1", "true", "yes", "on"), \
            "VEO_ENABLED must not be set in the test environment"

    def test_the_smoke_test_is_opt_in_and_spend_capped(self):
        """R13.2. The real-provider test exists, is skipped by default, and carries a cap."""
        assert os.getenv("VEO_SMOKE_TEST", "") != "1" or os.getenv("VEO_MAX_USD_PER_REQUEST"), \
            "enabling the smoke test requires VEO_MAX_USD_PER_REQUEST to be set"


@pytest.mark.skipif(os.getenv("VEO_SMOKE_TEST") != "1",
                    reason="real provider smoke test: set VEO_SMOKE_TEST=1 to enable")
def test_real_provider_smoke():
    """One real 4-second generation against the configured project. NOT part of the normal suite.

    Enabled only by `VEO_SMOKE_TEST=1`, and it refuses to run without `VEO_MAX_USD_PER_REQUEST`
    set, so the spend cap is a precondition rather than a hope. Never run during deployment: a
    health check that bills is a health check nobody can afford to run often.
    """
    cap = veo.max_usd_per_request()
    assert cap is not None and cap <= 2.0, (
        "set VEO_MAX_USD_PER_REQUEST to a small value (<= 2.00) before enabling the smoke test")
    ok, problems = veo.ready()
    assert ok, problems
    request = veo.validate(prompt=GOOD_PROMPT, model_tier="fast", duration_seconds=4,
                           aspect_ratio="9:16", resolution="720p")
    operation = veo.submit(request)
    assert operation.name
    import time

    deadline = time.monotonic() + veo.operation_timeout_seconds()
    while time.monotonic() < deadline:
        operation = veo.poll(operation.name)
        if operation.done:
            break
        time.sleep(veo.poll_seconds())
    assert operation.done, "the operation did not finish inside the configured timeout"
    assert operation.succeeded, operation.error
    assert veo.fetch_video(operation)
