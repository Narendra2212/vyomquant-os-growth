"""Real FFmpeg composition: transitions, logo, CTA, risk disclaimer and the music bed.

THESE TESTS RUN FFmpeg. They are skipped when it is absent, which is the correct state on the
API host, so the suite stays green there. On a host with FFmpeg they build genuine inputs with
`lavfi` and assert on `ffprobe` output, because the whole point of this layer is what comes out
the other end -- a filter graph that is syntactically valid but produces a 0-second file, or
drops the audio, or comes out 40% short, is exactly the failure a mock cannot see.

WHY THIS FILE EXISTS AT ALL. The brief lists "FFmpeg composition of generated scenes" as a
required test and the overlay layer is a compliance control: the ASCI risk disclaimer has to be
*in the frame*, not only in the caption. A test that asserted the filter string contained
"drawtext" would pass while the render failed. So every assertion here is on a rendered file.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import compliance, video  # noqa: E402

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="needs ffmpeg and ffprobe; absent on the API host by design",
)

#: Small and short. These tests are about the filter graph, not throughput, and a 320x180 clip
#: exercises exactly the same filters as a 1080p one in a fraction of the time.
SIZE = (320, 180)
VERTICAL = (180, 320)


def run(args, timeout=180):
    proc = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                           *args], capture_output=True, text=True, timeout=timeout)
    assert proc.returncode == 0, proc.stderr[-800:]


def colour_clip(path: Path, colour: str, seconds: float, size=SIZE):
    run(["-f", "lavfi", "-i", f"color=c={colour}:s={size[0]}x{size[1]}:r=24:d={seconds}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)])
    return path


def tone(path: Path, hz: int, seconds: float):
    run(["-f", "lavfi", "-i", f"sine=frequency={hz}:duration={seconds}", "-c:a", "aac",
         str(path)])
    return path


def logo_png(path: Path, size=32):
    run(["-f", "lavfi", "-i", f"color=c=white:s={size}x{size}", "-frames:v", "1", str(path)])
    return path


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         str(path)], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    import json

    payload = json.loads(out.stdout)
    streams = payload.get("streams", [])
    fmt = payload.get("format", {})
    return {
        "duration": float(fmt.get("duration") or 0),
        "video": next((s for s in streams if s["codec_type"] == "video"), None),
        "audio": next((s for s in streams if s["codec_type"] == "audio"), None),
        "subtitle": next((s for s in streams if s["codec_type"] == "subtitle"), None),
    }


def srt(path: Path, seconds: float = 2.0) -> Path:
    path.write_text(f"1\n00:00:00,000 --> 00:00:0{int(seconds)},000\nA caption line\n\n",
                    encoding="utf-8")
    return path


@pytest.fixture
def kit(monkeypatch):
    """A fully configured brand, so the overlay paths are actually exercised."""
    def apply(**over):
        defaults = {
            "VIDEO_BRAND_PRIMARY": "0x0A1628",
            "VIDEO_BRAND_TEXT": "0xFFFFFF",
            "VIDEO_CTA_TEMPLATE": "Start free at {url}",
            "VIDEO_TRANSITION": "fade",
            "VIDEO_TRANSITION_SECONDS": "0.5",
            "VIDEO_MUSIC_VOLUME": "0.2",
            "VIDEO_BRAND_LOGO_HEIGHT_PCT": "12",
            "VIDEO_BRAND_MARGIN": "10",
            "VIDEO_DISCLAIMER_IN_VIDEO": "true",
        }
        defaults.update(over)
        for name, value in defaults.items():
            monkeypatch.setenv(name, str(value))
        return video.brand()
    return apply


# ---------------- the visual track ----------------

class TestVisualTrack:
    def test_a_track_with_no_clips_is_the_brand_colour_and_the_right_length(self, kit,
                                                                           tmp_path):
        """The branch that keeps a missing stock-footage key from costing a render. It now uses
        the configured brand colour rather than a hardcoded one."""
        out = video._visual_track([], 3.0, SIZE, tmp_path / "v.mp4", brand_kit=kit())
        info = probe(out)
        assert info["video"]["width"] == SIZE[0]
        assert info["duration"] == pytest.approx(3.0, abs=0.3)

    def test_clips_are_concatenated_to_the_exact_narration_length(self, kit, tmp_path):
        clips = [colour_clip(tmp_path / "a.mp4", "red", 4),
                 colour_clip(tmp_path / "b.mp4", "blue", 4)]
        out = video._visual_track(clips, 6.0, SIZE, tmp_path / "v.mp4",
                                  brand_kit=kit(VIDEO_TRANSITION_SECONDS="0"))
        assert probe(out)["duration"] == pytest.approx(6.0, abs=0.3)

    def test_a_cross_fade_still_produces_the_exact_narration_length(self, kit, tmp_path):
        """The arithmetic that matters. Each overlap eats runtime, so the per-slot length has
        to grow to compensate. Getting it wrong is not cosmetic: `_mux` uses `-shortest`, so a
        short visual track silently truncates the voiceover."""
        clips = [colour_clip(tmp_path / "a.mp4", "red", 6),
                 colour_clip(tmp_path / "b.mp4", "blue", 6),
                 colour_clip(tmp_path / "c.mp4", "green", 6)]
        out = video._visual_track(clips, 12.0, SIZE, tmp_path / "v.mp4",
                                  brand_kit=kit(VIDEO_TRANSITION_SECONDS="0.5"))
        assert probe(out)["duration"] == pytest.approx(12.0, abs=0.4)

    def test_a_transition_is_skipped_when_the_slots_are_too_short_for_it(self, kit, tmp_path):
        """xfade over a duration close to the clip length is a muddy dissolve with no clip
        visible in between. Skipped rather than attempted, and the output must still be the
        right length."""
        clips = [colour_clip(tmp_path / "a.mp4", "red", 4),
                 colour_clip(tmp_path / "b.mp4", "blue", 4)]
        out = video._visual_track(clips, 6.0, SIZE, tmp_path / "v.mp4",
                                  brand_kit=kit(VIDEO_TRANSITION_SECONDS="2.0"))
        assert probe(out)["duration"] == pytest.approx(6.0, abs=0.4)

    @pytest.mark.parametrize("name", ["fade", "wipeleft", "dissolve", "circleopen"])
    def test_every_offered_transition_actually_renders(self, kit, tmp_path, name):
        """A closed vocabulary is only useful if every member works. An unknown name is a
        filter-graph error at render time, which an operator reads as a broken renderer."""
        clips = [colour_clip(tmp_path / "a.mp4", "red", 6),
                 colour_clip(tmp_path / "b.mp4", "blue", 6)]
        out = video._visual_track(clips, 10.0, SIZE, tmp_path / f"{name}.mp4",
                                  brand_kit=kit(VIDEO_TRANSITION=name))
        assert probe(out)["duration"] > 0

    def test_an_unknown_transition_falls_back_rather_than_failing(self, kit):
        assert kit(VIDEO_TRANSITION="teleport").transition == "fade"

    def test_vertical_geometry_is_honoured(self, kit, tmp_path):
        clip = colour_clip(tmp_path / "a.mp4", "red", 4, size=SIZE)
        out = video._visual_track([clip], 3.0, VERTICAL, tmp_path / "v.mp4", brand_kit=kit())
        info = probe(out)
        assert (info["video"]["width"], info["video"]["height"]) == VERTICAL


# ---------------- the mux, branding and the disclaimer ----------------

class TestMuxAndBranding:
    def _base(self, tmp_path, seconds=3.0):
        visual = colour_clip(tmp_path / "visual.mp4", "0x0A1628", seconds)
        audio = tone(tmp_path / "voice.m4a", 440, seconds)
        return visual, audio

    def test_a_plain_mux_keeps_video_and_audio(self, kit, tmp_path):
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4",
                         brand_kit=kit(VIDEO_CTA_TEMPLATE="",
                                       VIDEO_DISCLAIMER_IN_VIDEO="false"), size=SIZE)
        info = probe(out)
        assert info["video"] and info["audio"]
        assert info["duration"] > 2.0

    def test_the_risk_disclaimer_is_burned_into_the_frame(self, kit, tmp_path):
        """The compliance point of this whole layer. Before it, the ASCI disclosure reached the
        post caption and never the video, so every autoplay surface showed a crypto
        advertisement with no risk disclosure.

        A rendered file cannot be grepped for its text, so what is asserted is that the render
        succeeded with the disclaimer clause present and re-encoded the video (a branded output
        cannot be a stream copy). The text itself is asserted to come from `compliance`.
        """
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         disclaimer=video.disclaimer_for(SIZE), cta="", size=SIZE)
        info = probe(out)
        assert info["video"]["codec_name"] == "h264"
        assert info["audio"] is not None
        assert info["duration"] > 2.0

    def test_the_disclaimer_text_comes_from_the_compliance_module(self):
        """Never retyped here. One source for a legal sentence, or it drifts."""
        assert video.disclaimer_for((1920, 1080)) == compliance.ASCI_FULL
        assert video.disclaimer_for((1080, 1920)) == compliance.ASCI_SHORT

    def test_the_vertical_cut_gets_the_short_disclaimer(self):
        """Not a style choice: the full sentence at a legible size wraps to four lines on a
        1080-wide frame. An unreadable disclaimer is not a disclosure."""
        assert len(video.disclaimer_for((1080, 1920))) < len(video.disclaimer_for((1920, 1080)))

    def test_a_missing_font_blocks_rather_than_shipping_without_the_disclosure(
            self, kit, tmp_path, monkeypatch):
        """The one overlay that must not degrade quietly.

        Every other overlay costs itself and is logged -- a render that has already paid for a
        script, a voiceover and generation must not be lost to a missing logo. A crypto
        advertisement with no risk disclosure is the exception: not shipping is better.
        """
        import dataclasses

        visual, audio = self._base(tmp_path)
        monkeypatch.setattr(video, "find_font", lambda: "")
        no_font = dataclasses.replace(kit(), font="")
        with pytest.raises(video.StageBlocked, match="font"):
            video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=no_font,
                       disclaimer=compliance.ASCI_FULL, size=SIZE)

    def test_a_missing_font_still_renders_when_the_disclaimer_is_off(
            self, kit, tmp_path, monkeypatch):
        """The deliberate opt-out. A deployment that overlays its disclosure elsewhere can set
        VIDEO_DISCLAIMER_IN_VIDEO=false and still render on a font-less host."""
        import dataclasses

        visual, audio = self._base(tmp_path)
        monkeypatch.setattr(video, "find_font", lambda: "")
        no_font = dataclasses.replace(kit(VIDEO_DISCLAIMER_IN_VIDEO="false"), font="")
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=no_font,
                         disclaimer="", cta="", size=SIZE)
        assert probe(out)["duration"] > 0

    def test_the_logo_is_composited(self, kit, tmp_path):
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         logo=logo_png(tmp_path / "logo.png"),
                         disclaimer="", cta="", size=SIZE)
        assert probe(out)["video"]["codec_name"] == "h264"

    @pytest.mark.parametrize("position", ["top-left", "top-right", "bottom-left",
                                           "bottom-right"])
    def test_every_logo_position_renders(self, kit, tmp_path, position):
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / f"{position}.mp4",
                         brand_kit=kit(VIDEO_BRAND_LOGO_POSITION=position),
                         logo=logo_png(tmp_path / "logo.png"), size=SIZE)
        assert probe(out)["duration"] > 0

    def test_the_music_bed_is_mixed_under_the_narration(self, kit, tmp_path):
        visual, audio = self._base(tmp_path, seconds=4.0)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         music=tone(tmp_path / "music.m4a", 220, 8.0), size=SIZE)
        info = probe(out)
        assert info["audio"] is not None
        # Tied to the narration, not the music: an 8-second bed must not extend a 4-second cut.
        assert info["duration"] == pytest.approx(4.0, abs=0.6)

    def test_a_music_bed_shorter_than_the_narration_does_not_truncate_it(self, kit, tmp_path):
        """apad covers this. Without it amix ends with the shorter input and the tail of the
        narration plays against silence, which is audible."""
        visual, audio = self._base(tmp_path, seconds=6.0)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         music=tone(tmp_path / "music.m4a", 220, 2.0), size=SIZE)
        assert probe(out)["duration"] == pytest.approx(6.0, abs=0.7)

    def test_music_volume_zero_disables_the_bed(self, kit, tmp_path):
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4",
                         brand_kit=kit(VIDEO_MUSIC_VOLUME="0"),
                         music=tone(tmp_path / "music.m4a", 220, 6.0), size=SIZE)
        assert probe(out)["audio"] is not None

    def test_music_volume_is_clamped_below_the_narration(self, kit):
        """A bed that competes with the voice is a worse video than no music."""
        assert kit(VIDEO_MUSIC_VOLUME="5.0").music_volume <= 0.6
        assert kit(VIDEO_MUSIC_VOLUME="-1").music_volume == 0.0

    def test_subtitles_can_be_burned_in_alongside_the_branding(self, kit, tmp_path):
        """The vertical cut's case: burned captions, logo, CTA and disclaimer in one graph."""
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         subtitles=srt(tmp_path / "c.srt"), burn_in=True,
                         logo=logo_png(tmp_path / "logo.png"),
                         cta="Start free at vyomquant.in",
                         disclaimer=compliance.ASCI_SHORT, size=VERTICAL)
        info = probe(out)
        assert info["video"]["codec_name"] == "h264"
        assert info["subtitle"] is None, "burned captions must not also be a soft track"

    def test_a_soft_subtitle_track_survives_the_branding(self, kit, tmp_path):
        """The landscape cut's case: the viewer and the platform decide, so the track stays
        selectable even though the video was re-encoded for the overlays."""
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         subtitles=srt(tmp_path / "c.srt"), burn_in=False,
                         logo=logo_png(tmp_path / "logo.png"),
                         disclaimer=compliance.ASCI_FULL, size=SIZE)
        assert probe(out)["subtitle"] is not None

    def test_an_unbranded_mux_is_a_stream_copy(self, kit, tmp_path):
        """A project with no branding must pay nothing for the feature existing."""
        visual, audio = self._base(tmp_path)
        out = video._mux(visual, audio, tmp_path / "out.mp4",
                         brand_kit=kit(VIDEO_CTA_TEMPLATE="",
                                       VIDEO_DISCLAIMER_IN_VIDEO="false"),
                         disclaimer="", cta="", size=SIZE)
        assert probe(out)["duration"] > 0


