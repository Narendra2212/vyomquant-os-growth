"""Phase A: the storyboard engine, its editor, VoxCPM2 voice, captions, QC, caching, wake-ups."""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

# The test settings are set by these imports; the app must come after.
from tests.test_all_formats import SAFE, client_for, fakes, owner  # noqa: F401,I001
from tests.test_social_meta import clean, migrated, user  # noqa: F401

from growth_api.app import (gpumedia, hyperframes, jobs, llm, storage,  # noqa: E402
                            storyboard, storyboardui, video, voxcpm)
from growth_api.app.db import one, q  # noqa: E402
from tests._routes import flat_routes  # noqa: E402

FFMPEG = shutil.which("ffmpeg") is not None

NARRATION = (
    "Most traders lose money because they trade on feelings. A rule you can test beats a hunch "
    "you cannot. VyomQuant lets you build a strategy visually on a node canvas. You set an entry "
    "rule, an exit rule and a stop. Then you backtest it on historical data before risking "
    "anything. Fees matter too, so the backtest includes them. When the rules hold up, you can "
    "paper trade first. Start free at vyomquant dot in.")


@pytest.fixture
def files(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
    q("DELETE FROM media_cache")
    return tmp_path


@pytest.fixture
def voice_calls(monkeypatch):
    """A local stand-in voice: a tone as long as the words would take to say."""
    calls: list[str] = []

    def synth(text, dest, *, voice, rate):
        calls.append(text)
        seconds = max(1.0, len(text.split()) / 2.4)
        if FFMPEG:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            f"sine=f=220:d={seconds:.2f}", str(dest)], check=True)
        else:
            Path(dest).write_bytes(b"ID3" + b"0" * 4000)
        return dest

    video.register_voice_provider(video.VoiceProvider(
        name="test-voice", available=lambda: (True, "ok"), synthesise=synth))
    monkeypatch.setattr(video, "VOICE_PROVIDER", "test-voice")
    monkeypatch.delenv("VIDEO_VOICE_PROVIDER", raising=False)
    monkeypatch.setenv("VIDEO_CAPTION_TIMING", "proportional")
    monkeypatch.setattr(video, "_probe_duration",
                        lambda p: max(1.0, len(calls[-1].split()) / 2.4) if calls else 1.0)
    return calls


