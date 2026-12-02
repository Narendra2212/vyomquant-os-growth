"""The speech provider seam: selection, refusal, and the post-conditions a provider cannot skip.

No database and no network. These exercise the seam itself rather than any backend: edge-tts is
not installed in the test environment, which is the point -- the probe has to report that rather
than the stage discovering it.

WHY A SEAM IS WORTH TESTING WHEN THERE IS ONLY ONE PROVIDER. The claim being made is "a second
provider can be added without editing the pipeline", and the only way that claim can be checked
today is by registering a fake one and showing the voiceover path uses it. Without this file the
claim is an assertion in a comment.
"""
import os
from pathlib import Path

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import video  # noqa: E402


@pytest.fixture
def registry(monkeypatch):
    """A copy of the provider registry, restored afterwards.

    `VOICE_PROVIDERS` is module state, so a test that registered a fake into the real dict would
    leave it there for every later test in the session.
    """
    monkeypatch.setattr(video, "VOICE_PROVIDERS", dict(video.VOICE_PROVIDERS))
    return video.VOICE_PROVIDERS


def fake_provider(name="fake", *, ok=True, why="ready", writes=b"ID3fake-audio-payload"):
    calls = []

    def available():
        return ok, why

    def synthesise(text, destination, *, voice, rate):
        calls.append({"text": text, "destination": Path(destination), "voice": voice,
                      "rate": rate})
        Path(destination).write_bytes(writes)
        return Path(destination)

    provider = video.VoiceProvider(name=name, available=available, synthesise=synthesise)
    provider_calls = calls
    return provider, provider_calls


class TestDefaultProvider:
    def test_edge_tts_is_registered_and_is_the_default(self):
        """edge-tts stays the default and stays mandatory-free: it is keyless, costs nothing,
        and every existing project was voiced with it."""
        assert "edge-tts" in video.VOICE_PROVIDERS
        assert video.VOICE_PROVIDER == "edge-tts" or os.getenv("VIDEO_VOICE_PROVIDER")

    def test_the_edge_tts_probe_still_answers_the_original_question(self):
        """`tts_available()` kept its name because `_voiceover` and `capabilities()` call it."""
        ok, why = video.edge_tts_available()
        assert isinstance(ok, bool)
        assert isinstance(why, str) and why
        if not ok:
            assert "requirements-worker.txt" in why

    def test_no_provider_is_mandatory_beyond_the_free_one(self):
        """R9.2. Nothing in the module requires a paid provider, and nothing imports one."""
        source = Path(video.__file__).read_text(encoding="utf-8")
        for vendor in ("elevenlabs", "ElevenLabs", "ELEVENLABS"):
            assert f"import {vendor}" not in source
        # The name may appear in prose explaining the seam; an import may not.
        assert "elevenlabs.generate" not in source