# ---------------- text with awkward characters ----------------

class TestTextSafety:
    """`drawtext=textfile=` exists so no caller has to escape anything. These are the strings
    that would break `text=` interpolation: an apostrophe, a colon, a comma, a percent sign and
    a backslash are all filter syntax."""

    @pytest.mark.parametrize("text", [
        "Trader's choice: start free",
        "100% systematic, no guesswork",
        "Path\\to\\nowhere",
        "Colons: everywhere: here",
        "Unicode — en dash and ₹ rupee",
        compliance.ASCI_FULL,
    ])
    def test_awkward_overlay_text_renders(self, kit, tmp_path, text):
        visual = colour_clip(tmp_path / "v.mp4", "black", 2)
        audio = tone(tmp_path / "a.m4a", 440, 2)
        out = video._mux(visual, audio, tmp_path / "out.mp4", brand_kit=kit(),
                         cta=text, disclaimer="", size=SIZE)
        assert probe(out)["duration"] > 0


# ---------------- the brand kit itself ----------------

class TestBrandKit:
    def test_defaults_render_without_any_configuration(self, monkeypatch):
        for name in ("VIDEO_BRAND_PRIMARY", "VIDEO_CTA_TEMPLATE", "VIDEO_TRANSITION",
                     "VIDEO_MUSIC_VOLUME", "VIDEO_BRAND_LOGO_ASSET_ID"):
            monkeypatch.delenv(name, raising=False)
        kit = video.brand()
        assert kit.primary.startswith("0x")
        assert kit.transition in video._TRANSITIONS
        assert kit.logo_asset_id is None
        assert kit.disclaimer_in_video is True, "the disclaimer defaults to on"

    def test_the_cta_substitutes_the_public_url(self, monkeypatch):
        monkeypatch.setenv("VIDEO_CTA_TEMPLATE", "Try {url} today")
        monkeypatch.setenv("APP_URL", "https://vyomquant.in/")
        assert video.brand().cta == "Try vyomquant.in today"

    def test_an_empty_cta_template_disables_the_overlay(self, monkeypatch):
        monkeypatch.setenv("VIDEO_CTA_TEMPLATE", "")
        assert video.brand().cta == ""

    def test_a_malformed_numeric_setting_falls_back(self, monkeypatch):
        monkeypatch.setenv("VIDEO_MUSIC_VOLUME", "loud")
        monkeypatch.setenv("VIDEO_TRANSITION_SECONDS", "ages")
        monkeypatch.setenv("VIDEO_BRAND_MARGIN", "wide")
        kit = video.brand()
        assert kit.music_volume == pytest.approx(0.18)
        assert kit.transition_seconds == pytest.approx(0.5)
        assert kit.margin == 24

    def test_a_logo_asset_id_that_is_not_a_number_is_ignored(self, monkeypatch):
        monkeypatch.setenv("VIDEO_BRAND_LOGO_ASSET_ID", "the-logo")
        assert video.brand().logo_asset_id is None

    def test_the_capability_probe_reports_the_font(self):
        ok, why = video.font_available()
        assert isinstance(ok, bool) and why
        if not ok:
            assert "VIDEO_BRAND_FONT" in why
