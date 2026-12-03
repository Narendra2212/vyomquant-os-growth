"""Two guards against runaway spend, and the two costs the ledger had no row for.

WHY A THROTTLE AS WELL AS A BUDGET. They catch different failures and neither covers the other.

A budget stops the month's spend exceeding a figure. It cannot stop a single mistake spending
that whole figure in a minute: a loop, a retried script or a double-clicked submit button can
authorise thirty submissions before any ceiling is reached, so no budget refusal fires until the
money is already committed. Concurrency catches that.

A concurrency limit cannot stop the slow version: a scheduler submitting one project every ten
minutes never has more than one in flight and still empties the account by evening. A rolling
daily count catches that.

AND TWO COSTS THAT WERE INVISIBLE. `creative_provider_usage.provider` has allowed 'tts' and
'transfer' since 019 and nothing ever wrote either, so the voiceover stage and the clip
downloads contributed nothing to the cost dashboard. Both now record, and both record `None`
rather than `0` when no rate is configured -- because "we do not meter this" and "this is free"
are different claims, and only one of them is true of bandwidth.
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

from growth_api.app import auth, creative, migrate, storage, video, vizard  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

#: A file that passes `storage.check_type` as an MP3. An ID3v2 header, which is what edge-tts
#: actually emits, rather than sixty-four zero bytes -- the first version of this fixture used
#: zeroes and the signature check rejected it, which is the check doing its job.
FAKE_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 2048


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setenv("VIZARD_ENABLED", "true")
    monkeypatch.setenv("VIZARDAI_API_KEY", "test-key")
    monkeypatch.delenv("CREATIVE_USD_PER_GB_TRANSFER", raising=False)
    monkeypatch.delenv("CREATIVE_USD_PER_1K_TTS_CHARS", raising=False)


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Throttle org {tag}", f"throrg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"thr-{tag}@x.test", f"Thr {role}", role, org_id))


def make_project(org_id, user_id, *, status="processing", provider="vizard", age_hours=0):
    row = one("""INSERT INTO vizard_projects
                   (org_id, requested_by, provider, status, configuration)
                 VALUES (%s,%s,%s,%s,'{}'::jsonb) RETURNING *""",
              (org_id, user_id, provider, status))
    if age_hours:
        q("UPDATE vizard_projects SET created_at = now() - make_interval(hours => %s) "
          "WHERE id = %s", (age_hours, row["id"]))
    return row


# ---------------------------------------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------------------------------------

class TestConcurrencyLimit:

    def test_below_the_limit_is_allowed(self):
        user = make_user()
        make_project(user["org_id"], user["id"])
        assert creative.throttle_refusal(user["org_id"]) is None

    def test_at_the_limit_is_refused(self):
        """The fast runaway: a loop can commit a month's minutes before any ceiling is hit."""
        user = make_user()
        for _ in range(vizard.max_concurrent_per_org()):
            make_project(user["org_id"], user["id"])
        refusal = creative.throttle_refusal(user["org_id"])
        assert refusal
        assert "in flight" in refusal
        assert "VIZARD_MAX_CONCURRENT_PER_ORG" in refusal

    @pytest.mark.parametrize("status", ["queued", "submitted", "processing", "retrieving"])
    def test_every_active_status_counts(self, status):
        user = make_user()
        for _ in range(vizard.max_concurrent_per_org()):
            make_project(user["org_id"], user["id"], status=status)
        assert creative.throttle_refusal(user["org_id"]) is not None

    @pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "blocked",
                                        "partially_completed"])
    def test_a_finished_project_stops_counting(self, status):
        """Counted from the table rather than a counter, so a cancellation frees a slot the
        moment the status changes -- no second number to keep in step."""
        user = make_user()
        for _ in range(vizard.max_concurrent_per_org() + 2):
            make_project(user["org_id"], user["id"], status=status)
        assert creative.throttle_refusal(user["org_id"]) is None

    def test_local_projects_do_not_count(self):
        """Throttling free work would be a limit with nothing behind it."""
        user = make_user()
        for _ in range(vizard.max_concurrent_per_org() + 3):
            make_project(user["org_id"], user["id"], provider="localclip")
        assert creative.throttle_refusal(user["org_id"]) is None

    def test_another_orgs_projects_do_not_count(self):
        mine = make_user()
        theirs = make_user()
        for _ in range(vizard.max_concurrent_per_org() + 2):
            make_project(theirs["org_id"], theirs["id"])
        assert creative.throttle_refusal(mine["org_id"]) is None

    def test_zero_disables_the_limit(self, monkeypatch):
        monkeypatch.setenv("VIZARD_MAX_CONCURRENT_PER_ORG", "0")
        monkeypatch.setenv("VIZARD_MAX_PER_DAY_PER_ORG", "0")
        user = make_user()
        for _ in range(12):
            make_project(user["org_id"], user["id"])
        assert creative.throttle_refusal(user["org_id"]) is None

    def test_a_nonsense_setting_falls_back_to_the_default(self, monkeypatch):
        """The value comes from the environment, so it can be anything."""
        monkeypatch.setenv("VIZARD_MAX_CONCURRENT_PER_ORG", "three")
        assert vizard.max_concurrent_per_org() == 3