def _project(owner, *, status="queued", stage="storyboard", art=None):
    artefacts = {"engine": "storyboard", "narration_final": NARRATION,
                 "length": {"kind": "short", "seconds": 45}, **(art or {})}
    return one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage, status,
                                              artefacts)
                  VALUES (1,'Rules beat hunches','feature',%s,%s,%s,%s::jsonb) RETURNING *""",
               (owner["id"], stage, status, json.dumps(artefacts)))


def _run(stage, pid):
    fn = {"storyboard": video._storyboard, "voiceover": video._voiceover,
          "broll": video._broll, "render": video._render}[stage]
    return video._run_stage(stage, {"payload": {"project_id": pid}}, fn)


def _plan(monkeypatch, scenes):
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: {"scenes": scenes})


# ------------------------------------------------------------------ splitting & planning

def test_split_keeps_every_word_in_order_at_sentence_boundaries():
    parts = storyboard.split_narration(NARRATION, words_per_minute=145, scene_seconds=9)
    assert " ".join(parts).split() == NARRATION.split()
    assert len(parts) >= 3
    assert all(p.rstrip().endswith((".", "!", "?")) for p in parts)


def test_storyboard_stage_designs_scenes_with_one_model_call(owner, monkeypatch):
    calls = []

    def fake(prompt, **kw):
        calls.append(prompt)
        n = len(storyboard.split_narration(NARRATION))
        out = [{"i": 0, "template": "title", "props": {"headline": "Rules beat hunches",
                                                        "subhead": "x" * 500}},
               {"i": 1, "template": "nonsense", "props": {}},
               {"i": 2, "template": "screen", "props": {"path": "https://evil.example/x",
                                                         "caption": "The canvas"}},
               {"i": 3, "template": "stat", "props": {"value": "300%",
                                                      "label": "guaranteed returns"}}]
        out += [{"i": i, "template": "bullets", "props": {"heading": "h", "items": ["a", "b"]}}
                for i in range(4, n)]
        return {"scenes": out}

    monkeypatch.setattr(llm, "complete_json", fake)
    p = _project(owner)
    _run("storyboard", p["id"])
    assert len(calls) == 1
    rows = storyboard.scenes_of(p["id"])
    assert " ".join(r["narration"] for r in rows).split() == NARRATION.split()
    assert rows[0]["template"] == "title" and len(rows[0]["props"]["subhead"]) <= 110
    assert rows[1]["template"] == "title"                     # unknown template -> fallback
    assert rows[2]["template"] == "screen" and rows[2]["props"]["path"] == "/"  # off-site
    assert rows[3]["template"] == "title"                     # a return claim never reaches
    assert "guaranteed" not in json.dumps(rows[3]["props"]).lower()   # the screen


def test_storyboard_without_the_model_still_makes_scenes(owner, monkeypatch):
    def boom(prompt, **kw):
        raise RuntimeError("no key")

    monkeypatch.setattr(llm, "complete_json", boom)
    p = _project(owner)
    _run("storyboard", p["id"])
    rows = storyboard.scenes_of(p["id"])
    assert rows and rows[-1]["template"] == "cta"
    art = one("SELECT artefacts FROM video_projects WHERE id = %s", (p["id"],))["artefacts"]
    assert art["storyboard"]["planned_by"].startswith("fallback")


def test_storyboard_waits_for_approval_then_make_queues_voiceover(owner, monkeypatch):
    _plan(monkeypatch, [])
    p = _project(owner, art={"approve_script": True})
    _run("storyboard", p["id"])
    row = one("SELECT status, stage FROM video_projects WHERE id = %s", (p["id"],))
    assert (row["status"], row["stage"]) == ("awaiting_script", "voiceover")
    assert not q("SELECT 1 FROM jobs WHERE idempotency_key = %s", (f"video:{p['id']}:voiceover",))
    c = client_for(owner)
    page = c.get(f"/admin/video/{p['id']}")
    assert page.status_code == 200 and "Make the video" in page.text and "Storyboard" in page.text
    r = c.post(f"/admin/video/{p['id']}/make", follow_redirects=False)
    assert r.status_code == 303
    assert q("SELECT 1 FROM jobs WHERE idempotency_key = %s AND status = 'queued'",
             (f"video:{p['id']}:voiceover",))


# ------------------------------------------------------------------ editing

def test_scene_edit_is_versioned_compliance_checked_and_resyncs_narration(owner, monkeypatch):
    _plan(monkeypatch, [])
    p = _project(owner)
    _run("storyboard", p["id"])
    first = storyboard.scenes_of(p["id"])[0]
    with pytest.raises(ValueError):
        storyboard.update_scene(first["id"], narration="Guaranteed returns every month.",
                                template="title", props={"headline": "x"})
    storyboard.update_scene(first["id"], narration="Feelings make bad trading rules.",
                            template="bullets", props={"heading": "Why", "items": "a\nb\n\nc"})
    row = one("SELECT * FROM video_scenes WHERE id = %s", (first["id"],))
    assert row["version"] == 2 and row["props"]["items"] == ["a", "b", "c"]
    assert storyboard.versions_of(first["id"])[0]["narration"] == first["narration"]
    art = one("SELECT artefacts FROM video_projects WHERE id = %s", (p["id"],))["artefacts"]
    assert art["narration_final"].startswith("Feelings make bad trading rules.")
    storyboard.restore_version(first["id"], 1)
    assert one("SELECT narration FROM video_scenes WHERE id = %s",
               (first["id"],))["narration"] == first["narration"]


def test_scene_routes_reorder_add_delete_and_refuse_other_orgs(owner, monkeypatch):
    _plan(monkeypatch, [])
    p = _project(owner)
    _run("storyboard", p["id"])
    rows = storyboard.scenes_of(p["id"])
    c = client_for(owner)
    assert c.post(f"/admin/video/scene/{rows[0]['id']}/move", data={"by": "1"},
                  follow_redirects=False).status_code == 303
    assert storyboard.scenes_of(p["id"])[1]["id"] == rows[0]["id"]
    c.post(f"/admin/video/{p['id']}/scene/add",
           data={"after": "0", "narration": "A new scene about stops."})
    assert len(storyboard.scenes_of(p["id"])) == len(rows) + 1
    c.post(f"/admin/video/scene/{rows[0]['id']}/delete")
    assert len(storyboard.scenes_of(p["id"])) == len(rows)
    r = c.post(f"/admin/video/scene/{rows[1]['id']}/save",
               data={"narration": "Stops cap a loss.", "template": "stat",
                     "stat__value": "1", "stat__label": "rule", "stat__note": ""},
               follow_redirects=False)
    assert r.status_code == 303
    assert one("SELECT template FROM video_scenes WHERE id = %s", (rows[1]["id"],))[
        "template"] == "stat"
    q("UPDATE video_scenes SET org_id = 999 WHERE id = %s", (rows[2]["id"],))
    assert c.get(f"/admin/video/scene/{rows[2]['id']}/clip").status_code == 404


# ------------------------------------------------------------------ captions

def test_word_times_cover_the_audio_and_follow_whisper_where_it_heard(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDEO_CAPTION_TIMING", "proportional")
    words = storyboard.word_times(tmp_path / "x.mp3", "one two three four", 4.0)
    assert [w["w"] for w in words] == ["one", "two", "three", "four"]
    assert words[0]["s"] == 0 and abs(words[-1]["e"] - 4.0) < 0.01
    assert all(a["e"] <= b["s"] + 1e-6 for a, b in zip(words, words[1:]))

    class W:
        def __init__(self, word, s, e):
            self.word, self.start, self.end = word, s, e

    class Seg:
        words = [W(" one", 0.5, 0.9), W(" three", 2.0, 2.4)]

    class Model:
        def transcribe(self, *a, **k):
            return [Seg()], None

    monkeypatch.setenv("VIDEO_CAPTION_TIMING", "whisper")
    monkeypatch.setattr(storyboard, "_whisper", lambda: Model())
    words = storyboard.word_times(tmp_path / "x.mp3", "One, two three four.", 4.0)
    assert words[0]["s"] == 0.5 and words[2]["s"] == 2.0
    assert words[0]["e"] <= words[1]["s"] <= words[2]["s"]


def test_ass_highlights_the_spoken_word():
    words = [{"w": "Rules", "s": 0.0, "e": 0.4}, {"w": "beat", "s": 0.4, "e": 0.7},
             {"w": "hunches.", "s": 0.7, "e": 1.2}]
    ass = storyboard.build_ass(words, (1080, 1920), highlight="0x1E6FD9")
    dialogue = [line for line in ass.splitlines() if line.startswith("Dialogue")]
    assert len(dialogue) == 3
    assert "{\\c&H00D96F1E&}beat" in dialogue[1]


# ------------------------------------------------------------------ voice cache & fallback

def test_voices_are_cached_per_scene_text(owner, monkeypatch, files, voice_calls):
    _plan(monkeypatch, [])
    p = _project(owner)
    _run("storyboard", p["id"])
    n = len(storyboard.scenes_of(p["id"]))
    _run("voiceover", p["id"])
    assert len(voice_calls) == n
    first = storyboard.scenes_of(p["id"])[0]
    assert first["audio"]["words"] and first["audio"]["provider"] == "test-voice"
    storyboard.update_scene(first["id"], narration="A different first line.", template="title",
                            props={"headline": "New"})
    _run("voiceover", p["id"])
    assert len(voice_calls) == n + 1                     # only the edited scene was voiced


def test_failed_voice_falls_back_to_edge_tts_and_says_so(monkeypatch, tmp_path):
    def broken(text, dest, *, voice, rate):
        raise RuntimeError("gpu down")

    def backup(text, dest, *, voice, rate):
        Path(dest).write_bytes(b"x" * 100)
        return dest

    video.register_voice_provider(video.VoiceProvider("broken", lambda: (True, ""), broken))
    monkeypatch.setitem(video.VOICE_PROVIDERS, "edge-tts",
                        video.VoiceProvider("edge-tts", lambda: (True, ""), backup))
    monkeypatch.setattr(video, "VOICE_PROVIDER", "broken")
    monkeypatch.delenv("VIDEO_VOICE_PROVIDER", raising=False)
    used = storyboard.synthesise_with_fallback("hello", tmp_path / "a.mp3")
    assert used == "edge-tts (fallback)" and (tmp_path / "a.mp3").stat().st_size == 100


# ------------------------------------------------------------------ render, QC, cache

def _fake_hyperframes(monkeypatch):
    """A quick stand-in for the HyperFrames render: a clip of the composition's length."""
    import re as _re

    def render(markup, destination, *, assets=None):
        seconds = float(_re.search(r'data-duration="([\d.]+)"', markup).group(1))
        w = _re.search(r'data-width="(\d+)"', markup).group(1)
        h = _re.search(r'data-height="(\d+)"', markup).group(1)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c=navy:s={w}x{h}:r=30:d={seconds}", "-pix_fmt", "yuv420p",
                        str(destination)], check=True)
        return destination

    monkeypatch.setattr(hyperframes, "available", lambda: (True, "fake"))
    monkeypatch.setattr(hyperframes, "render", render)


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_render_assembles_checks_quality_and_reuses_unchanged_scenes(owner, monkeypatch, files,
                                                                    voice_calls):
    _fake_hyperframes(monkeypatch)
    _plan(monkeypatch, [])
    p = _project(owner)
    _run("storyboard", p["id"])
    _run("voiceover", p["id"])
    _run("broll", p["id"])
    _run("render", p["id"])
    art = one("SELECT artefacts, main_asset_id, short_asset_ids FROM video_projects WHERE id = %s",
              (p["id"],))
    render = art["artefacts"]["render"]
    assert render["qc"]["passed"], render["qc"]
    assert render["main"]["size"] == [1080, 1920] and art["main_asset_id"]
    assert art["main_asset_id"] in art["short_asset_ids"]      # a short IS the short cut
    assert render["captions"]["word_level"] and render["scenes"]["reused"] == 0
    scenes = storyboard.scenes_of(p["id"])
    storyboard.update_scene(scenes[1]["id"], narration=scenes[1]["narration"], template="quote",
                            props={"text": "Test it first."})
    _run("voiceover", p["id"])
    _run("render", p["id"])
    again = one("SELECT artefacts FROM video_projects WHERE id = %s", (p["id"],))["artefacts"]
    assert again["render"]["scenes"]["rendered"] == 1
    assert again["render"]["scenes"]["reused"] == len(scenes) - 1
    cost = storyboard.cost_summary(p["id"])
    assert cost["worker_minutes"] > 0 and cost["reused_render"] == len(scenes) - 1


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_quality_check_fails_a_file_with_no_audio(tmp_path):
    silent = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=blue:s=320x240:d=2", str(silent)], check=True)
    report = storyboard.quality_check(silent, expected_seconds=2.0, size=(320, 240))
    assert not report["passed"]
    assert any(c["name"] == "audio stream" and not c["ok"] for c in report["checks"])


