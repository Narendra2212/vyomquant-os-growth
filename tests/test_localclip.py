"""Free local clip extraction: transcribe, select, cut.

WHAT IS AND IS NOT VERIFIED HERE, STATED UP FRONT.

The transcriber is **not** exercised. faster-whisper is a worker-only dependency and a model
download, and a test that asserted a model's output would be testing the model. That is exactly
why `localclip.register_asr` exists: the selection heuristic is a pure function over timed
segments, and whether those segments came from a model or a fixture is irrelevant to it. So the
seam is used here as it was designed to be, and the ASR adapter itself is unverified -- the same
posture this repository already takes with Vizard, Adobe and Veo.

Everything that makes this feature good or bad *is* verified: which passages get chosen, that
they never overlap, that they start on a sentence boundary, the FFmpeg arguments, the refusals,
the state machine, and that a local clip is never labelled as a paid one.

THE TWO ASSERTIONS THAT MATTER MOST.

`test_highlights_never_overlap` -- overlapping clips are the same words published twice, and
nothing downstream would notice because each is a valid clip on its own.

`test_a_local_clip_is_never_recorded_as_a_paid_one` -- a local clip stored with
`provider='vizard'` would make the library's provenance filter and the cost dashboard both
claim money was spent that was not. That is the error this provider is most able to cause.
"""

import json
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
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import (auth, creative, jobs, localclip, main,  # noqa: E402
                            media, migrate, storage, video)
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.localclip import Highlight, Segment  # noqa: E402

_RUN = secrets.token_hex(4)
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setenv("LOCALCLIP_ENABLED", "true")
    # ffprobe and ffmpeg are both absent on this host, which is also true of the production web
    # host -- the whole reason this work runs on the media worker.
    monkeypatch.setattr(video, "probe_media",
                        lambda _p: {"width": 1080, "height": 1920, "duration_s": 42.0,
                                    "video_codec": "h264", "audio_codec": "aac", "raw": {}})
    monkeypatch.setattr(video, "ffmpeg_available", lambda: (True, "stubbed for tests"))


def speech(*phrases, start: float = 0.0, each: float = 5.0):
    """Build a transcript from phrases, one segment each."""
    out, at = [], start
    for phrase in phrases:
        out.append(Segment(at, at + each, phrase))
        at += each
    return out


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Local org {tag}", f"locorg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"loc-{tag}@x.test", f"Local {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def make_source(org_id, *, duration=600.0, probed=True, filename="walkthrough.mkv"):
    stored = storage.save_path.__self__ if False else None  # noqa: F841 - readability
    key = f"src/{secrets.token_hex(8)}.mkv"
    root = storage.MEDIA_ROOT / key
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_bytes(FAKE_MP4)
    return one("""INSERT INTO media_assets
                    (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                     storage_key, duration_s, probe)
                  VALUES (%s,'video','upload','obs',%s,'video/x-matroska',%s,%s,%s,%s,%s::jsonb)
                  RETURNING *""",
               (org_id, filename, len(FAKE_MP4), secrets.token_hex(32), key, duration,
                json.dumps({"ok": True}) if probed else None))


# ---------------------------------------------------------------------------------------------
# scoring components
# ---------------------------------------------------------------------------------------------

