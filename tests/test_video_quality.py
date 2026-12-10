"""Explainer-grade video: data scenes that build, the QR end card, boxed captions, AI styles."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_all_formats import SAFE, client_for, fakes, owner  # noqa: F401,I001
from tests.test_social_meta import clean, migrated, user  # noqa: F401

from growth_api.app import hyperframes, looks, storyboard

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
PORTRAIT = (1080, 1920)


# ---------------------------------------------------------------- templates

def test_line_draws_itself_flags_one_point_and_says_it_is_illustrative():
    html = hyperframes.compose("line", {
        "title": "Fourteen days", "emphasis": "It will break a fragile one.",
        "values": ["2", "2.4", "2.9", "3.4", "1.9", "2.5"], "event_at": "4",
        "event_label": "vol spike", "threshold": "1.5", "threshold_label": "your risk limit",
        "end_label": "rule applies"}, 7, PORTRAIT)
    assert '<polyline id="ln"' in html and "strokeDashoffset:0" in html
    assert 'id="evl"' in html and "vol spike" in html            # the flagged segment
    assert "your risk limit" in html and "stroke-dasharray" in html
    assert "illustrative, not real data" in html
    assert 'class="emph"' in html and "fragile one" in html


def test_line_survives_junk_values_and_escapes_labels():
    html = hyperframes.compose("line", {"title": "x", "values": ["a", "b"],
                                        "event_label": "<b>", "event_at": "99"}, 4, PORTRAIT)
    assert "<polyline" in html and "<b>" not in html.split("<body>")[1].split("<script")[0] \
        .replace("<b>Aa", "")


def test_tiles_count_up_and_flag_the_chosen_ones():
    html = hyperframes.compose("tiles", {"title": "14 days", "count": "14",
                                         "highlight": ["9", "10", "x"]}, 6, PORTRAIT)
    assert html.count('class="tile"') + html.count('class="tile hit"') == 14
    assert html.count('class="tile hit"') == 2
    assert "stagger" in html


def test_the_title_twist_line_lands_later():
    html = hyperframes.compose("title", {"headline": "Fourteen days won't prove an edge.",
                                         "emphasis": "It will break a fragile one."}, 6, PORTRAIT)
    assert 'class="emph"' in html and 'tl.fromTo(".emph"' in html


def test_the_planner_is_offered_the_new_templates_but_never_the_end_card():
    catalogue = json.loads(hyperframes.preview_json())
    assert {"line", "tiles"} <= set(catalogue) and "endcard" not in catalogue


# ---------------------------------------------------------------- end card

def test_end_card_links_to_the_platform_with_tracking(monkeypatch):
    monkeypatch.delenv("VIDEO_QR_URL", raising=False)
    url = storyboard.qr_url(14)
    assert url.startswith(storyboard.PRODUCT_SITE.rstrip("/"))
    assert "utm_medium=qr" in url and "utm_campaign=v14" in url
    assert storyboard.site_label() == "vyomquant.in"
    props = storyboard.end_card_props(14, True)
    assert props["qr_svg"].startswith("<svg") and props["qr_pad"] > 0
    assert "unregulated" in props["disclaimer"]        # the full risk disclosure is on the card
    html = hyperframes.compose("endcard", props, 4.5, PORTRAIT)
    assert "<svg" in html and "vyomquant.in" in html
    assert 'tl.to("#fg",{opacity:0' not in html        # the last frame holds


def test_the_qr_code_actually_scans():
    cv2 = pytest.importorskip("cv2")
    import numpy as np
    import segno

    url = storyboard.qr_url(7)
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=12, border=4)
    img = cv2.imdecode(np.frombuffer(buf.getvalue(), np.uint8), cv2.IMREAD_COLOR)
    assert cv2.QRCodeDetector().detectAndDecode(img)[0] == url


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_append_end_card_extends_picture_and_sound_together(tmp_path):
    visual, card, voice = tmp_path / "v.mp4", tmp_path / "c.mp4", tmp_path / "n.m4a"
    for path, colour, secs in ((visual, "blue", 2), (card, "white", 6)):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c={colour}:s=320x568:d={secs}", "-c:v", "libx264",
                        str(path)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=2", "-c:a",
                    "aac", str(voice)], check=True)
    out_v, out_a, total = storyboard.append_end_card(visual, voice, card, 2.0, (320, 568),
                                                     tmp_path, "t")
    from growth_api.app import video

    assert total == pytest.approx(2.0 + storyboard.END_CARD_SECONDS)
    assert video._probe_duration(out_v) == pytest.approx(total, abs=0.15)
    assert video._probe_duration(out_a) == pytest.approx(total, abs=0.15)


def test_the_short_leaves_room_for_the_end_card(monkeypatch):
    from growth_api.app import video

    rows = [{"id": i, "template": "title", "props": {}, "audio": {"duration_s": 9.5}}
            for i in range(10)]
    picked = []

    def fake_render(row, *a, **k):
        picked.append(row["id"])
        raise RuntimeError("stop")

    monkeypatch.setattr(storyboard, "render_scene", fake_render)
    project = type("P", (), {"id": 1, "org_id": 1, "artefacts": {}})()
    storyboard._vertical_short(project, rows, Path("/tmp"), None, None, None)
    longest = video.SHORT_MAX_SECONDS - storyboard.END_CARD_SECONDS
    assert picked and len(picked) * storyboard.scene_seconds(rows[0]) <= longest


def test_end_card_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("VIDEO_END_CARD", "false")
    assert not storyboard.end_card_on()


# ---------------------------------------------------------------- captions

def test_captions_sit_in_a_box_readable_over_any_picture():
    ass = storyboard.build_ass([{"w": "Fourteen", "s": 0, "e": .4},
                                {"w": "days.", "s": .4, "e": .8}], PORTRAIT, highlight="0x2DD4BF")
    style = next(line for line in ass.splitlines() if line.startswith("Style: Cap,"))
    assert style.split(",")[15] == "3"      # BorderStyle 3: an opaque box behind the words


# ---------------------------------------------------------------- AI styles (Phase B)

def test_every_ai_style_keeps_people_out():
    for key, spec in looks.AI_STYLES.items():
        assert "face" not in spec["prompt"].replace("no characters or faces", "")


def test_the_style_reaches_the_keyframe_and_the_shot(monkeypatch, tmp_path):
    from growth_api.app import gpumedia

    prompts = []

    def image(prompt, dest, size):
        prompts.append(("image", prompt))
        Path(dest).write_bytes(b"png")
        return {"gpu_seconds": 1}

    monkeypatch.setattr(gpumedia, "generate_image", image)
    monkeypatch.setattr(storyboard, "cache_get", lambda key: None)
    monkeypatch.setattr(storyboard, "cache_put", lambda *a, **k: None)
    monkeypatch.setattr(storyboard.storage, "save_path",
                        lambda *a, **k: type("S", (), {"key": "k"})())
    token = looks.CURRENT_AI_STYLE.set("cartoon")
    try:
        storyboard.keyframe("a calm harbour at dusk", (720, 1280), tmp_path)
    finally:
        looks.CURRENT_AI_STYLE.reset(token)
    assert "flat 2D cartoon" in prompts[0][1]


def test_cinematic_keeps_the_cache_keys_of_shots_already_paid_for():
    token = looks.CURRENT_AI_STYLE.set("cinematic")
    try:
        assert storyboard.ai_style()[0] == "cinematic"
    finally:
        looks.CURRENT_AI_STYLE.reset(token)
    # The default prompt is the one that existed before styles, so keyframe keys match.
    assert looks.ai_style_prompt("cinematic").startswith("cinematic, premium technology")


def test_the_storyboard_picks_a_style_when_left_on_auto(monkeypatch):
    from growth_api.app import llm

    monkeypatch.setattr(storyboard, "ai_footage_ready", lambda: True)
    seen = {}

    def fake(prompt, **kw):
        seen["prompt"] = prompt
        return {"ai_style": "isometric",
                "scenes": [{"i": 0, "template": "title", "props": {"headline": "Hi"}}]}

    monkeypatch.setattr(llm, "complete_json", fake)
    chosen: dict = {}
    storyboard.plan_with_model(["Hello there."], title="t", aspect="vertical", knowledge="",
                               ai_style="auto", chosen=chosen)
    assert chosen == {"ai_style": "isometric"} and '"ai_style"' in seen["prompt"]

    chosen = {}
    storyboard.plan_with_model(["Hello there."], title="t", aspect="vertical", knowledge="",
                               ai_style="cartoon", chosen=chosen)
    assert chosen == {}                     # a style the operator chose is not overridden


def test_a_new_video_remembers_its_ai_style(owner):  # noqa: F811
    from growth_api.app import video

    p = video.create_project(org_id=owner["org_id"], topic="t", pillar="educational",
                             created_by=owner["id"], ai_style="render3d")
    assert p["artefacts"]["ai_style"] == "render3d"
    p = video.create_project(org_id=owner["org_id"], topic="t", pillar="educational",
                             created_by=owner["id"], ai_style="nonsense")
    assert p["artefacts"]["ai_style"] == "auto"


def test_a_default_on_switch_shows_ticked_so_saving_does_not_turn_it_off(monkeypatch):
    """Unset default-on flags rendered unticked; saving the section then stored 'false' and
    quietly removed the burned-in risk disclaimer."""
    from growth_api.app import pipeline, settings

    for name in ("VIDEO_DISCLAIMER_IN_VIDEO", "VIDEO_END_CARD", "VIDEO_AI_FOOTAGE",
                 "GPU_MEDIA_SPOT"):
        fld = settings.CATALOGUE[name]
        unset = pipeline._field_input(fld, {"value": "", "is_set": False,
                                            "source": "not set"}, "")
        assert " checked" in unset, name
        off = pipeline._field_input(fld, {"value": "false", "is_set": True,
                                          "source": "set here"}, "")
        assert " checked" not in off, name


def test_no_gpu_capacity_is_not_retried_by_every_scene(monkeypatch):
    """AWS once had no GPU of any size in any zone; each AI scene walked the whole launch list
    again. After one failure, the next scenes fall back at once for the cool-down."""
    from growth_api.app import gpumedia

    state = {"capacity_failed_at": __import__("time").time()}
    monkeypatch.setattr(gpumedia, "_state", lambda: state)
    monkeypatch.setattr(gpumedia, "healthy", lambda: False)
    monkeypatch.setattr(gpumedia, "auto_launch", lambda: True)
    monkeypatch.setattr(gpumedia, "launch", lambda need: pytest.fail("must not launch"))

    class _Tx:
        def __enter__(self):
            return object()

        def __exit__(self, *a):
            return False

    from growth_api.app import db
    monkeypatch.setattr(db, "tx", lambda: _Tx())
    monkeypatch.setattr(db, "tone", lambda *a, **k: None)
    assert gpumedia.capacity_wait() > 0
    with pytest.raises(RuntimeError, match="no GPU capacity"):
        gpumedia.ensure_running("video")
    state["capacity_failed_at"] = 0
    assert gpumedia.capacity_wait() == 0


def test_bigger_gpu_sizes_are_tried_after_the_usual_ones():
    from growth_api.app import gpumedia

    video_types = gpumedia.TYPES["video"]
    assert video_types[0] == "g6e.xlarge" and "g6.4xlarge" in video_types
    assert all(t.split(".")[0] in ("g4dn", "g5", "g6", "g6e") for t in video_types)


def test_the_end_card_headline_is_the_ask_never_the_last_scenes_words(monkeypatch):
    """Seen in production: the last scene narrated the risk disclosure, Grok titled it 'No
    recourse for losses', and that became the QR card's headline."""
    monkeypatch.delenv("VIDEO_END_CARD_HEADLINE", raising=False)
    props = storyboard.end_card_props(16, True)
    assert props["headline"] == "Try it on VyomQuant"
    assert not hasattr(storyboard, "_closing_headline")


def test_ace_step_gets_a_real_key_and_every_call_sends_it():
    """ACE-Step treats ACESTEP_API_KEY="" as a key to send; every music call got 401 (seen in
    production). The GPU server now sets a random key and sends it on each call."""
    src = (Path(storyboard.__file__).parent / "data" / "gpu_media_server.py").read_text()
    assert '"ACESTEP_API_KEY": ACE_KEY' in src and '"ACESTEP_API_KEY": ""' not in src
    assert src.count('f"Bearer {ACE_KEY}"') >= 2          # the JSON calls and the audio fetch


def test_line_labels_do_not_collide_at_the_end():
    html = hyperframes.compose("line", {"title": "x", "values": ["5", "4", "3", "2"],
                                        "threshold": "2", "threshold_label": "your rule",
                                        "end_label": "rule applies"}, 5, PORTRAIT)
    thr = html.split('<g id="thr">')[1].split("</g>")[0]
    assert 'text-anchor="start"' in thr and 'x="0"' in thr


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_the_silent_end_card_is_not_a_quality_warning(tmp_path):
    film = tmp_path / "f.mp4"
    talk = 6.0
    total = talk + storyboard.END_CARD_SECONDS
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"color=s=320x568:d={total}", "-f", "lavfi", "-i",
                    f"sine=f=300:d={talk}", "-af", f"apad=whole_dur={total}", "-shortest",
                    "-c:v", "libx264", "-c:a", "aac", str(film)], check=True)
    report = storyboard.quality_check(film, expected_seconds=total, size=(320, 568))
    silence = next(c for c in report["checks"] if c["name"] == "no long silences")
    assert silence["ok"], silence


def test_a_pasted_youtube_package_becomes_a_topic_and_a_brief():
    """Project 15 in production: the topic box held a whole JSON package, the script was
    written from the raw JSON and the compliance gate blocked it."""
    from growth_api.app import video

    pasted = ('{\r\n  "title": "Why Most Drag-and-Drop Backtests Fail",\r\n'
              '  "thumbnail_text": "The Hidden Killer",\r\n'
              '  "chapters": [{"time": "0:00", "title": "The Promise vs Reality"}]\r\n}')
    topic, direction = video.clean_topic(pasted, "Keep it calm.")
    assert topic == "Why Most Drag-and-Drop Backtests Fail"
    assert direction.startswith("Keep it calm.") and "The Hidden Killer" in direction
    assert "The Promise vs Reality" in direction and "{" not in direction
    assert video.clean_topic("Plain topic", "d") == ("Plain topic", "d")
    assert video.clean_topic("{not json", "") == ("{not json", "")


def test_the_storyboard_asks_for_at_least_one_ai_shot_when_ai_is_on(monkeypatch):
    from growth_api.app import llm

    monkeypatch.setattr(storyboard, "ai_footage_ready", lambda: True)
    seen = {}

    def fake(prompt, **kw):
        seen["p"] = prompt
        return {"scenes": []}

    monkeypatch.setattr(llm, "complete_json", fake)
    storyboard.plan_with_model(["a.", "b.", "c.", "d.", "e."], title="t", aspect="vertical",
                               knowledge="")
    assert '"ai_video" for at least 1' in seen["p"]


def test_a_cut_off_json_topic_is_still_understood():
    """Project 15's stored topic was the JSON cut at 500 characters: not valid JSON."""
    from growth_api.app import video

    cut = ('{\r\n  "title": "Why Most Drag-and-Drop Backtests Fail",\r\n'
           '  "thumbnail_text": "The Hidden Killer",\r\n  "chapters": [\r\n'
           '    {"time": "0:00", "title": "The Promise vs Reality"},\r\n    {"time": "0')
    topic, direction = video.clean_topic(cut)
    assert topic == "Why Most Drag-and-Drop Backtests Fail"
    assert "The Hidden Killer" in direction and "The Promise vs Reality" in direction