# ------------------------------------------------------------------ templates

def test_templates_escape_text_and_register_a_paused_timeline():
    html = hyperframes.compose("bullets", {"heading": "<script>x</script>",
                                           "items": ["a & b", "c"]}, 5, (1920, 1080))
    assert "<script>x</script>" not in html and "&lt;script&gt;" in html
    assert 'data-composition-id="main"' in html and 'data-duration="5.0"' in html
    assert "window.__timelines.main = tl" in html and "paused:true" in html
    assert 'src="gsap.min.js"' in html                         # no CDN at render time
    for name in hyperframes.TEMPLATES:
        assert "data-width" in hyperframes.compose(name, {}, 3, (1080, 1920))


# ------------------------------------------------------------------ pipeline plumbing

def test_retry_frees_every_later_stage_so_a_new_version_runs_to_the_end(owner):
    p = _project(owner, stage="review", status="awaiting_review")
    for stage in ("voiceover", "broll", "render", "seo"):
        jobs.enqueue(f"video_{stage}", {"project_id": p["id"]},
                     idempotency_key=f"video:{p['id']}:{stage}")
        q("UPDATE jobs SET status = 'done' WHERE idempotency_key = %s",
          (f"video:{p['id']}:{stage}",))
    video.retry_stage(p["id"], "broll")
    assert not q("SELECT 1 FROM jobs WHERE idempotency_key = %s AND status = 'done'",
                 (f"video:{p['id']}:render",))
    assert q("SELECT 1 FROM jobs WHERE idempotency_key = %s AND status = 'done'",
             (f"video:{p['id']}:voiceover",))          # earlier stages are left alone