class TestScoring:

    def test_a_question_scores_as_a_hook(self):
        assert localclip._hook_strength("Why does your backtest lie?") > \
            localclip._hook_strength("and then we move on to the next part")

    def test_a_number_scores_as_a_hook(self):
        assert localclip._hook_strength("90 percent of backtests fail") > 0

    def test_direct_address_scores_as_a_hook(self):
        assert localclip._hook_strength("You are overfitting and do not know it") > 0

    def test_hook_strength_is_bounded(self):
        """Three signals at once must not let one window dominate the whole selection."""
        assert localclip._hook_strength("Why do you lose 90 percent?") <= 1.0

    def test_empty_text_has_no_hook(self):
        assert localclip._hook_strength("   ") == 0.0

    def test_density_is_normalised_and_bounded(self):
        assert localclip._density(0, 10) == 0.0
        assert localclip._density(1000, 10) == 1.0
        # 15 words in 10s is 1.5/s against the 2.5/s ceiling, so comfortably mid-range. The
        # first version used 25 in 10s, which is exactly the ceiling and so is not strictly
        # below 1 -- a boundary the assertion should not have straddled.
        assert 0 < localclip._density(15, 10) < 1

    def test_density_of_zero_length_is_zero_rather_than_an_error(self):
        """Segment boundaries come from a model and can be degenerate."""
        assert localclip._density(10, 0) == 0.0

    def test_a_window_ending_on_a_sentence_outscores_one_that_does_not(self):
        finished = speech("You are overfitting your backtest and here is why.",
                          "The holdout period is the only honest test.")
        cut_off = speech("You are overfitting your backtest and here is why.",
                         "The holdout period is the only honest")
        better, _ = localclip.score_window(finished, target=10)
        worse, _ = localclip.score_window(cut_off, target=10)
        assert better > worse

    def test_the_reason_says_how_the_score_was_reached(self):
        """A score with no explanation is a number nobody can act on."""
        _, reason = localclip.score_window(
            speech("Why does your backtest lie to you?"), target=5)
        assert "words" in reason
        assert "density" in reason
        assert "hook" in reason

    def test_an_empty_window_scores_zero(self):
        assert localclip.score_window([], target=30) == (0.0, "empty")


# ---------------------------------------------------------------------------------------------
# titles
# ---------------------------------------------------------------------------------------------

class TestTitles:

    def test_the_title_is_the_opening_sentence(self):
        title = localclip._title_from(
            speech("Most backtests lie. ", "And here is the reason why they do."))
        assert title == "Most backtests lie."

    def test_a_long_opening_is_trimmed_at_a_word_boundary(self):
        title = localclip._title_from(speech("word " * 100), limit=50)
        assert len(title) <= 50
        assert not title.endswith("wor")

    def test_an_empty_transcript_gives_an_empty_title(self):
        assert localclip._title_from([]) == ""

    def test_whitespace_is_collapsed(self):
        assert localclip._title_from([Segment(0, 1, "  a\n\n b  ")]) == "a b"


# ---------------------------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------------------------

class TestSelection:

    def _long_transcript(self, n=40):
        phrases = []
        for i in range(n):
            if i % 5 == 0:
                phrases.append(f"Why do {i} percent of backtests fail? Here is the reason.")
            else:
                phrases.append(f"This is ordinary filler sentence number {i} and it continues.")
        return speech(*phrases, each=5.0)

    def test_highlights_never_overlap(self):
        """Overlapping clips are the same words published twice, and each would look valid."""
        chosen = localclip.select_highlights(self._long_transcript(), target=30, limit=6)
        assert len(chosen) >= 2
        for earlier, later in zip(chosen, chosen[1:]):
            assert earlier.end <= later.start, (earlier, later)

    def test_highlights_come_back_in_timeline_order(self):
        """The order an operator reviews a recording in. The score travels with each highlight,
        so ranking is not lost by ordering this way."""
        chosen = localclip.select_highlights(self._long_transcript(), target=30, limit=5)
        assert [h.start for h in chosen] == sorted(h.start for h in chosen)

    def test_a_highlight_starts_on_a_segment_boundary(self):
        """Which is what stops a clip opening mid-sentence."""
        segments = self._long_transcript()
        starts = {s.start for s in segments}
        for highlight in localclip.select_highlights(segments, target=30, limit=4):
            assert highlight.start in starts

    def test_the_limit_is_respected(self):
        assert len(localclip.select_highlights(self._long_transcript(), target=20, limit=3)) <= 3

    def test_windows_under_the_minimum_are_rejected(self):
        """A six-second clip is not a clip."""
        assert localclip.select_highlights(speech("Short.", each=3.0),
                                           target=45, minimum=20) == []

    def test_an_empty_transcript_selects_nothing(self):
        assert localclip.select_highlights([], target=45) == []

    def test_a_hooked_passage_is_preferred_over_filler(self):
        """The whole point of the heuristic. A transcript with one obvious hook should produce a
        clip that starts at it."""
        segments = (speech("Filler one continues onward.", "Filler two continues onward.",
                           each=6.0)
                    + speech("Why do 90 percent of backtests fail? Because they are fitted.",
                             start=12.0, each=6.0)
                    + speech("Filler three continues onward.", "Filler four continues onward.",
                             start=18.0, each=6.0))
        chosen = localclip.select_highlights(segments, target=12, minimum=6, limit=1)
        assert chosen
        assert "Why do 90 percent" in chosen[0].text

    def test_segments_arriving_out_of_order_are_sorted(self):
        """Defensive: segment order comes from a model, and a highlight built from unsorted
        input would have an end before its start."""
        unsorted = [Segment(30, 40, "Later sentence here."),
                    Segment(0, 10, "Earlier sentence here."),
                    Segment(10, 20, "Middle sentence here.")]
        for highlight in localclip.select_highlights(unsorted, target=20, minimum=10):
            assert highlight.end > highlight.start

    def test_each_highlight_carries_its_score_and_reason(self):
        for highlight in localclip.select_highlights(self._long_transcript(), target=30,
                                                      limit=3):
            assert 0 <= highlight.score <= 1
            assert highlight.reason
            assert highlight.title


