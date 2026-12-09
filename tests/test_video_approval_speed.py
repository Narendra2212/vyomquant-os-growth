"""A video's script is approved on the video page and the video is then made straight away;
script drafts on Review turn into videos; and the light steps no longer wait for the 15-minute
tick, while the render uses faster encoder settings and lighter stock footage.

The model and FFmpeg are faked; the queue, the pages and the database are real.
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from tests.test_all_formats import SAFE, client_for, fakes, owner  # noqa: F401
from tests.test_social_meta import clean, make_destination, migrated, user  # noqa: F401

from growth_api.app import autopilot, fastlane, jobs, video  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402


NARRATION = " ".join([SAFE] * 30)


def _video_jobs(project_id: int) -> dict[str, str]:
    return {r["kind"]: r["status"] for r in q(
        "SELECT kind, status FROM jobs WHERE idempotency_key LIKE %s", (f"video:{project_id}:%",))}


def _at_compliance_done(owner, **kw) -> dict:
    """A classic project whose script stage has run, with compliance just finished. (The
    storyboard engine's pause comes after its scenes; see tests/test_storyboard.py.)"""
    kw.setdefault("engine", "classic")
    row = video.create_project(org_id=1, topic="Walk-forward", pillar="educational",
                               created_by=owner["id"], **kw)
    q("""UPDATE video_projects SET stage = 'compliance',
                artefacts = artefacts || %s::jsonb WHERE id = %s""",
      (json.dumps({"script": {"narration": NARRATION, "short_hook": SAFE}}), row["id"]))
    video._advance(video.Project.load(row["id"]), "compliance", {"narration_final": NARRATION})
    return one("SELECT * FROM video_projects WHERE id = %s", (row["id"],))


# ------------------------------------------------------------------ script approval

def test_ai_script_waits_for_approval_and_nothing_costly_runs(owner):
    project = _at_compliance_done(owner, approve_script=True)
    assert project["status"] == "awaiting_script" and project["stage"] == "voiceover"
    assert "video_voiceover" not in _video_jobs(project["id"])
    note = one("SELECT title, link FROM notifications WHERE user_id = %s ORDER BY id DESC LIMIT 1",
               (owner["id"],))
    assert note and note["link"] == f"/admin/video/{project['id']}"


def test_without_the_option_the_video_runs_straight_through(owner):
    project = _at_compliance_done(owner)
    assert project["status"] == "queued"
    assert _video_jobs(project["id"]).get("video_voiceover") == "queued"


def test_a_pasted_script_never_waits(owner):
    project = _at_compliance_done(owner, approve_script=True, script=NARRATION)
    assert project["status"] == "queued"


def test_approving_on_the_video_page_starts_the_video(owner):
    project = _at_compliance_done(owner, approve_script=True)
    c = client_for(owner)
    page = c.get(f"/admin/video/{project['id']}").text
    assert "Approve script and make the video" in page and "Walk-forward testing judges" in page
    r = c.post(f"/admin/video/{project['id']}/approve-script", data={"narration": NARRATION},
               follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    after = one("SELECT status, stage, artefacts FROM video_projects WHERE id = %s",
                (project["id"],))
    assert after["status"] == "queued" and after["stage"] == "voiceover"
    assert after["artefacts"]["script_approved"] is True
    assert _video_jobs(project["id"]).get("video_voiceover") == "queued"
    # Approving twice is refused, not double-queued.
    with pytest.raises(ValueError):
        video.approve_script(project["id"])


def test_an_edited_script_is_rechecked_then_runs_without_asking_again(owner):
    project = _at_compliance_done(owner, approve_script=True)
    edited = NARRATION + " One more sentence about out-of-sample data."
    assert video.approve_script(project["id"], narration=edited) == "rechecking"
    row = one("SELECT status, stage, artefacts FROM video_projects WHERE id = %s",
              (project["id"],))
    assert row["stage"] == "compliance" and row["artefacts"]["script"]["narration"] == edited
    # When compliance passes again it goes straight on to the voiceover.
    video._advance(video.Project.load(project["id"]), "compliance", {"narration_final": edited})
    row = one("SELECT status FROM video_projects WHERE id = %s", (project["id"],))
    assert row["status"] == "queued"
    assert _video_jobs(project["id"]).get("video_voiceover") == "queued"


def test_video_page_new_project_form_has_the_approval_option(owner):
    c = client_for(owner)
    assert "name=approve_script" in c.get("/admin/video").text
    r = c.post("/admin/video/new", data={"topic": "Fees", "pillar": "educational",
                                         "approve_script": "1"}, follow_redirects=False)
    assert r.status_code == 303
    row = one("SELECT artefacts FROM video_projects ORDER BY id DESC LIMIT 1")
    assert row["artefacts"].get("approve_script") is True


def test_create_page_video_run_asks_for_script_approval(owner, monkeypatch):
    c = client_for(owner)
    assert "name=approve_script" in c.get("/admin/pipeline/create?fmt=video").text
    assert "name=approve_script" not in c.get("/admin/pipeline/create?fmt=text").text
    tg = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    r = c.post("/admin/pipeline/create/run", data={
        "format": "video", "topic": "Fees", "angle": "educational",
        "destination_ids": str(tg["id"]), "approve_script": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    plan = one("SELECT * FROM autopilot_plans WHERE one_off ORDER BY id DESC LIMIT 1")
    assert plan["approve_script"] is True
    out = autopilot.run_plan(plan["id"])
    project = one("SELECT artefacts FROM video_projects WHERE id = %s",
                  (out["video_project_id"],))
    assert project["artefacts"].get("approve_script") is True


# ------------------------------------------------------------------ script drafts -> video

def test_a_video_script_draft_becomes_a_video_project(owner):
    from growth_api.app.common import save_draft

    q("TRUNCATE drafts, content_batches RESTART IDENTITY CASCADE")
    script_draft = save_draft("content", "youtube_short", "Fees eat backtests",
                              "HOOK: Your backtest ignores fees. BEAT 1: ... " + SAFE)
    post_draft = save_draft("content", "x", "A post", SAFE)
    c = client_for(owner)
    review = c.get("/admin/pipeline/review").text
    assert f'/admin/pipeline/draft/{script_draft["id"]}/video' in review
    assert f'/admin/pipeline/draft/{post_draft["id"]}/video' not in review

    r = c.post(f"/admin/pipeline/draft/{script_draft['id']}/video",
               data={"subject": "Fees eat backtests",
                     "body": "HOOK: Your backtest ignores fees. " + SAFE},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/video/")
    project = one("SELECT * FROM video_projects ORDER BY id DESC LIMIT 1")
    assert project["topic"] == "Fees eat backtests"
    assert project["artefacts"]["approve_script"] is True
    assert "Your backtest ignores fees" in project["artefacts"]["direction"]
    assert one("SELECT status FROM drafts WHERE id = %s", (script_draft["id"],))["status"] == \
        "approved"
    # A non-script draft cannot be sent down this path.
    assert c.post(f"/admin/pipeline/draft/{post_draft['id']}/video",
                  follow_redirects=False).status_code == 404


def test_the_direction_reaches_the_research_and_script_prompts(owner, monkeypatch):
    from growth_api.app import llm

    seen = []
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: seen.append(prompt) or {
        "topic": "Fees", "beats": [{"title": "t", "point": "p", "takeaway": "k"}]})
    row = video.create_project(org_id=1, topic="Fees", pillar="educational",
                               created_by=owner["id"], direction="DRAFT: keep the fee example")
    video._research(video.Project.load(row["id"]))
    assert "DRAFT: keep the fee example" in seen[0]


def test_text_drafts_no_longer_offer_video_script_channels(owner):
    page = client_for(owner).get("/admin/pipeline/create").text
    for ch in ("youtube_short", "reels"):
        assert f'name=draft_platforms value="{ch}"' not in page
    assert 'name=draft_platforms value="x"' in page


# ------------------------------------------------------------------ speed

def test_fast_lane_only_takes_light_kinds_and_runs_them_now(owner, monkeypatch):
    assert not set(fastlane.FAST_KINDS) & set(jobs.HEAVY_KINDS)
    for kind in fastlane.FAST_KINDS:
        jobs.register_handlers()
        assert kind in jobs.HANDLERS, kind
    q("DELETE FROM jobs")
    ran = []
    monkeypatch.setitem(jobs.HANDLERS, "video_research", lambda job: ran.append(job["id"]) or {})
    light = jobs.enqueue("video_research", {"project_id": 0})
    heavy = jobs.enqueue("video_render", {"project_id": 0})
    assert fastlane.tick_once() == 1
    assert ran == [light["id"]]
    assert one("SELECT status FROM jobs WHERE id = %s", (heavy["id"],))["status"] == "queued"
    assert not fastlane.enabled()  # never starts under pytest


def test_visual_track_reads_only_what_it_uses_and_encodes_fast(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(video, "_run_ffmpeg", lambda args, **kw: calls.append(args))
    clips = [tmp_path / f"c{i}.mp4" for i in range(3)]
    video._visual_track(clips, 30.0, video.LANDSCAPE, tmp_path / "v.mp4", intermediate=True)
    args = calls[-1]
    assert args[args.index("-preset") + 1] == "ultrafast"
    first_input = args.index("-i")
    assert args[first_input - 2] == "-t"
    # The final encode is the one viewers see: quality over speed (intermediates stay fast).
    video._visual_track(clips, 30.0, video.LANDSCAPE, tmp_path / "v.mp4")
    final = calls[-1]
    assert final[final.index("-preset") + 1] == video.X264_PRESET == "medium"
    assert final[final.index("-crf") + 1] == "19"
    assert final[final.index("-profile:v") + 1] == "high"


def test_stock_footage_prefers_the_smallest_file_that_is_big_enough(monkeypatch):
    import urllib.request

    payload = {"videos": [{"duration": 8, "video_files": [
        {"width": 3840, "link": "4k"}, {"width": 1920, "link": "fhd"},
        {"width": 1280, "link": "hd"}, {"width": 640, "link": "sd"}]}]}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=0: Resp(json.dumps(payload).encode()))
    assert video._pexels_pick("trading desk", "key") == "hd"


# ------------------------------------------------------------------ length

def test_length_is_read_from_the_choice_or_the_topic():
    assert video.resolve_length("short")["kind"] == "short"
    assert video.resolve_length("", "create me video regarding algotrading 20 second") == {
        "kind": "short", "seconds": 20}
    assert video.resolve_length("", "a 4 minute explainer")["kind"] == "standard"
    assert video.resolve_length("", "walk-forward testing")["kind"] == "long"


def _research_artefact():
    return {"topic": "Fees", "hook": "Fees decide.", "audience": "traders",
            "knowledge_gap": "they ignore fees", "facts": [{"claim": "fees compound"}],
            "beats": [{"title": "t", "point": "p", "takeaway": "k"}], "reengage": []}


def test_a_short_video_asks_for_a_short_script_and_uses_it_for_the_short(owner, monkeypatch):
    from growth_api.app import llm
    prompts = []
    words = " ".join(["word"] * 50)
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: prompts.append(prompt) or {
        "narration": words, "sections": [], "short_hook": "ignored"})
    row = video.create_project(org_id=1, topic="algotrading 20 second", pillar="educational",
                               created_by=owner["id"])
    q("UPDATE video_projects SET artefacts = artefacts || %s::jsonb WHERE id = %s",
      (json.dumps({"research": _research_artefact()}), row["id"]))
    out, _ = video._script(video.Project.load(row["id"]))
    assert "short (under a minute)" in prompts[0] and "about 48 words" in prompts[0]
    assert out["script"]["short_hook"] == words


def test_narration_only_in_sections_is_joined_and_a_short_answer_is_retried(owner, monkeypatch):
    from growth_api.app import llm
    answers = [{"narration": "too short", "sections": []},
               {"narration": "", "sections": [{"narration": " ".join(["a"] * 300)},
                                              {"narration": " ".join(["b"] * 200)}]}]
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: answers.pop(0))
    row = video.create_project(org_id=1, topic="Fees", pillar="educational",
                               created_by=owner["id"], length="long")
    q("UPDATE video_projects SET artefacts = artefacts || %s::jsonb WHERE id = %s",
      (json.dumps({"research": _research_artefact()}), row["id"]))
    out, _ = video._script(video.Project.load(row["id"]))
    assert len(out["script"]["narration"].split()) == 500 and not answers


def test_length_choice_on_both_forms(owner):
    c = client_for(owner)
    assert 'name=length' in c.get("/admin/video").text
    assert 'name=length' in c.get("/admin/pipeline/create?fmt=video").text
    c.post("/admin/video/new", data={"topic": "Fees", "pillar": "educational",
                                     "length": "standard"}, follow_redirects=False)
    row = one("SELECT artefacts FROM video_projects ORDER BY id DESC LIMIT 1")
    assert row["artefacts"]["length"]["kind"] == "standard"