def test_review_changes_reopens_the_storyboard_instead_of_rerendering(owner, monkeypatch):
    _plan(monkeypatch, [])
    p = _project(owner)
    _run("storyboard", p["id"])
    q("UPDATE video_projects SET stage = 'review', status = 'awaiting_review' WHERE id = %s",
      (p["id"],))
    c = client_for(owner)
    r = c.post(f"/admin/video/{p['id']}/changes", data={"kind": "rerender", "note": "x"},
               follow_redirects=False)
    assert r.status_code == 303 and "storyboard" in r.headers["location"]
    row = one("SELECT status, stage FROM video_projects WHERE id = %s", (p["id"],))
    assert (row["status"], row["stage"]) == ("awaiting_script", "voiceover")


def test_new_projects_use_the_storyboard_engine_and_classic_stays_available(owner):
    a = video.create_project(org_id=1, topic="Fees", pillar="educational",
                             created_by=owner["id"], approve_script=True)
    b = video.create_project(org_id=1, topic="Fees", pillar="educational",
                             created_by=owner["id"], engine="classic")
    assert a["artefacts"]["engine"] == "storyboard" and a["artefacts"]["approve_script"]
    assert b["artefacts"]["engine"] == "classic"


def test_classic_projects_pass_through_the_storyboard_stage(owner):
    p = _project(owner, art={"engine": "classic"})
    _run("storyboard", p["id"])
    assert not storyboard.scenes_of(p["id"])
    assert one("SELECT stage FROM video_projects WHERE id = %s", (p["id"],))["stage"] == \
        "voiceover"


def test_model_spend_is_recorded_on_the_stage_event(owner, monkeypatch):
    def fake(prompt, **kw):
        llm._METER.totals.update({k: llm._METER.totals[k] + v for k, v in {
            "input_tokens": 1000, "output_tokens": 200, "calls": 1, "cost_usd": 0.0018}.items()})
        return {"scenes": []}

    monkeypatch.setattr(llm, "complete_json", fake)
    p = _project(owner)
    _run("storyboard", p["id"])
    ev = one("""SELECT input_tokens, output_tokens, cost_usd FROM video_project_events
                 WHERE project_id = %s AND stage = 'storyboard' AND outcome = 'ok'""", (p["id"],))
    assert (ev["input_tokens"], ev["output_tokens"]) == (1000, 200)
    assert float(ev["cost_usd"]) == pytest.approx(0.0018)
    assert storyboard.cost_summary(p["id"])["model_usd"] == pytest.approx(0.0018)


def test_a_queued_job_wakes_a_listening_worker_at_once(migrated):  # noqa: F811
    listener = jobs.Listener()
    q("DELETE FROM jobs WHERE kind = 'zz_wake_test'")
    threading.Timer(0.5, lambda: jobs.enqueue("zz_wake_test", {})).start()
    started = time.monotonic()
    try:
        assert listener.wait(15, ("zz_wake_test",)) is True
        assert time.monotonic() - started < 5
    finally:
        listener.close()
        q("DELETE FROM jobs WHERE kind = 'zz_wake_test'")


# ------------------------------------------------------------------ VoxCPM2

def test_voxcpm_is_unavailable_until_configured_and_never_stops_without_an_instance(monkeypatch):
    for name in ("VOXCPM_URL", "VOXCPM_INSTANCE_ID", "GPU_MEDIA_URL", "GPU_MEDIA_INSTANCE_ID"):
        monkeypatch.delenv(name, raising=False)
    assert voxcpm.available()[0] is False
    voxcpm.sweep_idle()                                         # a no-op, no AWS call
    monkeypatch.setenv("VOXCPM_URL", "http://10.0.0.5:8808")
    assert voxcpm.available()[0] is True
    assert "voxcpm" in video.VOICE_PROVIDERS


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_voxcpm_speaks_through_the_openai_style_endpoint(monkeypatch, tmp_path, migrated):  # noqa: F811
    import http.server

    wav = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", str(wav)],
                   check=True)
    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def do_POST(self):
            seen["auth"] = self.headers.get("Authorization")
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = wav.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("GPU_MEDIA_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("GPU_MEDIA_API_KEY", "t0k")
        monkeypatch.setenv("VOXCPM_VOICE_PROMPT", "calm narrator")
        out = voxcpm.synthesise("Hello there.", tmp_path / "o.mp3", voice="v", rate="+0%")
        assert out.stat().st_size > 1000
        assert seen["auth"] == "Bearer t0k"
        assert seen["body"]["input"] == "(calm narrator)Hello there."
        assert one("SELECT meta FROM service_state WHERE name = 'gpu_media'")["meta"]["last_used"]
    finally:
        server.shutdown()


def test_storyboard_ui_module_is_routed_before_project_pages():
    from growth_api.app import main

    paths = [getattr(r, "path", "") for r in flat_routes(main.app)]
    assert paths.index("/admin/video/scene/{scene_id}/{what}") < paths.index(
        "/admin/video/{project_id}")
    assert storyboardui.router


# ------------------------------------------------------------------ AI footage (replaces Veo)

def _gpu_stub(monkeypatch, tmp_path):
    """A fake GPU server answering /health and /v1/video/generations with a real clip."""
    import http.server

    clip = tmp_path / "wan.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=s=1280x704:d=2:r=24", "-pix_fmt", "yuv420p", str(clip)], check=True)
    still = tmp_path / "still.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=704x1280",
                    "-frames:v", "1", str(still)], check=True)
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            data = (still if "images" in self.path else clip).read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("GPU_MEDIA_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GPU_MEDIA_API_KEY", "t")
    return server, seen


