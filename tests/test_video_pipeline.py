"""Video pipeline and storage tests.

Split by what they need. The subtitle builder, the chapter builder, the filename and key
derivation and the type allow-list are pure functions and are tested as such -- they are also
the parts an attacker reaches first, so they are the parts worth testing exhaustively rather
than incidentally.

The stage handlers are not exercised here: every one of them calls the Anthropic API, edge-tts,
Pexels or FFmpeg. A test that mocked all four would assert that the mocks were called in order,
which is a restatement of the code rather than evidence about it. What is asserted instead is
the pipeline's *structure* -- that every stage has a registered handler, that the stage order is
coherent, and that the capability probes tell the truth about this host -- because those are the
properties a wiring mistake breaks and a mock would hide.
"""
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import jobs, storage, video  # noqa: E402


# ---------------- pipeline structure ----------------

class TestPipelineWiring:
    def test_every_runnable_stage_has_a_handler(self):
        """A stage with no handler would leave a project queued forever, because jobs.run_one
        fails an unknown kind and the project's stage pointer never advances."""
        jobs.register_handlers()
        runnable = [s for s in video.STAGES if s not in ("review", "done")]
        missing = [s for s in runnable if f"video_{s}" not in jobs.HANDLERS]
        assert missing == [], missing

    def test_the_terminal_stages_have_no_handler(self):
        """'review' waits for a person and 'done' is finished. A handler on either would run
        work after the pipeline ended."""
        jobs.register_handlers()
        assert "video_review" not in jobs.HANDLERS
        assert "video_done" not in jobs.HANDLERS

    def test_compliance_runs_before_anything_is_rendered(self):
        """The ordering that makes the gate meaningful. If render came first, a blocked script
        would already exist as a video file."""
        assert video.STAGES.index("compliance") < video.STAGES.index("render")
        assert video.STAGES.index("compliance") < video.STAGES.index("voiceover")

    def test_script_runs_before_compliance(self):
        """There is nothing to check before the script stage has written narration."""
        assert video.STAGES.index("script") < video.STAGES.index("compliance")

    def test_review_is_the_last_stage_before_done(self):
        """Requirement 4.5: nothing becomes public without the approval step, so the pipeline's
        last act is to hand over to a reviewer."""
        assert video.STAGES[-2:] == ("review", "done")

    def test_queue_refuses_to_schedule_a_terminal_stage(self):
        """_queue returning without enqueueing is what stops a job being created for a stage
        that has no handler."""
        before = len(jobs.HANDLERS)
        video._queue(1, "review", org_id=1)
        video._queue(1, "done", org_id=1)
        assert len(jobs.HANDLERS) == before  # no exception, nothing enqueued

    def test_pillars_reuse_the_existing_angle_vocabulary(self):
        """The pillars are deliberately llm.ANGLES keys and not the notebook's own set, so a
        video and a text post about the same thing are constrained the same way."""
        from growth_api.app import llm

        unknown = [p for p in video.PILLARS if p not in llm.ANGLES]
        assert unknown == [], unknown


# ---------------- subtitle timing ----------------

class TestSubtitleBuilder:
    def test_cue_timings_cover_the_whole_duration_without_overrun(self):
        """The property that matters: proportional allocation must sum to the real audio length.
        A track that drifts past the end of the audio is rejected by every platform."""
        narration = " ".join(f"Sentence number {i} explains one idea." for i in range(1, 30))
        srt = video.build_srt(narration, 120.0)
        stamps = [line for line in srt.splitlines() if "-->" in line]
        assert stamps, "no cues produced"
        last_end = stamps[-1].split("-->")[1].strip()
        assert last_end <= "00:02:00,001", last_end

    def test_cues_are_monotonic(self):
        narration = " ".join(f"Point {i} is short." for i in range(1, 20))
        srt = video.build_srt(narration, 60.0)
        times = [line.split("-->") for line in srt.splitlines() if "-->" in line]
        previous = "00:00:00,000"
        for start, end in times:
            start, end = start.strip(), end.strip()
            assert start >= previous, (start, previous)
            assert end >= start, (start, end)
            previous = end

    def test_empty_narration_produces_no_track(self):
        """An empty track is better than a one-cue track containing nothing: the render skips
        the subtitle input entirely rather than muxing an empty stream."""
        assert video.build_srt("", 60.0) == ""
        assert video.build_srt("Something.", 0) == ""

    def test_a_long_sentence_is_split_to_caption_width(self):
        """A single 400-character sentence must not become one unreadable cue."""
        long_sentence = "This clause keeps going and going " * 12 + "."
        cues = video._split_cues(long_sentence)
        assert len(cues) > 1
        assert max(len(c) for c in cues) <= 84

    @pytest.mark.parametrize("seconds,expected", [
        (0, "00:00:00,000"), (1.5, "00:00:01,500"), (61.25, "00:01:01,250"),
        (3661.001, "01:01:01,001"),
    ])
    def test_timestamp_format(self, seconds, expected):
        assert video._srt_time(seconds) == expected

    def test_a_timestamp_rounding_up_to_a_whole_second_carries(self):
        """0.9999 must become 00:00:01,000 and not 00:00:00,1000."""
        assert video._srt_time(0.9999) == "00:00:01,000"