def _gpu_down(monkeypatch, *, capacity: bool):
    from growth_api.app import gpumedia

    monkeypatch.setattr(gpumedia, "auto_launch", lambda: True)
    monkeypatch.setattr(gpumedia, "available", lambda: (True, "auto"))

    def boom(need):
        raise RuntimeError("Could not launch a GPU instance: InsufficientInstanceCapacity")

    monkeypatch.setattr(gpumedia, "ensure_running", boom)
    monkeypatch.setattr(gpumedia, "capacity_wait", lambda: 300 if capacity else 0)


def test_no_gpu_capacity_defers_the_stage_instead_of_degrading(owner, monkeypatch):  # noqa: F811
    """Project 19 in production: AWS had no GPU in the region, and the video quietly shipped
    with the fallback voice, a card instead of the AI shot and no music."""
    from growth_api.app import video
    from growth_api.app.db import one

    p = video.create_project(org_id=owner["org_id"], topic="t", pillar="educational",
                             created_by=owner["id"])
    _gpu_down(monkeypatch, capacity=True)
    with pytest.raises(video.StageDeferred):
        storyboard.need_gpu(type("P", (), {"id": p["id"]})(), [], "video")
    since = one("SELECT artefacts->>'gpu_wait_since' AS s FROM video_projects WHERE id = %s",
                (p["id"],))["s"]
    assert since

    # Past the window: carry on with the fallbacks, and say so.
    monkeypatch.setattr(storyboard, "GPU_WAIT_MINUTES", 0)
    note = storyboard.need_gpu(type("P", (), {"id": p["id"]})(), [], "video")
    assert "No GPU after" in note["gpu_unavailable"]