def test_ai_footage_is_offered_only_with_a_gpu_server_and_capped(owner, monkeypatch):
    for name in ("GPU_MEDIA_URL", "VOXCPM_URL"):
        monkeypatch.delenv(name, raising=False)
    prompts = []

    def fake(prompt, **kw):
        prompts.append(prompt)
        n = len(storyboard.split_narration(NARRATION))
        return {"scenes": [{"i": i, "template": "ai_video",
                            "props": {"prompt": "slow dolly over a glowing trading desk",
                                      "caption": f"c{i}"}} for i in range(n)]}

    monkeypatch.setattr(llm, "complete_json", fake)
    p = _project(owner)
    _run("storyboard", p["id"])
    assert "ai_video" not in prompts[-1]
    assert not [r for r in storyboard.scenes_of(p["id"]) if r["template"] == "ai_video"]

    monkeypatch.setenv("GPU_MEDIA_URL", "http://10.0.0.9:8808")
    monkeypatch.setattr(storyboard, "MAX_AI_SCENES", 2)
    p2 = _project(owner)
    _run("storyboard", p2["id"])
    assert "ai_video" in prompts[-1]
    rows = storyboard.scenes_of(p2["id"])
    assert sum(r["template"] == "ai_video" for r in rows) == 2
    assert all(r["visual"] == "generated" for r in rows if r["template"] == "ai_video")


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_ai_footage_scene_is_generated_on_our_gpu_fitted_and_cached(owner, monkeypatch, files,
                                                                    tmp_path):
    server, seen = _gpu_stub(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_test")         # FLUX is gated: keyframes need a token
    try:
        row = {"id": 1, "version": 1, "template": "ai_video",
               "props": {"prompt": "macro shot of circuit traces lighting up", "caption": ""},
               "audio": {"duration_s": 3.75}}
        work = tmp_path / "w"
        work.mkdir()
        clip = storyboard.render_scene(row, (1080, 1920), work, org_id=1)
        assert clip["how"] == "wan2.2"
        # A FLUX keyframe first, then Wan animates it (image-to-video).
        assert [path for path, _ in seen] == ["/v1/images/generations", "/v1/video/generations"]
        video_body = seen[1][1]
        assert video_body["image_b64"] and "cinematic" in seen[0][1]["prompt"]
        assert (video_body["width"], video_body["height"]) == (704, 1280)   # vertical shot
        local = storage.fetch_to(clip["key"], tmp_path / "out.mp4")
        probe = video.probe_media(local)
        assert (probe["width"], probe["height"]) == (1080, 1920)
        # The 2 s shot is held to the scene (narration + the calm pause after it).
        assert abs(float(probe["duration_s"]) - storyboard.scene_seconds(row)) < 0.2
        again = storyboard.render_scene(row, (1080, 1920), work, org_id=1)
        assert again.get("cached") and len(seen) == 2           # no second GPU call
    finally:
        server.shutdown()


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_ai_footage_without_a_gpu_falls_back_and_is_retried_next_time(owner, monkeypatch, files,
                                                                     tmp_path):
    monkeypatch.delenv("GPU_MEDIA_URL", raising=False)
    monkeypatch.delenv("VOXCPM_URL", raising=False)
    monkeypatch.setattr(hyperframes, "available", lambda: (False, "tests"))
    row = {"id": 2, "version": 1, "template": "ai_video",
           "props": {"prompt": "x", "caption": "Rules beat hunches"}, "audio": {"duration_s": 2}}
    work = tmp_path / "w2"
    work.mkdir()
    first = storyboard.render_scene(row, (1920, 1080), work, org_id=1)
    assert first["how"] == "card" and not first.get("cached")
    assert not storyboard.render_scene(row, (1920, 1080), work, org_id=1).get("cached")


def test_veo_is_gone_from_setup_and_the_menus():
    from growth_api.app import settings, workspace

    assert "veo" not in {s.key for s in settings.SECTIONS}
    assert "gpu" in {s.key for s in settings.SECTIONS}
    tabs = [t.href for st in workspace.STAGES for t in st.tabs]
    assert "/admin/veo" not in tabs


# ------------------------------------------------------------------ launch-per-batch GPU

class _FakeEC2:
    def __init__(self, refuse_spot=True):
        self.calls, self.terminated, self.refuse_spot = [], [], refuse_spot
        self.state = "running"

    def describe_images(self, **kw):
        if "ImageIds" in kw:
            return {"Images": [{"BlockDeviceMappings": [
                {"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 100}}]}]}
        return {"Images": [{"ImageId": "ami-old", "CreationDate": "2026-01-01"},
                           {"ImageId": "ami-new", "CreationDate": "2026-04-27"}]}

    def run_instances(self, **kw):
        self.calls.append(kw)
        if self.refuse_spot and "InstanceMarketOptions" in kw:
            raise RuntimeError("MaxSpotInstanceCountExceeded")
        return {"Instances": [{"InstanceId": "i-gpu1", "PrivateIpAddress": "172.31.5.5"}]}

    def describe_instances(self, **kw):
        return {"Reservations": [{"Instances": [{"State": {"Name": self.state}}]}]}

    def terminate_instances(self, **kw):
        self.terminated += kw["InstanceIds"]


class _FakeS3:
    def __init__(self):
        self.uploads = []

    def upload_file(self, path, bucket, key):
        self.uploads.append((bucket, key))


def _launch_env(monkeypatch):
    monkeypatch.setenv("GPU_MEDIA_AUTO_LAUNCH", "true")
    monkeypatch.setenv("MEDIA_S3_BUCKET", "media-bucket")
    monkeypatch.setenv("GPU_MEDIA_SECURITY_GROUP", "sg-gpu")
    monkeypatch.setenv("GPU_MEDIA_SUBNET_IDS", "subnet-a")
    for name in ("GPU_MEDIA_URL", "VOXCPM_URL", "GPU_MEDIA_INSTANCE_TYPES", "GPU_MEDIA_API_KEY",
                 "VOXCPM_API_KEY", "GPU_MEDIA_FALLBACK_REGION", "GPU_MEDIA_REGION"):
        monkeypatch.delenv(name, raising=False)
    q("DELETE FROM service_state WHERE name = 'gpu_media'")
    ec2, s3 = _FakeEC2(), _FakeS3()
    monkeypatch.setattr(gpumedia, "_ec2", lambda where=None: ec2)
    monkeypatch.setattr(gpumedia, "_s3", lambda where=None: s3)
    return ec2, s3


def test_launch_tries_spot_then_on_demand_and_the_instance_deletes_itself(migrated,  # noqa: F811
                                                                          monkeypatch):
    ec2, s3 = _launch_env(monkeypatch)
    info = gpumedia.launch("video")
    assert s3.uploads == [("media-bucket", "gpu-media/server.py")]
    spot = [c for c in ec2.calls if "InstanceMarketOptions" in c]
    assert spot and spot[0]["InstanceType"] == "g6e.xlarge"         # enough RAM/VRAM for Wan
    final = ec2.calls[-1]
    assert "InstanceMarketOptions" not in final                    # fell back to on-demand
    assert final["InstanceInitiatedShutdownBehavior"] == "terminate"
    assert final["ImageId"] == "ami-new" and final["SubnetId"] == "subnet-a"
    assert final["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"] is True
    assert {"Key": "Project", "Value": "vyomquant-gpu-media"} in \
        final["TagSpecifications"][0]["Tags"]
    script = final["UserData"]
    assert "shutdown -h +180" in script and "s3://media-bucket/gpu-media" in script
    assert info["token"] in script and info["market"] == "on-demand"
    assert gpumedia.url() == "http://172.31.5.5:8808"
    assert gpumedia.headers()["Authorization"] == f"Bearer {info['token']}"
    voice = gpumedia._types("voice")
    assert voice[0] == "g6.xlarge" and "g4dn.xlarge" in voice      # L4 first, T4 fallback


def test_ensure_running_launches_once_and_waits_for_health(migrated, monkeypatch):  # noqa: F811
    ec2, _s3 = _launch_env(monkeypatch)
    answers = iter([False, True])
    monkeypatch.setattr(gpumedia, "healthy", lambda timeout=5: next(answers, True))
    monkeypatch.setattr(gpumedia.time, "sleep", lambda s: None)
    gpumedia.ensure_running("voice")
    assert len([c for c in ec2.calls if "InstanceMarketOptions" not in c]) == 1


def test_idle_backstop_terminates_a_forgotten_instance(migrated, monkeypatch):  # noqa: F811
    ec2, _s3 = _launch_env(monkeypatch)
    gpumedia.touch(instance_id="i-gpu1", launched_at=time.time() - 7200)
    q("""UPDATE service_state SET meta = meta || '{"last_used": 1}'::jsonb
          WHERE name = 'gpu_media'""")
    gpumedia.sweep_idle()
    assert ec2.terminated == ["i-gpu1"]
    ec2.terminated.clear()
    gpumedia.touch()                                                # just used
    gpumedia.sweep_idle()
    assert ec2.terminated == []


def test_a_long_job_keeps_its_lease(migrated, monkeypatch):  # noqa: F811
    monkeypatch.setenv("JOB_LEASE_RENEW_SECONDS", "0.2")
    job = jobs.enqueue("zz_slow", {})
    q("UPDATE jobs SET status = 'running', locked_at = now() - interval '1 hour' WHERE id = %s",
      (job["id"],))
    jobs.HANDLERS["zz_slow"] = lambda j: time.sleep(0.7) or {}
    try:
        assert jobs.run_one(one("SELECT * FROM jobs WHERE id = %s", (job["id"],))) == "done"
        # renewed while running, so the reaper never saw it as abandoned
        assert one("SELECT status FROM jobs WHERE id = %s", (job["id"],))["status"] == "done"
    finally:
        jobs.HANDLERS.pop("zz_slow", None)


def test_pixabay_picks_a_large_enough_rendition(monkeypatch):
    import io
    import urllib.request

    payload = {"hits": [{"videos": {"large": {"url": "https://x/l.mp4", "width": 1920},
                                    "medium": {"url": "https://x/m.mp4", "width": 1280},
                                    "small": {"url": "https://x/s.mp4", "width": 960}}}]}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=0: Resp(json.dumps(payload).encode()))
    assert storyboard.pixabay_pick("trading desk", "k") == "https://x/m.mp4"


def test_stock_download_names_a_user_agent(monkeypatch, tmp_path):
    """Pixabay's CDN answers Python's default user agent with 403, so every stock scene fell
    back to a title card until the download named one."""
    import urllib.request

    seen = []
    monkeypatch.setenv("PIXABAY_API_KEY", "k")
    monkeypatch.setattr(storyboard, "pixabay_pick", lambda q, k: "https://cdn.example/v.mp4")

    def fake_urlopen(req, timeout=0):
        seen.append(req)
        raise RuntimeError("stop after the request")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError):
        storyboard._render_stock({"query": "desk"}, 3, (1280, 720), tmp_path / "o.mp4", tmp_path)
    assert isinstance(seen[0], urllib.request.Request)
    assert "Python-urllib" not in (seen[0].get_header("User-agent") or "Python-urllib")


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_final_mix_is_mastered_to_streaming_loudness(tmp_path):
    quiet = tmp_path / "q.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=320x240:d=6",
                    "-f", "lavfi", "-i", "sine=f=330:d=6", "-af", "volume=0.05", "-shortest",
                    "-c:v", "libx264", "-c:a", "aac", str(quiet)], check=True)
    out = storyboard.loudness_normalise(quiet, tmp_path / "loud.mp4")
    log = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(out), "-af",
                          "ebur128=framelog=quiet", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    import re as _re

    lufs = float(_re.findall(r"I:\s+(-?[\d.]+) LUFS", log)[-1])
    assert -16.5 <= lufs <= -11.5


def test_chart_template_scales_bars_and_escapes_labels():
    html = hyperframes.compose("chart", {"title": "Fees", "labels": ["A<b>", "B"],
                                         "values": ["0.10", "0.05"], "unit": "%"},
                               4, (1920, 1080))
    assert "A&lt;b&gt;" in html and "width:100.0%" in html and "width:50.0%" in html


def test_engines_page_lists_every_planned_repo(owner):
    from growth_api.app import engines

    page = client_for(owner).get("/admin/video/engines")
    assert page.status_code == 200
    for name in ("HyperFrames", "Wan 2.2", "VoxCPM2", "ACE-Step", "FLUX", "LTX-2.5", "ComfyUI"):
        assert name in page.text
    assert {e["status"] for e in engines.ENGINES} <= {"used", "available", "not used"}


# ------------------------------------------------------------------ voices and looks

def test_each_project_speaks_in_its_chosen_narrator(owner, monkeypatch, files, voice_calls):
    from growth_api.app import looks

    used = []
    real = video.tts_voice
    monkeypatch.setattr(video, "tts_voice", lambda: used.append(real()) or real())
    _plan(monkeypatch, [])
    p = _project(owner, art={"voice": "priya"})
    _run("storyboard", p["id"])
    _run("voiceover", p["id"])
    assert set(used) == {looks.VOICES["priya"]["edge"]}
    assert looks.CURRENT_VOICE.get() == looks.DEFAULT_VOICE      # reset after the stage
    n = len(voice_calls)
    q("""UPDATE video_projects SET artefacts = artefacts || '{"voice": "kabir"}'::jsonb
          WHERE id = %s""", (p["id"],))
    _run("voiceover", p["id"])
    assert len(voice_calls) == 2 * n                               # new narrator, new voice


def test_voxcpm_asks_the_gpu_for_the_projects_narrator(monkeypatch, tmp_path):
    from growth_api.app import looks

    seen = {}

    def fake_post(path, body, destination, **kw):
        seen.update(body)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1",
                        str(destination)], check=True)
        return {"gpu_seconds": 1}

    monkeypatch.setattr(gpumedia, "post", fake_post)
    token = looks.CURRENT_VOICE.set("maya")
    try:
        voxcpm.synthesise("Hello.", tmp_path / "o.mp3", voice="x", rate="+0%")
    finally:
        looks.CURRENT_VOICE.reset(token)
    assert seen["voice"] == "maya"
    assert seen["input"] == f"({looks.VOICES['maya']['design']})Hello."


