"""Watch, then decide: the video player, the "Review this post" page, and the change/reject loop.

Decisions go through `publishing` unchanged; these tests pin that the screen reaches it, that
media plays inline with seeking, and that asking for a new version withdraws the old cut.
"""
from __future__ import annotations

import json

import pytest

# The test settings (API key and friends) are set by these imports; the app must come after.
from tests.test_all_formats import (SAFE, asset, client_for, fakes, owner,  # noqa: F401,I001
                                    plan_row)
from tests.test_social_meta import clean, make_destination, migrated, user  # noqa: F401

from growth_api.app import autopilot, publishing, reviewui, social, storage, video  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402


@pytest.fixture
def files(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
    (tmp_path / "k").mkdir()
    return tmp_path


def _video_asset(files, name, width, height, seconds=42.0):
    a = asset("video", name)
    q("""UPDATE media_assets SET width = %s, height = %s, duration_s = %s, bytes = 2048
          WHERE id = %s""", (width, height, seconds, a["id"]))
    (files / a["storage_key"]).write_bytes(b"0123456789" * 200)
    return one("SELECT * FROM media_assets WHERE id = %s", (a["id"],))


def _finished_project(owner, files, *, filed=True):
    main = _video_asset(files, "main.mp4", 1920, 1080, 312)
    short = _video_asset(files, "short.mp4", 1080, 1920, 52)
    thumb = asset("image", "thumb.jpg")
    (files / thumb["storage_key"]).write_bytes(b"jpg")
    tg = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    p = plan_row(owner, "video", [tg["id"]])
    project = one("""INSERT INTO video_projects (org_id, title, topic, pillar, stage, status,
                                                 created_by, main_asset_id, short_asset_ids,
                                                 artefacts)
                     VALUES (1,'Fees','Fees','educational','review','awaiting_review',%s,%s,%s,%s)
                     RETURNING *""",
                  (owner["id"], main["id"], [short["id"]], json.dumps({
                      "script": {"narration": SAFE * 3},
                      "render": {"main": {"asset_id": main["id"]},
                                 "short": {"asset_id": short["id"]},
                                 "thumbnail": {"asset_id": thumb["id"]}},
                      "seo": {"title": "Fees explained", "description": SAFE,
                              "short_text": SAFE, "tags": ["fees"]}})))
    run = one("""INSERT INTO autopilot_runs (org_id, plan_id, topic, angle, status, detail,
                                             video_project_id)
                 VALUES (1,%s,'Fees','educational','rendering','',%s) RETURNING *""",
              (p["id"], project["id"]))
    out = autopilot.autopilot_file_video_job({"payload": {"run_id": run["id"]}}) if filed \
        else {}
    # The worker's per-platform renditions, then the attach step that opens review.
    for item_id in [i for i in (out.get("item_id"), out.get("short_item_id")) if i]:
        item = publishing.get_item(item_id, 1)
        for t in publishing.targets_of(item_id):
            q("""INSERT INTO media_variants (org_id, asset_id, platform, purpose, status, note,
                                             storage_key)
                 VALUES (1,%s,%s,'primary','ready','',%s) ON CONFLICT DO NOTHING""",
              (item["asset_id"], t["platform"], f"k/v-{t['platform']}"))
        publishing.attach_variants(item_id, 1)
    return project, out, short, thumb


def test_media_plays_inline_and_seeks(owner, files):
    v = _video_asset(files, "clip.mp4", 1080, 1920)
    c = client_for(owner)
    r = c.get(f"/admin/media/{v['id']}/stream")
    assert r.status_code == 200 and r.headers["content-type"].startswith("video/")
    assert r.headers["content-disposition"] == "inline"
    part = c.get(f"/admin/media/{v['id']}/stream", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and len(part.content) == 100
    assert c.get("/admin/media/999999/stream").status_code == 404


def test_review_page_shows_the_video_and_approves_through_publishing(owner, files):
    project, out, short, thumb = _finished_project(owner, files)
    item_id = out["short_item_id"]
    c = client_for(owner)
    page = c.get(f"/admin/review/{item_id}").text
    assert f"src='/admin/media/{short['id']}/stream'" in page and "<video controls" in page
    assert f"poster='/admin/media/{thumb['id']}/stream'" in page
    assert "Vertical 9:16" in page and "0:52" in page
    assert "Approve and post" in page and "Make a new version" in page
    assert "Video ready" in page  # the journey strip
    r = c.post(f"/admin/review/{item_id}/approve", follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    assert {t["status"] for t in publishing.targets_of(item_id)} <= {"approved", "scheduled"}
    assert reviewui.journey(one("SELECT * FROM video_projects WHERE id = %s",
                                (project["id"],)))["step"] == 4


def test_review_inbox_lists_videos_with_a_poster_and_opens_the_review_page(owner, files):
    project, out, short, thumb = _finished_project(owner, files)
    page = client_for(owner).get("/admin/pipeline/review").text
    assert f"/admin/review/{out['short_item_id']}" in page
    assert "&#9654; video · 0:52" in page


def test_asking_for_a_new_cut_withdraws_the_old_one_and_rerenders(owner, files):
    project, out, short, thumb = _finished_project(owner, files)
    c = client_for(owner)
    r = c.post(f"/admin/video/{project['id']}/changes",
               data={"kind": "rerender", "note": "darker footage"}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert {t["status"] for t in publishing.targets_of(out["short_item_id"])} == {"cancelled"}
    run = one("SELECT * FROM autopilot_runs WHERE video_project_id = %s", (project["id"],))
    assert run["status"] == "rendering" and run["short_item_id"] is None
    row = one("SELECT stage, status FROM video_projects WHERE id = %s", (project["id"],))
    assert row["stage"] == "broll" and row["status"] == "queued"


def test_a_new_script_goes_back_through_compliance_without_a_second_approval(owner, files):
    project, out, short, thumb = _finished_project(owner, files)
    new_script = " ".join(["Walk-forward testing keeps a strategy honest."] * 6)
    client_for(owner).post(f"/admin/video/{project['id']}/changes",
                           data={"kind": "script", "narration": new_script})
    row = one("SELECT stage, artefacts FROM video_projects WHERE id = %s", (project["id"],))
    assert row["stage"] == "compliance"
    assert row["artefacts"]["script"]["narration"] == new_script
    assert row["artefacts"]["script_approved"] is True
    assert not video.waits_for_script_approval({**row["artefacts"], "approve_script": True})


def test_rejecting_a_video_cancels_everything_filed(owner, files):
    project, out, short, thumb = _finished_project(owner, files)
    client_for(owner).post(f"/admin/video/{project['id']}/reject", data={"note": "off-brand"})
    assert one("SELECT status FROM video_projects WHERE id = %s",
               (project["id"],))["status"] == "cancelled"
    assert {t["status"] for t in publishing.targets_of(out["short_item_id"])} == {"cancelled"}
    assert one("SELECT status FROM autopilot_runs WHERE video_project_id = %s",
               (project["id"],))["status"] == "skipped"


def test_project_page_has_the_players_and_plain_language_status(owner, files):
    project, out, short, thumb = _finished_project(owner, files, filed=False)
    page = client_for(owner).get(f"/admin/video/{project['id']}").text
    assert "Watch the video" in page and "Landscape 16:9" in page and "Vertical 9:16" in page
    assert "goes to YouTube" in page
    assert "rv-steps" in page and "Reject video" in page


def test_journey_labels_each_step():
    base = {"id": 0, "artefacts": {}}
    assert reviewui.journey({**base, "status": "running", "stage": "script"})["step"] == 0
    assert reviewui.journey({**base, "status": "awaiting_script", "stage": "voiceover"})["step"] \
        == 1
    assert reviewui.journey({**base, "status": "running", "stage": "render"})["step"] == 2
    assert reviewui.journey({**base, "status": "cancelled", "stage": "render"})["step"] == -1


def test_a_viewer_can_watch_but_not_decide(owner, files):
    project, out, short, thumb = _finished_project(owner, files)
    viewer = user("review-viewer@vyomquant.in", "viewer")
    page = client_for(viewer).get(f"/admin/review/{out['short_item_id']}").text
    assert "<video controls" in page and "Approve and post" not in page
    assert client_for(viewer).post(f"/admin/video/{project['id']}/reject").status_code == 403