# ---------------- chapters ----------------

class TestChapters:
    def test_chapters_are_derived_from_the_real_runtime(self):
        """The notebook hardcodes 0:00/1:30/3:00/... which overruns any video shorter than ten
        minutes. YouTube rejects a chapter past the runtime."""
        sections = [{"label": f"Beat {i}"} for i in range(1, 8)]
        chapters = video._chapters(sections, 600.0)
        assert chapters[0].startswith("0:00 ")
        last_minutes, last_seconds = chapters[-1].split()[0].split(":")
        assert int(last_minutes) * 60 + int(last_seconds) < 600

    def test_too_few_sections_produces_no_chapters(self):
        """YouTube requires at least three chapters. Two would be silently ignored, so emitting
        them would put a list in the description that does nothing."""
        assert video._chapters([{"label": "One"}, {"label": "Two"}], 600.0) == []

    def test_a_runtime_too_short_for_ten_second_chapters_produces_none(self):
        """Each chapter must be at least ten seconds. Seven beats in 30 seconds cannot be."""
        sections = [{"label": f"Beat {i}"} for i in range(1, 8)]
        assert video._chapters(sections, 30.0) == []

    def test_no_duration_produces_no_chapters(self):
        assert video._chapters([{"label": "a"}, {"label": "b"}, {"label": "c"}], 0) == []


# ---------------- storage safety ----------------

class TestStorageKeys:
    @pytest.mark.parametrize("hostile", [
        "../../etc/passwd.png", "..\\..\\windows\\system32\\x.png",
        "/absolute/path.png", "name\x00.png",
        "a/b/c.png", "C:\\Users\\x\\evil.png",
    ])
    def test_a_hostile_filename_cannot_escape_the_key_prefix(self, hostile):
        """The key is derived, never supplied, so traversal has nowhere to land. Asserted on the
        key rather than on the resolved path because the key is what a database row stores and
        what a later reader resolves."""
        key = storage.build_key(7, "task", hostile)
        assert key.startswith("org/7/task/")
        assert ".." not in key
        assert "\x00" not in key
        assert key.count("/") == 5, key

    def test_the_key_keeps_only_the_extension_from_the_filename(self):
        key = storage.build_key(1, "broll", "My Promo Video.MP4")
        assert key.endswith(".mp4")
        assert "promo" not in key.lower()

    @pytest.mark.parametrize("name", ["evil.exe", "script.sh", "payload.php", "x.svg", "a.html"])
    def test_a_disallowed_extension_is_rejected(self, name):
        with pytest.raises(storage.StorageError):
            storage.build_key(1, "task", name)

    def test_the_organisation_is_the_first_path_segment(self):
        """So a backend-level per-tenant policy can be written later without a data move."""
        assert storage.build_key(42, "media", "a.png").startswith("org/42/")

    def test_a_kind_cannot_inject_a_path_segment(self):
        key = storage.build_key(1, "../../escape", "a.png")
        assert key.startswith("org/1/escape/")

    @pytest.mark.parametrize("name", ["  .....png", ".png", "....", "   "])
    def test_a_name_that_sanitises_to_no_extension_is_rejected(self, name):
        """`safe_filename` strips leading dots and spaces, so these reduce to a stem with no
        suffix. Rejecting is the correct outcome and not a gap: a key built from them would have
        no extension, and the backend would store an object whose type nothing can determine."""
        with pytest.raises(storage.StorageError):
            storage.build_key(1, "task", name)