def test_new_projects_store_voice_and_look_and_the_style_route_changes_them(owner):
    p = video.create_project(org_id=1, topic="Fees", pillar="educational",
                             created_by=owner["id"], voice="dev", theme="aurora")
    assert (p["artefacts"]["voice"], p["artefacts"]["theme"]) == ("dev", "aurora")
    junk = video.create_project(org_id=1, topic="Fees", pillar="educational",
                                created_by=owner["id"], voice="nope", theme="nope")
    assert (junk["artefacts"]["voice"], junk["artefacts"]["theme"]) == ("arjun", "signal")
    c = client_for(owner)
    r = c.post(f"/admin/video/{p['id']}/style", data={"voice": "maya", "theme": "clean"},
               follow_redirects=False)
    assert r.status_code == 303
    art = one("SELECT artefacts FROM video_projects WHERE id = %s", (p["id"],))["artefacts"]
    assert (art["voice"], art["theme"]) == ("maya", "clean")
    page = c.get("/admin/video")
    assert "Narrator" in page.text and "Look" in page.text


def test_theme_changes_the_scene_render_and_its_cache_key(owner, monkeypatch, files, tmp_path):
    seen = []

    def render(markup, destination, *, assets=None):
        seen.append(markup)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=s=320x180:d=1:r=30", "-pix_fmt", "yuv420p", str(destination)],
                       check=True)
        return destination

    monkeypatch.setattr(hyperframes, "available", lambda: (True, "fake"))
    monkeypatch.setattr(hyperframes, "render", render)
    row = {"id": 9, "version": 1, "template": "title", "props": {"headline": "Hi"},
           "audio": {"duration_s": 1}}
    a = storyboard.render_scene(row, (1920, 1080), tmp_path, org_id=1, theme="sunset")
    b = storyboard.render_scene(row, (1920, 1080), tmp_path, org_id=1, theme="terminal")
    assert a["hash"] != b["hash"] and len(seen) == 2
    assert "#f97316" in seen[0] and '"JetBrains Mono"' in seen[1]
    assert 'tl.to("#fg",{opacity:0' in seen[0]                      # eases out before the cut