# ---------------------------------------------------------------------------------------------
# the FFmpeg command
# ---------------------------------------------------------------------------------------------

class TestCutCommand:

    def _cmd(self, aspect="9:16"):
        highlight = Highlight(start=12.5, end=57.5, title="t", text="x", score=0.5, reason="r")
        return localclip.cut_command(
            __import__("pathlib").Path("/in.mkv"),
            __import__("pathlib").Path("/out.mp4"), highlight, aspect)

    def test_the_seek_precedes_the_input(self):
        """`-ss` before `-i` is the fast seek. After `-i` it decodes from zero, which on a
        one-hour recording is the difference between a second and a minute per clip."""
        cmd = self._cmd()
        assert cmd.index("-ss") < cmd.index("-i")

    def test_the_duration_is_the_highlight_length(self):
        cmd = self._cmd()
        assert cmd[cmd.index("-t") + 1] == "45.000"
        assert cmd[cmd.index("-ss") + 1] == "12.500"

    def test_the_filter_fills_then_crops(self):
        """`force_original_aspect_ratio=increase` then `crop` is what makes one filter work for
        a 4:3 screen recording and a 21:9 export without a per-source branch."""
        vf = self._cmd()[self._cmd().index("-vf") + 1]
        assert "force_original_aspect_ratio=increase" in vf
        assert "crop=1080:1920" in vf
        assert vf.index("scale=") < vf.index("crop=")

    def test_it_re_encodes_rather_than_stream_copies(self):
        """A stream copy can only cut on a keyframe, so the clip would start seconds away from
        the chosen moment -- and the aspect change needs a filter graph regardless."""
        cmd = self._cmd()
        assert "libx264" in cmd
        assert "copy" not in cmd

    @pytest.mark.parametrize("aspect,expected", [
        ("9:16", "crop=1080:1920"), ("1:1", "crop=1080:1080"),
        ("4:5", "crop=1080:1350"), ("16:9", "crop=1920:1080"),
    ])
    def test_every_aspect_produces_its_geometry(self, aspect, expected):
        assert expected in self._cmd(aspect)[self._cmd(aspect).index("-vf") + 1]

    def test_an_unknown_aspect_falls_back_rather_than_failing(self):
        """The value reaches here from a form field."""
        assert "crop=1080:1920" in self._cmd("garbage")[self._cmd("garbage").index("-vf") + 1]

    def test_faststart_is_set(self):
        """So a clip plays before it has fully downloaded, which every platform preview does."""
        assert "+faststart" in self._cmd()


# ---------------------------------------------------------------------------------------------
# metadata compatibility
# ---------------------------------------------------------------------------------------------

class TestMetadataShape:

    def test_it_matches_the_keys_the_vizard_adapter_writes(self):
        """So the clip-to-draft copy builder reads one shape regardless of provider. If these
        drift, drafting a local clip silently produces an empty body."""
        highlight = Highlight(start=0, end=30, title="A title", text="Some words.",
                              score=0.75, reason="because")
        meta = localclip.captions_metadata(highlight)
        assert set(meta) >= {"title", "transcript", "viral_score", "viral_reason"}
        assert meta["title"] == "A title"
        assert meta["transcript"] == "Some words."

    def test_the_draft_builder_can_read_it(self):
        """The compatibility claim, asserted by actually running the other feature's code."""
        highlight = Highlight(start=0, end=30, title="Why backtests lie",
                              text="Because they are fitted.", score=0.8, reason="r")
        clip = {"captions_metadata": localclip.captions_metadata(highlight),
                "title": "", "external_clip_id": "local-01", "id": 1}
        title, body = creative.draft_copy_from_clip(clip, {})
        assert title == "Why backtests lie"
        assert "fitted" in body

    def test_the_score_is_not_presented_as_a_performance_claim(self):
        meta = localclip.captions_metadata(
            Highlight(start=0, end=30, title="t", text="x", score=0.9, reason="dense"))
        assert "Local heuristic" in meta["viral_reason"]