# ---------------------------------------------------------------------------------------------
# the daily limit
# ---------------------------------------------------------------------------------------------

class TestDailyLimit:

    def test_the_slow_runaway_is_caught(self):
        """One every ten minutes never exceeds the concurrency limit and still empties the
        account by evening."""
        user = make_user()
        for _ in range(vizard.max_per_day_per_org()):
            make_project(user["org_id"], user["id"], status="completed")
        refusal = creative.throttle_refusal(user["org_id"])
        assert refusal
        assert "24 hours" in refusal
        assert "VIZARD_MAX_PER_DAY_PER_ORG" in refusal

    def test_the_window_rolls(self):
        """Yesterday's work does not hold today's hostage."""
        user = make_user()
        for _ in range(vizard.max_per_day_per_org() + 5):
            make_project(user["org_id"], user["id"], status="completed", age_hours=30)
        assert creative.throttle_refusal(user["org_id"]) is None

    def test_a_failed_project_still_counts_against_the_day(self):
        """Deliberately: a loop that fails every time has still called the provider every time,
        and the minutes may already be spent."""
        user = make_user()
        for _ in range(vizard.max_per_day_per_org()):
            make_project(user["org_id"], user["id"], status="failed")
        assert creative.throttle_refusal(user["org_id"]) is not None


# ---------------------------------------------------------------------------------------------
# the refusal reaches the caller
# ---------------------------------------------------------------------------------------------

class TestSubmissionIsRefused:

    def test_creation_is_refused_with_429(self):
        """429 rather than 400: the request is well formed and the answer is "not now", which is
        what a retrying client needs to be told apart from "never"."""
        user = make_user()
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                          storage_key, duration_s, probe)
                       VALUES (%s,'video','upload','upload','a.mp4','video/mp4',10,%s,%s,60,
                               '{}'::jsonb) RETURNING *""",
                    (user["org_id"], secrets.token_hex(32), f"s/{secrets.token_hex(6)}.mp4"))
        for _ in range(vizard.max_concurrent_per_org()):
            make_project(user["org_id"], user["id"])
        with pytest.raises(HTTPException) as exc:
            creative.create_vizard_project(
                org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
                campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
                clip_model=vizard.DEFAULT_CLIP_MODEL, subtitles=True, headline=True,
                remove_silence=False, auto_emoji=False, highlight_keywords=False,
                auto_broll=False, max_clip_number=None, keywords="", project_name="",
                template_id=None)
        assert exc.value.status_code == 429

    def test_nothing_is_written_when_refused(self):
        """The refusal happens before the insert, so a throttled attempt leaves no project and
        no session behind to confuse the listing."""
        user = make_user()
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                          storage_key, duration_s, probe)
                       VALUES (%s,'video','upload','upload','a.mp4','video/mp4',10,%s,%s,60,
                               '{}'::jsonb) RETURNING *""",
                    (user["org_id"], secrets.token_hex(32), f"s/{secrets.token_hex(6)}.mp4"))
        for _ in range(vizard.max_concurrent_per_org()):
            make_project(user["org_id"], user["id"])
        before = one("SELECT count(*) AS n FROM creative_sessions WHERE org_id = %s",
                     (user["org_id"],))["n"]
        with pytest.raises(HTTPException):
            creative.create_vizard_project(
                org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
                campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
                clip_model=vizard.DEFAULT_CLIP_MODEL, subtitles=True, headline=True,
                remove_silence=False, auto_emoji=False, highlight_keywords=False,
                auto_broll=False, max_clip_number=None, keywords="", project_name="",
                template_id=None)
        after = one("SELECT count(*) AS n FROM creative_sessions WHERE org_id = %s",
                    (user["org_id"],))["n"]
        assert after == before


# ---------------------------------------------------------------------------------------------
# transfer cost
# ---------------------------------------------------------------------------------------------