def test_without_a_hugging_face_token_ai_shots_skip_the_gated_flux_keyframe(owner, monkeypatch,
                                                                           files, tmp_path):
    server, seen = _gpu_stub(monkeypatch, tmp_path)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    try:
        row = {"id": 3, "version": 1, "template": "ai_video",
               "props": {"prompt": "slow aerial over a city at dusk", "caption": ""},
               "audio": {"duration_s": 2}}
        work = tmp_path / "w3"
        work.mkdir()
        assert storyboard.render_scene(row, (1920, 1080), work, org_id=1)["how"] == "wan2.2"
        assert [path for path, _ in seen] == ["/v1/video/generations"]
        assert "image_b64" not in seen[0][1]
    finally:
        server.shutdown()


def test_a_running_voice_instance_is_replaced_for_video_work(migrated, monkeypatch):  # noqa: F811
    assert gpumedia._fits({"type": "g4dn.xlarge"}, "voice")
    assert not gpumedia._fits({"type": "g5.xlarge"}, "video")      # 16 GB RAM: OOM-killed live
    assert gpumedia._fits({"type": "g6e.xlarge"}, "video")
    assert "HF_TOKEN=hf_x" in (monkeypatch.setenv("HF_TOKEN", "hf_x") or
                               gpumedia.boot_script("t", music=False))