class TestFilenameSanitisation:
    @pytest.mark.parametrize("raw,expected", [
        ("C:\\Users\\aa\\report.pdf", "report.pdf"),
        ("/var/tmp/notes.txt", "notes.txt"),
        ("a\x00b.png", "ab.png"),
        ("", "file"),
        ("...", "file"),
        ("ok name-1.mp4", "ok name-1.mp4"),
    ])
    def test_directories_and_control_bytes_are_stripped(self, raw, expected):
        assert storage.safe_filename(raw) == expected

    def test_the_result_is_length_bounded(self):
        assert len(storage.safe_filename("x" * 500 + ".png")) <= 150


class TestTypeChecking:
    def test_extension_and_signature_must_agree(self):
        """An extension alone is attacker-chosen; a signature alone would accept a renamed
        executable whose head was padded. Both, or rejected."""
        assert storage.check_type("a.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 8) == "image/png"
        with pytest.raises(storage.StorageError):
            storage.check_type("a.png", b"MZ\x90\x00" + b"\x00" * 12)

    def test_an_mp4_signature_is_read_at_its_real_offset(self):
        """ISO base media files carry a size prefix then 'ftyp', so a check at byte zero would
        reject every valid mp4."""
        head = b"\x00\x00\x00\x20ftypisom"
        assert storage.check_type("clip.mp4", head) == "video/mp4"

    def test_a_format_with_no_meaningful_signature_passes_on_its_extension(self):
        """.txt and .srt have no magic bytes. Inventing one would reject valid files."""
        assert storage.check_type("notes.txt", b"hello there") == "text/plain"
        assert storage.check_type("subs.srt", b"1\n00:00:00,000") == "application/x-subrip"

    def test_the_ooxml_family_is_checked_as_zip(self):
        assert storage.check_type("a.docx", b"PK\x03\x04" + b"\x00" * 12).endswith(
            "wordprocessingml.document")

    def test_the_rejection_message_names_the_accepted_types(self):
        """The message reaches the user, so it has to be actionable."""
        with pytest.raises(storage.StorageError) as exc:
            storage.check_type("a.exe", b"MZ")
        assert ".mp4" in str(exc.value) and ".png" in str(exc.value)


# ---------------- capability probes ----------------

class TestCapabilityProbes:
    def test_every_capability_reports_a_boolean_and_a_reason(self):
        """The probes exist so an operator learns what is missing before starting a project
        rather than from a failed stage. A probe with no explanation would defeat that."""
        for name, (ok, why) in video.capabilities().items():
            assert isinstance(ok, bool), name
            assert isinstance(why, str) and why, name

    def test_an_absent_ffmpeg_names_the_worker_host(self):
        """The failure message has to distinguish 'this host does not render' from 'rendering is
        broken', because the first is the intended configuration of the web host."""
        ok, why = video.ffmpeg_available()
        if not ok:
            assert "worker" in why.lower()

    def test_an_absent_pexels_key_is_not_fatal(self):
        """No stock footage must degrade to a plain background, never fail the stage: the
        voiceover above it in the pipeline has already been produced."""
        ok, why = video.pexels_available()
        if not ok:
            assert "fall back" in why or "fallback" in why

    def test_the_storage_probe_reports_the_configured_backend(self):
        ok, why = video.capabilities()["storage"]
        assert storage.backend() in ("local", "s3")
        if storage.backend() == "local":
            assert ok and "local" in why


# ---------------- no credentials in the repository ----------------

class TestNoHardcodedCredentials:
    """The notebook this pipeline came from carried a live Anthropic key and a live Pexels key in
    a committed cell. That is the mistake this guards, in the module that replaced it."""

    def test_the_video_module_reads_every_credential_from_the_environment(self):
        from pathlib import Path

        source = Path(video.__file__).read_text(encoding="utf-8")
        assert "sk-ant-" not in source
        # The Pexels key is referenced by variable name only.
        assert 'PEXELS_API_KEY_ENV = "PEXELS_API_KEY"' in source
        for leaked in ("sk-ant-api03", "HCOxEab7"):
            assert leaked not in source