class TestTransferCost:

    def test_no_rate_means_unknown_rather_than_free(self):
        """Bandwidth is not free; it is unmetered by this application. Those are different
        claims and only one of them is true."""
        assert creative._transfer_cost(5 * 1024 ** 3) is None

    def test_a_configured_rate_is_applied_per_gigabyte(self, monkeypatch):
        monkeypatch.setenv("CREATIVE_USD_PER_GB_TRANSFER", "0.09")
        assert creative._transfer_cost(1024 ** 3) == pytest.approx(0.09)
        assert creative._transfer_cost(2 * 1024 ** 3) == pytest.approx(0.18)

    def test_a_nonsense_rate_is_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("CREATIVE_USD_PER_GB_TRANSFER", "cheap")
        assert creative._transfer_cost(1024 ** 3) is None

    def test_a_negative_rate_is_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("CREATIVE_USD_PER_GB_TRANSFER", "-1")
        assert creative._transfer_cost(1024 ** 3) is None

    def test_transfer_is_an_allowed_ledger_provider(self):
        """It has been in the vocabulary since 019 with nothing writing it."""
        org = make_org()
        creative.record_usage(org_id=org, provider="transfer", operation_type="test",
                              units=1.5, unit="GB_in", estimated=None)
        row = one("""SELECT * FROM creative_provider_usage
                      WHERE org_id = %s AND provider = 'transfer'""", (org,))
        assert row is not None
        assert row["estimated_cost"] is None

    def test_it_reaches_the_unified_usage_view(self):
        org = make_org()
        creative.record_usage(org_id=org, provider="transfer", operation_type="test",
                              units=1.5, unit="GB_in", estimated=None)
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'transfer'""", (org,))
        assert row is not None


# ---------------------------------------------------------------------------------------------
# voice cost
# ---------------------------------------------------------------------------------------------

class TestVoiceCost:

    def test_the_shipped_voice_has_no_rate_and_so_no_estimate(self):
        """edge-tts is free and needs no key, so a default rate here would invent a charge that
        does not exist."""
        assert creative.voice_cost(12000) is None

    def test_a_configured_rate_is_applied_per_thousand_characters(self, monkeypatch):
        monkeypatch.setenv("CREATIVE_USD_PER_1K_TTS_CHARS", "0.016")
        assert creative.voice_cost(1000) == pytest.approx(0.016)
        assert creative.voice_cost(10000) == pytest.approx(0.16)

    def test_recording_writes_a_tts_row(self):
        org = make_org()
        creative.record_voice_usage(org_id=org, campaign_id=None, characters=4200,
                                    provider_name="edge-tts", seconds=180.0)
        row = one("""SELECT * FROM creative_provider_usage
                      WHERE org_id = %s AND provider = 'tts'""", (org,))
        assert row is not None
        assert float(row["units_consumed"]) == 4200
        assert row["unit"] == "character"
        assert row["estimated_cost"] is None
        assert row["model_or_service"] == "edge-tts"

    def test_a_priced_provider_produces_an_estimate(self, monkeypatch):
        monkeypatch.setenv("CREATIVE_USD_PER_1K_TTS_CHARS", "0.016")
        org = make_org()
        creative.record_voice_usage(org_id=org, campaign_id=None, characters=2000,
                                    provider_name="elevenlabs")
        row = one("""SELECT * FROM creative_provider_usage
                      WHERE org_id = %s AND provider = 'tts'""", (org,))
        assert float(row["estimated_cost"]) == pytest.approx(0.032)

    def test_the_voiceover_stage_records_usage(self, monkeypatch, tmp_path):
        """End to end through the pipeline stage, because the stage is the only place that knows
        how much text was spoken."""
        user = make_user()
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar, artefacts)
                         VALUES (%s,'T','t','educational',%s::jsonb) RETURNING *""",
                      (user["org_id"],
                       '{"narration_final": "Spoken words here.",'
                       ' "script": {"short_hook": "Hook here."}}'))

        def fake_synthesise(text, destination, rate=None):
            destination.write_bytes(FAKE_MP3)
            return destination

        monkeypatch.setattr(video, "tts_available", lambda: (True, "stubbed"))
        monkeypatch.setattr(video, "_synthesise", fake_synthesise)
        monkeypatch.setattr(video, "_probe_duration", lambda _p: 12.0)
        video._voiceover(video.Project.load(project["id"]))
        row = one("""SELECT * FROM creative_provider_usage
                      WHERE org_id = %s AND provider = 'tts'""", (user["org_id"],))
        assert row is not None
        assert float(row["units_consumed"]) == len("Spoken words here.") + len("Hook here.")

    def test_a_ledger_failure_does_not_lose_the_voiceover(self, monkeypatch):
        """The audio has already been synthesised and stored by that point. Losing it to a
        bookkeeping error would be the expensive half failing for the cheap half's sake."""
        user = make_user()
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar, artefacts)
                         VALUES (%s,'T','t','educational',%s::jsonb) RETURNING *""",
                      (user["org_id"], '{"narration_final": "Words."}'))

        def fake_synthesise(text, destination, rate=None):
            destination.write_bytes(FAKE_MP3)
            return destination

        def exploding(**kwargs):
            raise RuntimeError("ledger down")

        monkeypatch.setattr(video, "tts_available", lambda: (True, "stubbed"))
        monkeypatch.setattr(video, "_synthesise", fake_synthesise)
        monkeypatch.setattr(video, "_probe_duration", lambda _p: 12.0)
        monkeypatch.setattr(creative, "record_voice_usage", exploding)
        out, _ = video._voiceover(video.Project.load(project["id"]))
        assert out["voiceover"]["key"]