def test_a_gpu_failure_that_is_not_capacity_does_not_wait(owner, monkeypatch):  # noqa: F811
    from growth_api.app import video

    p = video.create_project(org_id=owner["org_id"], topic="t", pillar="educational",
                             created_by=owner["id"])
    _gpu_down(monkeypatch, capacity=False)
    note = storyboard.need_gpu(type("P", (), {"id": p["id"]})(), [], "voice")
    assert note["gpu_unavailable"]


def test_a_deferred_stage_is_queued_again_not_failed(owner, monkeypatch):  # noqa: F811
    from growth_api.app import video
    from growth_api.app.db import one

    p = video.create_project(org_id=owner["org_id"], topic="t", pillar="educational",
                             created_by=owner["id"])

    def wait(project):
        raise video.StageDeferred("no GPU", 600)

    out = video._run_stage("voiceover", {"payload": {"project_id": p["id"]}}, wait)
    assert out["deferred"] == "no GPU" and out["retry_in_s"] == 600
    row = one("SELECT status, last_error FROM video_projects WHERE id = %s", (p["id"],))
    assert row["status"] == "queued" and "no GPU" in row["last_error"]
    job = one("""SELECT run_after > now() + interval '9 minutes' AS later FROM jobs
                  WHERE kind = 'video_voiceover' AND idempotency_key LIKE %s""",
              (f"video:{p['id']}:voiceover:wait:%",))
    assert job and job["later"]