# ---------------------------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------------------------

class TestReadiness:

    def test_it_is_off_by_default(self, monkeypatch):
        monkeypatch.delenv("LOCALCLIP_ENABLED", raising=False)
        assert localclip.enabled() is False
        ok, problems = localclip.ready()
        assert not ok
        assert any("switched off" in p for p in problems)

    def test_a_registered_transcriber_counts_as_available(self):
        """The seam's other purpose: a deployment can supply its own ASR."""
        previous = localclip.register_asr(lambda path, **kw: [])
        try:
            ok, why = localclip.asr_available()
            assert ok
            assert "registered" in why
        finally:
            localclip.register_asr(previous)

    def test_missing_ffmpeg_is_reported(self, monkeypatch):
        monkeypatch.setattr(video, "ffmpeg_available", lambda: (False, "not on PATH"))
        localclip.register_asr(lambda path, **kw: [])
        ok, problems = localclip.ready()
        assert not ok
        assert any("FFmpeg" in p for p in problems)


# ---------------------------------------------------------------------------------------------
# creating a run
# ---------------------------------------------------------------------------------------------

class TestCreateRun:

    def test_a_project_is_recorded_as_the_local_provider(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"])
        assert project["provider"] == "localclip"
        assert project["status"] == "queued"
        assert project["source_media_asset_id"] == asset["id"]

    def test_the_run_is_queued_as_a_heavy_job(self):
        """Transcription is minutes of CPU. On the web host it would starve the API."""
        user = make_user()
        asset = make_source(user["org_id"])
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"])
        job = one("SELECT * FROM jobs WHERE idempotency_key = %s",
                  (f"localclip:project:{project['id']}:run",))
        assert job is not None
        assert job["kind"] == "localclip_run"
        assert "localclip_run" in jobs.HEAVY_KINDS

    def test_a_matroska_recording_needs_no_preparation(self):
        """The difference from Vizard that matters most in practice: OBS writes .mkv, Vizard
        refuses it, and this reads it directly because nothing is uploaded anywhere."""
        user = make_user()
        asset = make_source(user["org_id"], filename="walkthrough.mkv")
        assert creative.needs_remux_for_clipping(asset) is True
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"])
        assert project["status"] == "queued"

    def test_an_unprobed_source_is_refused(self):
        user = make_user()
        asset = make_source(user["org_id"], probed=False, duration=None)
        with pytest.raises(HTTPException) as exc:
            creative.create_local_project(org_id=user["org_id"], asset_id=asset["id"],
                                          actor_id=user["id"])
        assert exc.value.status_code == 400
        assert "probed" in str(exc.value.detail)

    def test_an_over_length_source_is_refused_at_submission(self):
        """Kinder than a job that looks stuck for three hours."""
        user = make_user()
        asset = make_source(user["org_id"], duration=99999.0)
        with pytest.raises(HTTPException) as exc:
            creative.create_local_project(org_id=user["org_id"], asset_id=asset["id"],
                                          actor_id=user["id"])
        assert "minutes" in str(exc.value.detail)

    def test_another_orgs_asset_is_a_404(self):
        mine = make_user()
        theirs = make_user()
        asset = make_source(theirs["org_id"])
        with pytest.raises(HTTPException) as exc:
            creative.create_local_project(org_id=mine["org_id"], asset_id=asset["id"],
                                          actor_id=mine["id"])
        assert exc.value.status_code == 404

    def test_the_chosen_settings_are_recorded_on_the_project(self):
        """So a re-run uses what the operator chose rather than today's defaults."""
        user = make_user()
        asset = make_source(user["org_id"])
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            aspect_ratio="1:1", target_seconds=30, max_clip_number=3)
        config = project["configuration"]
        assert config["aspect_ratio"] == "1:1"
        assert config["target_seconds"] == 30
        assert config["max_clips"] == 3

    def test_an_unknown_aspect_falls_back(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
            aspect_ratio="vertical-ish")
        assert project["configuration"]["aspect_ratio"] == localclip.DEFAULT_ASPECT