class TestSelection:
    def test_the_configured_provider_is_the_one_used(self, registry, monkeypatch, tmp_path):
        provider, calls = fake_provider("paid-voice")
        registry["paid-voice"] = provider
        monkeypatch.setattr(video, "VOICE_PROVIDER", "paid-voice")
        monkeypatch.setattr(video, "TTS_VOICE", "voice-abc")
        monkeypatch.setattr(video, "TTS_RATE", "+3%")

        out = video._synthesise("Narration text.", tmp_path / "n.mp3")
        assert out.is_file()
        assert len(calls) == 1
        assert calls[0]["voice"] == "voice-abc"
        assert calls[0]["rate"] == "+3%"
        assert calls[0]["text"] == "Narration text."

    def test_a_per_call_rate_overrides_the_configured_one(self, registry, monkeypatch, tmp_path):
        """The short cut is voiced slightly faster, which is a per-call decision the stage makes
        and not a deployment setting."""
        provider, calls = fake_provider()
        registry["fake"] = provider
        monkeypatch.setattr(video, "VOICE_PROVIDER", "fake")
        monkeypatch.setattr(video, "TTS_RATE", "+5%")
        video._synthesise("Hook.", tmp_path / "s.mp3", rate="+8%")
        assert calls[0]["rate"] == "+8%"

    def test_an_unknown_provider_blocks_the_stage_and_names_the_variable(
            self, registry, monkeypatch, tmp_path):
        """Refusal, not a silent fallback. A deployment that asked for a paid provider and got
        the free one would ship a campaign in the wrong voice with nothing to explain it."""
        monkeypatch.setattr(video, "VOICE_PROVIDER", "nope")
        with pytest.raises(video.StageBlocked, match="VIDEO_VOICE_PROVIDER"):
            video._synthesise("Narration.", tmp_path / "n.mp3")

    def test_an_unknown_provider_is_reported_by_the_probe_too(self, monkeypatch):
        monkeypatch.setattr(video, "VOICE_PROVIDER", "nope")
        ok, why = video.tts_available()
        assert ok is False
        assert "VIDEO_VOICE_PROVIDER" in why
        assert "edge-tts" in why, "the message should list what is registered"

    def test_an_unavailable_provider_blocks_with_its_own_reason(
            self, registry, monkeypatch, tmp_path):
        provider, _ = fake_provider("paid", ok=False, why="PAID_VOICE_KEY is empty")
        registry["paid"] = provider
        monkeypatch.setattr(video, "VOICE_PROVIDER", "paid")
        with pytest.raises(video.StageBlocked, match="PAID_VOICE_KEY"):
            video._synthesise("Narration.", tmp_path / "n.mp3")

    def test_the_probe_prefixes_the_provider_name_on_failure(self, registry, monkeypatch):
        provider, _ = fake_provider("paid", ok=False, why="key missing")
        registry["paid"] = provider
        monkeypatch.setattr(video, "VOICE_PROVIDER", "paid")
        ok, why = video.tts_available()
        assert ok is False
        assert why.startswith("paid:")


class TestPostConditions:
    """Checked in `_synthesise`, not in each provider, so a new provider cannot forget them."""

    def test_a_provider_that_writes_nothing_is_a_failure(self, registry, monkeypatch, tmp_path):
        """The render stage downstream would otherwise mux silence over a finished visual
        track, which is a broken deliverable that looks like a successful render."""
        provider, _ = fake_provider("silent", writes=b"")
        registry["silent"] = provider
        monkeypatch.setattr(video, "VOICE_PROVIDER", "silent")
        with pytest.raises(RuntimeError, match="produced no audio"):
            video._synthesise("Narration.", tmp_path / "n.mp3")

    def test_a_provider_that_writes_no_file_at_all_is_a_failure(
            self, registry, monkeypatch, tmp_path):
        def synthesise(text, destination, *, voice, rate):
            return Path(destination)      # writes nothing

        registry["absent"] = video.VoiceProvider(
            name="absent", available=lambda: (True, "ok"), synthesise=synthesise)
        monkeypatch.setattr(video, "VOICE_PROVIDER", "absent")
        with pytest.raises(RuntimeError, match="produced no audio"):
            video._synthesise("Narration.", tmp_path / "n.mp3")


class TestPipelineIsUnchangedByTheSeam:
    def test_the_capability_map_reports_voice_by_role_not_by_vendor(self):
        """An operator reading 'voice: unavailable' should not need to know which provider is
        configured to understand what is broken."""
        caps = video.capabilities()
        assert "voice" in caps
        ok, why = caps["voice"]
        assert isinstance(ok, bool)
        assert isinstance(why, str) and why

    def test_the_two_probes_that_are_read_by_key_elsewhere_still_exist(self):
        """`media.py` reads caps['ffmpeg'] and `test_video_pipeline` reads caps['storage'].
        Renaming either would break a page rather than a test."""
        caps = video.capabilities()
        assert "ffmpeg" in caps and "storage" in caps

    def test_the_voiceover_stage_still_takes_its_text_from_the_approved_narration(self):
        """The compliance gate's output is what gets voiced. A seam that let a provider be
        handed the unapproved draft would be a bypass."""
        source = Path(video.__file__).read_text(encoding="utf-8")
        assert 'project.artefacts.get("narration_final")' in source

    def test_registration_is_idempotent_and_keyed_by_name(self, registry):
        before = len(registry)
        provider, _ = fake_provider("edge-tts")
        video.register_voice_provider(provider)
        assert len(registry) == before, "re-registering a name must replace, not append"