def test_the_video_page_says_when_it_was_made_without_the_gpu():
    from growth_api.app import videostudio

    html = videostudio._quality_warnings({"artefacts": {
        "voiceover": {"warning": "No GPU after 180 min of trying"}, "render": {}}})
    assert "Made without the GPU" in html and "180 min" in html
    assert videostudio._quality_warnings({"artefacts": {}}) == ""


def test_candles_build_one_by_one_and_are_marked_illustrative():
    html = hyperframes.compose("candles", {"title": "One rule", "pattern": "pullback",
                                           "indicator": "rsi",
                                           "marker_label": "RSI < 30: rule fires"}, 7, PORTRAIT)
    assert html.count('class="cd"') == 22                   # portrait: 22 candles
    assert 'id="rsi"' in html and "RSI 14" in html and 'id="mk"' in html
    assert "illustrative chart, not real data" in html
    ema = hyperframes.compose("candles", {"title": "t", "indicator": "ema"}, 7, (1920, 1080))
    assert ema.count('class="cd"') == 34 and 'id="ema"' in ema
    assert hyperframes.candle_series("uptrend", 10) == hyperframes.candle_series("uptrend", 10)


def test_flow_wires_the_blocks_in_order():
    html = hyperframes.compose("flow", {"title": "Wire it", "steps": [
        "Market feed", "RSI(14)", "RSI < 30", "Paper order"]}, 7, PORTRAIT)
    assert html.count('class="fb"') == 4 and html.count('class="fa"') == 3
    assert html.index("Market feed") < html.index("Paper order")


def test_stock_searches_stay_on_trading():
    assert storyboard.trading_query("growth network") == "growth network stock market"
    assert storyboard.trading_query("trading desk night") == "trading desk night"


def test_the_voice_and_pace_are_calm_by_default():
    from growth_api.app import video

    assert video.TTS_RATE.startswith("-") and video.WORDS_PER_MINUTE <= 135
    assert storyboard.SCENE_PAD >= 0.6 and 0.85 <= storyboard.VOICE_TEMPO < 1


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_calm_tempo_slows_the_voice_without_losing_it(tmp_path, monkeypatch):
    from growth_api.app import video

    clip = tmp_path / "v.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=4",
                    str(clip)], check=True)
    before = video._probe_duration(clip)
    storyboard.calm_tempo(clip)
    after = video._probe_duration(clip)
    assert after == pytest.approx(before / storyboard.VOICE_TEMPO, rel=0.05)