# ---------------------------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------------------------

class TestRun:

    def _run(self, user, asset, *, segments=None, cut_fails_on=None, **kwargs):
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"], **kwargs)
        segments = segments if segments is not None else speech(
            *[f"Why does sentence {i} matter? Here is the answer." for i in range(12)],
            each=6.0)
        previous = localclip.register_asr(lambda path, **kw: segments)

        calls = []

        def fake_cut(source, destination, highlight, aspect, **kw):
            calls.append((highlight, aspect))
            if cut_fails_on is not None and len(calls) == cut_fails_on:
                raise RuntimeError("ffmpeg exploded")
            destination.write_bytes(FAKE_MP4)
            return destination

        original_cut = localclip.cut
        localclip.cut = fake_cut
        try:
            result = creative.local_run_job({"payload": {"project_id": project["id"]}})
        finally:
            localclip.cut = original_cut
            localclip.register_asr(previous)
        return project, result, calls

    def test_clips_are_stored_and_the_project_completes(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project, result, calls = self._run(user, asset, max_clip_number=3)
        assert result["clips"] == len(calls) > 0
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "completed"
        assert row["clips_stored"] == result["clips"]

    def test_a_local_clip_is_never_recorded_as_a_paid_one(self):
        """The error this provider is most able to cause: provenance claiming money was spent."""
        user = make_user()
        asset = make_source(user["org_id"])
        project, _, _ = self._run(user, asset, max_clip_number=2)
        clips = q("""SELECT a.provider FROM vizard_clips k
                       JOIN media_assets a ON a.id = k.media_asset_id
                      WHERE k.vizard_project_id = %s""", (project["id"],))
        assert clips
        for clip in clips:
            assert clip["provider"] == "localclip"

    def test_the_new_provenance_value_is_in_the_library_vocabulary(self):
        """Otherwise the insert violates the CHECK and the whole run fails at the last step."""
        assert "localclip" in media.PROVIDERS
        assert "localclip" in media.PROVIDER_LABELS

    def test_stored_clips_are_findable_by_the_library_filter(self):
        user = make_user()
        asset = make_source(user["org_id"])
        self._run(user, asset, max_clip_number=2)
        found = media.list_assets(user["org_id"], provider="localclip")
        assert found
        assert all(a["provider"] == "localclip" for a in found)

    def test_clip_rows_carry_the_selection_metadata(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project, _, _ = self._run(user, asset, max_clip_number=2)
        clip = one("""SELECT * FROM vizard_clips WHERE vizard_project_id = %s
                       ORDER BY id LIMIT 1""", (project["id"],))
        assert clip["status"] == "stored"
        assert clip["captions_metadata"]["transcript"]
        assert "start_seconds" in clip["metadata"]

    def test_usage_is_recorded_as_unpriced_rather_than_free(self):
        """Worker CPU is a real cost this system does not meter. A zero would state the run was
        free, which is the one thing the cost rendering must never say."""
        user = make_user()
        asset = make_source(user["org_id"])
        project, _, _ = self._run(user, asset, max_clip_number=2)
        usage = one("""SELECT * FROM creative_provider_usage
                        WHERE request_reference = %s""",
                    (f"localclip:project:{project['id']}",))
        assert usage is not None
        assert usage["provider"] == "ffmpeg"
        assert usage["estimated_cost"] is None

    def test_the_run_is_claimed_once(self):
        """A second delivery of the same job must not transcribe the recording again."""
        user = make_user()
        asset = make_source(user["org_id"])
        project, _, _ = self._run(user, asset, max_clip_number=2)
        again = creative.local_run_job({"payload": {"project_id": project["id"]}})
        assert "skipped" in again

    def test_one_failed_cut_does_not_lose_the_others(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project, result, calls = self._run(user, asset, max_clip_number=3, cut_fails_on=1)
        assert result["clips"] == len(calls) - 1
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "partially_completed"
        failed = one("""SELECT * FROM vizard_clips
                         WHERE vizard_project_id = %s AND status = 'failed'""",
                     (project["id"],))
        assert failed is not None
        assert "ffmpeg exploded" in failed["last_error"]

    def test_a_recording_with_no_speech_fails_with_a_reason(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project, result, _ = self._run(user, asset, segments=[])
        assert "failed" in result
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert row["status"] == "failed"
        assert "no narration" in row["error"] or "nothing" in row["error"].lower()

    def test_speech_too_short_to_clip_fails_with_the_setting_to_change(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project, result, _ = self._run(user, asset, segments=speech("Hi.", each=2.0))
        assert "failed" in result
        row = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert "LOCALCLIP_MIN_SECONDS" in row["error"]

    def test_a_disabled_deployment_blocks_rather_than_fails(self, monkeypatch):
        """`blocked` needs a person; `failed` is retried. Switching the feature off is not a
        transient condition."""
        user = make_user()
        asset = make_source(user["org_id"])
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"])
        monkeypatch.setenv("LOCALCLIP_ENABLED", "false")
        result = creative.local_run_job({"payload": {"project_id": project["id"]}})
        assert "blocked" in result
        assert one("SELECT status FROM vizard_projects WHERE id = %s",
                   (project["id"],))["status"] == "blocked"

    def test_a_deleted_source_fails_with_a_reason(self):
        user = make_user()
        asset = make_source(user["org_id"])
        project = creative.create_local_project(
            org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"])
        q("UPDATE vizard_projects SET source_media_asset_id = NULL WHERE id = %s",
          (project["id"],))
        localclip.register_asr(lambda path, **kw: [])
        result = creative.local_run_job({"payload": {"project_id": project["id"]}})
        assert "failed" in result


# ---------------------------------------------------------------------------------------------
# the route and the page
# ---------------------------------------------------------------------------------------------

class TestRoute:

    def test_the_route_queues_a_run(self):
        user = make_user("editor")
        asset = make_source(user["org_id"])
        response = client_for(user).post(
            "/admin/creative/localclip/submit",
            data={"asset_id": asset["id"], "aspect_ratio": "9:16",
                  "target_seconds": "40", "max_clip_number": "4"},
            follow_redirects=False)
        assert response.status_code == 303
        project = one("""SELECT * FROM vizard_projects WHERE org_id = %s
                          ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert project["provider"] == "localclip"
        assert response.headers["location"] == f"/admin/creative/vizard/{project['id']}"

    def test_a_viewer_cannot_submit(self):
        user = make_user("viewer")
        asset = make_source(user["org_id"])
        response = client_for(user).post(
            "/admin/creative/localclip/submit", data={"asset_id": asset["id"]},
            follow_redirects=False)
        assert response.status_code == 403

    def test_a_refusal_becomes_a_message(self):
        user = make_user("editor")
        asset = make_source(user["org_id"], probed=False, duration=None)
        response = client_for(user).post(
            "/admin/creative/localclip/submit", data={"asset_id": asset["id"]},
            follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    def test_the_page_offers_the_free_provider_and_says_what_it_is_not(self):
        user = make_user("admin")
        make_source(user["org_id"])
        raw = client_for(user).get("/admin/creative/vizard").text
        body = " ".join(raw.split())
        assert "/admin/creative/localclip/submit" in body
        assert "costs nothing per clip" in body
        assert "not as good as Vizard" in body

    def test_the_listing_distinguishes_the_two_providers(self):
        user = make_user("admin")
        asset = make_source(user["org_id"])
        creative.create_local_project(org_id=user["org_id"], asset_id=asset["id"],
                                      actor_id=user["id"])
        body = client_for(user).get("/admin/creative/vizard").text
        assert "Local (free)" in body

    def test_an_unpriced_vizard_project_is_not_called_free(self):
        """`free` is true of a local run and false of a Vizard run with no rate configured --
        there the minutes were spent and the price is merely unknown."""
        user = make_user("admin")
        asset = make_source(user["org_id"], filename="clip.mp4")
        one("""INSERT INTO vizard_projects
                 (org_id, source_media_asset_id, requested_by, provider, status, configuration)
               VALUES (%s,%s,%s,'vizard','completed','{}'::jsonb) RETURNING *""",
            (user["org_id"], asset["id"], user["id"]))
        body = client_for(user).get("/admin/creative/vizard").text
        assert "unknown" in body