def test_an_autofilled_email_is_not_taken_for_a_gpu_server(monkeypatch):
    """A browser once autofilled the owner's e-mail into GPU_MEDIA_URL; every GPU request then
    went to 'name@example.com/...' and the launched instance idled until it deleted itself."""
    from growth_api.app import gpumedia, settings

    for name in ("GPU_MEDIA_URL", "VOXCPM_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GPU_MEDIA_AUTO_LAUNCH", "true")
    monkeypatch.setattr(gpumedia, "_state", lambda: {"ip": "10.0.0.7"})
    monkeypatch.setenv("GPU_MEDIA_URL", "someone@example.com")
    assert gpumedia.url() == f"http://10.0.0.7:{gpumedia.PORT}"

    fld = settings.CATALOGUE["GPU_MEDIA_URL"]
    with pytest.raises(settings.SettingError):
        settings.normalise(fld, "someone@example.com")
    assert settings.normalise(fld, "http://10.0.1.20:8808") == "http://10.0.1.20:8808"


def test_setup_inputs_opt_out_of_browser_autofill():
    from growth_api.app import pipeline, settings

    fld = settings.CATALOGUE["GPU_MEDIA_URL"]
    text = pipeline._field_input(fld, {"value": "", "is_set": False, "source": "not set"}, "")
    assert "autocomplete=off" in text
    secret = pipeline._field_input(settings.CATALOGUE["GPU_MEDIA_API_KEY"],
                                   {"value": "", "is_set": False, "source": "not set"}, "")
    assert "autocomplete=new-password" in secret


def test_launch_falls_back_to_the_second_region_when_home_has_no_gpu(migrated,  # noqa: F811
                                                                      monkeypatch):
    """Production, Dec 2026: ap-south-1 had no GPU of any size in any zone for hours."""
    _launch_env(monkeypatch)
    monkeypatch.setenv("GPU_MEDIA_REGION", "ap-south-1")
    monkeypatch.setenv("GPU_MEDIA_FALLBACK_REGION", "us-east-1")
    monkeypatch.setenv("GPU_MEDIA_FALLBACK_SUBNET_IDS", "subnet-use1a,subnet-use1b")
    monkeypatch.setenv("GPU_MEDIA_FALLBACK_SECURITY_GROUP", "sg-use1")
    monkeypatch.setenv("GPU_MEDIA_FALLBACK_BUCKET", "cache-use1")

    class Full(_FakeEC2):
        def run_instances(self, **kw):
            self.calls.append(kw)
            raise RuntimeError("InsufficientInstanceCapacity: We currently do not have "
                               "sufficient capacity")

    class Open(_FakeEC2):
        def run_instances(self, **kw):
            self.calls.append(kw)
            if "InstanceMarketOptions" in kw:
                raise RuntimeError("MaxSpotInstanceCountExceeded")
            return {"Instances": [{"InstanceId": "i-use1", "PrivateIpAddress": "10.77.3.4"}]}

    clients = {"ap-south-1": Full(), "us-east-1": Open()}
    uploads = []
    monkeypatch.setattr(gpumedia, "_ec2",
                        lambda where=None: clients[where or gpumedia._instance_region()])
    monkeypatch.setattr(gpumedia, "_s3", lambda where=None: type("S", (), {
        "upload_file": lambda self, p, b, k: uploads.append((where, b, k))})())
    info = gpumedia.launch("video")
    assert info["region"] == "us-east-1" and info["instance_id"] == "i-use1"
    assert clients["ap-south-1"].calls                      # home was tried first
    final = clients["us-east-1"].calls[-1]
    assert final["SecurityGroupIds"] == ["sg-use1"]
    assert final["SubnetId"].startswith("subnet-use1")
    assert "s3://cache-use1/gpu-media" in final["UserData"]
    assert "AWS_DEFAULT_REGION=us-east-1" in final["UserData"]
    assert ("us-east-1", "cache-use1", "gpu-media/server.py") in uploads
    assert gpumedia.url() == "http://10.77.3.4:8808"
    assert gpumedia._instance_region() == "us-east-1"       # later checks ask the right region


def test_an_unsupported_zone_is_not_asked_again(migrated, monkeypatch):  # noqa: F811
    ec2, _s3 = _launch_env(monkeypatch)
    monkeypatch.setenv("GPU_MEDIA_SUBNET_IDS", "subnet-c")

    def unsupported(**kw):
        ec2.calls.append(kw)
        raise RuntimeError("Unsupported: not supported in your requested Availability Zone")

    ec2.run_instances = unsupported
    with pytest.raises(RuntimeError):
        gpumedia.launch("voice")
    asked = [(c["InstanceType"], "InstanceMarketOptions" in c) for c in ec2.calls]
    assert len(asked) == len(set(t for t, _ in asked))     # each type once, not per market
