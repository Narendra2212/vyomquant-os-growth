"""Every format is made for every platform, connected or not.

A connected destination posts automatically; an unconnected platform gets a post-by-hand
destination, so its carousel, short video and long video still go through the compliance gate
and Review, then wait in the manual queue with a download pack. Nothing is ever scheduled to a
post-by-hand destination. The long video takes a pasted script word for word.

The model, the slide renderer and the video worker are faked; everything else is real.
"""
from __future__ import annotations

import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import (auth, autopilot, llm, main, manualpost, media,  # noqa: E402
                            publishing, social, video)
from growth_api.app.db import one, q  # noqa: E402

from tests.test_social_meta import clean, make_destination, migrated, user  # noqa: E402,F401

SAFE = ("Walk-forward testing judges a strategy on data it never saw. It is the most reliable "
        "defence against an overfitted backtest.")


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    q("TRUNCATE autopilot_runs, autopilot_plans, video_projects RESTART IDENTITY CASCADE")
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, channel, angle=None, instruction=None:
                        {"title": f"{channel}: {topic}"[:90], "body": SAFE})
    monkeypatch.setattr(autopilot, "pick_topic", lambda plan, i: "Walk-forward testing")


@pytest.fixture
def owner():
    u = user("formats-owner@vyomquant.in", "owner")
    auth.CURRENT_USER.set(u)
    return u


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    c = TestClient(main.app)
    c.cookies.set(auth.SESSION_COOKIE, token)
    return c


def asset(kind="image", name="slide.png"):
    mime = "video/mp4" if kind == "video" else "image/png"
    return one("""INSERT INTO media_assets (org_id, kind, origin, storage_key, filename, mime,
                                             bytes, sha256)
                   VALUES (1,%s,'generated',%s,%s,%s,10, repeat('a', 64)) RETURNING *""",
               (kind, f"k/{name}", name, mime))


def plan_row(owner, fmt, dest_ids, auto=False):
    return one("""INSERT INTO autopilot_plans (org_id, name, enabled, destination_ids, topics,
                                              angles, posts_per_week, auto_approve, created_by,
                                              format, one_off, next_due_at)
                  VALUES (1,'t',true,%s,%s,%s,1,%s,%s,%s,true,now()) RETURNING *""",
               (dest_ids, ["Walk-forward testing"], ["educational"], auto, owner["id"], fmt))


# ------------------------------------------------------------------ post-by-hand destinations

def test_every_format_platform_is_a_known_platform_with_a_posting_page():
    for fmt, platforms in manualpost.FORMAT_PLATFORMS.items():
        for p in platforms:
            assert p in media.PLATFORM_SPECS, (fmt, p)
            assert manualpost.SUBMIT_URLS.get(p), p


def test_manual_destination_is_active_idempotent_and_not_counted_as_connected(owner):
    a = manualpost.ensure_destination(1, "instagram", owner)
    b = manualpost.ensure_destination(1, "instagram", owner)
    assert a["id"] == b["id"] and a["status"] == "active" and a["connection_mode"] == "manual"
    assert not social.destination_block(a)
    assert "instagram" not in manualpost.connected_platforms(1)
    assert "instagram" in manualpost.unconnected(1, "carousel")


def test_a_connected_platform_is_not_offered_for_hand_posting(owner):
    make_destination(owner, platform="telegram", external="@vq", name="VQ")
    assert "telegram" not in manualpost.unconnected(1, "carousel")
    assert manualpost.destinations_for(1, ["telegram", "instagram"], "carousel", owner) == [
        manualpost.ensure_destination(1, "instagram", owner)["id"]]


# ------------------------------------------------------------------ the Create page

@pytest.mark.parametrize("fmt", ["carousel", "video"])
def test_create_page_lists_unconnected_platforms_for_media_formats(owner, fmt):
    make_destination(owner, platform="telegram", external="@vq", name="VQ")
    manualpost.ensure_destination(1, "instagram", owner)  # an earlier hand-post destination
    page = client_for(owner).get(f"/admin/pipeline/create?fmt={fmt}").text
    for p in ("instagram", "tiktok", "x", "threads", "pinterest"):
        assert f'name=hand_platforms value="{p}"' in page, p
    assert 'name=hand_platforms value="linkedin"' in page  # media through Postiz
    assert "Not offered: " in page
    assert 'name=hand_platforms value="telegram"' not in page
    # The hand-post destination is not shown as a connected one.
    assert "(post by hand)" not in page.split("Also make it for")[0]


def _last_run_destinations() -> list[int]:
    """The destinations a Content Studio run will distribute to once its asset exists."""
    from growth_api.app.db import one as _one
    run = _one("SELECT editorial_brief FROM content_runs ORDER BY id DESC LIMIT 1")
    return [int(d) for d in (run["editorial_brief"].get("destination_ids") or [])]


def test_carousel_create_run_includes_hand_platforms(owner, monkeypatch):
    seen = {}
    tg = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    r = client_for(owner).post("/admin/pipeline/create/run", data={
        "format": "carousel", "topic": "walk-forward", "angle": "educational",
        "destination_ids": str(tg["id"]), "hand_platforms": ["instagram", "tiktok"]},
        follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    seen["destination_ids"] = _last_run_destinations()
    platforms = {social.destination(i, 1)["platform"] for i in seen["destination_ids"]}
    assert platforms == {"telegram", "instagram", "tiktok"}


def test_video_create_run_works_with_only_unconnected_platforms(owner, monkeypatch):
    r = client_for(owner).post("/admin/pipeline/create/run", data={
        "format": "video", "topic": "", "angle": "educational",
        "hand_platforms": ["youtube", "instagram", "tiktok"]}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    assert len(_last_run_destinations()) == 3


# ------------------------------------------------------------------ carousel end to end

def test_carousel_is_filed_for_connected_and_hand_platforms_and_only_connected_is_scheduled(
        owner, monkeypatch):
    from growth_api.app import carousel
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    social.register()
    slides = [asset(name=f"s{i}.png") for i in range(3)]
    monkeypatch.setattr(autopilot, "carousel_copy", lambda topic, angle: {
        "slides": [{"heading": "h", "text": "t"}] * 3, "caption": SAFE})
    monkeypatch.setattr(carousel, "render", lambda slides_, **kw: slides)

    tg = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    hand = manualpost.destinations_for(1, ["instagram", "tiktok", "x", "linkedin"], "carousel",
                                       owner)
    assert len(hand) == 4  # LinkedIn takes images through Postiz
    p = plan_row(owner, "carousel", [tg["id"], *hand], auto=True)
    out = autopilot.run_plan(p["id"])
    assert out["status"] == "rendering"
    res = autopilot.autopilot_carousel_job({"payload": {"run_id": out["run_id"]},
                                            "attempts": 1})
    item_id = res["item_id"]
    targets = {t["platform"]: t for t in publishing.targets_of(item_id)}
    assert set(targets) == {"telegram", "instagram", "tiktok", "x", "linkedin"}
    assert [a["id"] for a in social.assets_of(item_id)] == [s["id"] for s in slides]

    # While waiting, Review shows the slides themselves, not only the caption.
    review = client_for(owner).get("/admin/pipeline/review").text
    assert "carousel · 3 slides" in review
    for s in slides:
        assert f"/admin/media/{s['id']}/stream" in review

    # The worker builds each platform's rendition; then the owner's pre-authorised release runs.
    for platform in targets:
        q("""INSERT INTO media_variants (org_id, asset_id, platform, purpose, status, note,
                                         storage_key)
             VALUES (1,%s,%s,'primary','ready','',%s)""",
          (slides[0]["id"], platform, f"k-{platform}"))
    publishing.attach_variants(item_id, 1)
    status, detail = autopilot._auto_release(p, owner, publishing.get_item(item_id, 1), "")
    targets = {t["platform"]: t for t in publishing.targets_of(item_id)}
    assert targets["telegram"]["status"] == "scheduled", detail
    for p_ in ("instagram", "tiktok", "x"):
        assert targets[p_]["status"] == "approved", (p_, detail)  # approved, never scheduled

    # The hand-posted ones are in the manual queue with a pack listing all three slides.
    c = client_for(owner)
    queue = c.get("/admin/social/manual-queue").text
    assert queue.count("/admin/social/export/") >= 3
    pack = c.get(f"/admin/social/export/{targets['instagram']['id']}").text
    assert "Post on Instagram by hand" in pack
    assert pack.count("/download") == 3 and SAFE in pack

    # The slides page shows the images, not only the caption.
    assert c.get(f"/admin/pipeline/item/{item_id}", follow_redirects=False
                 ).headers["location"] == f"/admin/review/{item_id}"
    page = c.get(f"/admin/review/{item_id}").text
    assert page.count("alt='slide ") == 3 and SAFE in page
    assert page.index(f"/admin/media/{slides[0]['id']}/download") < page.index(
        f"/admin/media/{slides[2]['id']}/download")
    assert f"/admin/review/{item_id}" in c.get("/admin/pipeline/create").text


# ------------------------------------------------------------------ video end to end

def test_finished_video_files_long_cut_to_youtube_and_short_everywhere(owner):
    main_ = asset("video", "main.mp4")
    short = asset("video", "short.mp4")
    hand = manualpost.destinations_for(1, ["youtube", "instagram", "tiktok", "x"],
                                       "video", owner)
    p = plan_row(owner, "video", hand)
    project = one("""INSERT INTO video_projects (org_id, title, topic, pillar, stage, status,
                                                 created_by, artefacts)
                     VALUES (1,'WF','Walk-forward testing','educational','done','ready',%s,%s)
                     RETURNING *""",
                  (owner["id"], __import__("json").dumps({
                      "render": {"main": {"asset_id": main_["id"]},
                                 "short": {"asset_id": short["id"]}},
                      "seo": {"title": "Walk-forward testing explained",
                              "description": SAFE, "short_text": SAFE, "tags": ["backtest"]}})))
    run = one("""INSERT INTO autopilot_runs (org_id, plan_id, topic, angle, status, detail,
                                             video_project_id)
                 VALUES (1,%s,'Walk-forward testing','educational','rendering','',%s)
                 RETURNING *""", (p["id"], project["id"]))
    res = autopilot.autopilot_file_video_job({"payload": {"run_id": run["id"]}})
    long_t = publishing.targets_of(res["item_id"])
    short_t = publishing.targets_of(res["short_item_id"])
    assert [t["platform"] for t in long_t] == ["youtube"]
    assert {t["platform"] for t in short_t} == {"youtube", "instagram", "tiktok", "x"}
    assert social.assets_of(res["item_id"])[0]["id"] == main_["id"]
    assert social.assets_of(res["short_item_id"])[0]["id"] == short["id"]


# ------------------------------------------------------------------ long video, pasted script

SCRIPT = ("Most backtests lie. " + "A strategy tuned on the past learns its noise. " * 20
          + "Walk-forward testing fixes this by judging each window on data it never saw.")


def project_of(row):
    return video.Project.load(row["id"])


def test_pasted_script_is_narrated_word_for_word(owner, monkeypatch):
    monkeypatch.setattr(video, "_queue", lambda *a, **k: None)
    monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: {
        "sections": [{"label": "all", "narration": SCRIPT, "broll": "charts", "overlay": ""}],
        "short_hook": "Most backtests lie. The full breakdown is on the channel."})
    row = video.create_project(org_id=1, topic="", pillar="educational",
                               created_by=owner["id"], script=SCRIPT, direction="calm tone")
    research, _ = video._research(project_of(row))
    assert research["research"]["source"] == "pasted script"
    assert research["research"]["title"] == "Most backtests lie. A strategy tuned on the past " \
                                            "learns its noise. A strategy tuned on the past " \
                                            "learns its noise. A strategy tuned on the past " \
                                            "learns its noise. A strategy tuned on the past "[:120]
    q("UPDATE video_projects SET artefacts = artefacts || %s::jsonb WHERE id = %s",
      (__import__("json").dumps(research), row["id"]))
    script, _ = video._script(project_of(row))
    assert script["script"]["narration"] == SCRIPT.strip()
    assert script["script"]["short_hook"].startswith("Most backtests lie")


def test_pasted_script_survives_a_failed_structuring_call(owner, monkeypatch):
    monkeypatch.setattr(video, "_queue", lambda *a, **k: None)

    def boom(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(llm, "complete_json", boom)
    row = video.create_project(org_id=1, topic="Walk-forward", pillar="educational",
                               created_by=owner["id"], script=SCRIPT)
    script, _ = video._script(project_of(row))
    assert script["script"]["narration"] == SCRIPT.strip()
    assert script["script"]["sections"][0]["narration"] == SCRIPT.strip()


def test_too_short_a_script_is_refused_and_no_script_keeps_the_ai_path(owner, monkeypatch):
    monkeypatch.setattr(video, "_queue", lambda *a, **k: None)
    with pytest.raises(ValueError):
        video.create_project(org_id=1, topic="", pillar="educational",
                             created_by=owner["id"], script="too short")
    row = video.create_project(org_id=1, topic="", pillar="educational", created_by=owner["id"])
    assert "user_script" not in (row["artefacts"] or {})


def test_video_page_accepts_a_pasted_script(owner, monkeypatch):
    monkeypatch.setattr(video, "_queue", lambda *a, **k: None)
    c = client_for(owner)
    assert "name=script" in c.get("/admin/video").text
    r = c.post("/admin/video/new", data={"topic": "", "pillar": "educational",
                                          "script": SCRIPT, "direction": "calm"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/video/")
    row = one("SELECT artefacts FROM video_projects ORDER BY id DESC LIMIT 1")
    assert row["artefacts"]["user_script"] == SCRIPT.strip()
    assert row["artefacts"]["direction"] == "calm"


def test_health_checks_never_disable_a_post_by_hand_destination(owner):
    """The account check runs on every destination; one posted by hand has no login to check,
    and checking it anyway disabled it, which dropped the platform from carousels and videos."""
    from growth_api.app.social import sweeps

    ids = manualpost.destinations_for(1, ["tiktok", "x"], "carousel", owner)
    q("DELETE FROM jobs WHERE kind = 'social_account_health_check'")
    sweeps.sweep_health()
    queued = {r["payload"]["destination_id"] for r in q(
        "SELECT payload FROM jobs WHERE kind = 'social_account_health_check'")}
    assert not queued & set(ids)
    for i in ids:  # even a check that was queued anyway leaves it active
        sweeps.health_check_job({"payload": {"destination_id": i}})
        assert social.destination(i, 1)["status"] == "active"


def test_a_filed_carousel_gets_its_renditions_planned_and_rechecked(owner, monkeypatch):
    """Autopilot files a carousel with its slides; nothing used to ask the worker for each
    platform's rendition, so the targets waited in `processing` forever."""
    from growth_api.app import carousel, jobs

    slides = [asset(name=f"p{i}.png") for i in range(2)]
    q("""UPDATE media_assets SET width = 1080, height = 1350,
                probe = '{"width": 1080, "height": 1350}'::jsonb WHERE id = ANY(%s)""",
      ([s["id"] for s in slides],))
    monkeypatch.setattr(autopilot, "carousel_copy", lambda topic, angle: {
        "slides": [{"heading": "h", "text": "t"}] * 2, "caption": SAFE})
    monkeypatch.setattr(carousel, "render", lambda slides_, **kw: slides)
    tg = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    hand = manualpost.destinations_for(1, ["instagram"], "carousel", owner)
    p = plan_row(owner, "carousel", [tg["id"], *hand])
    out = autopilot.run_plan(p["id"])
    item_id = autopilot.autopilot_carousel_job(
        {"payload": {"run_id": out["run_id"]}, "attempts": 1})["item_id"]
    assert {t["status"] for t in publishing.targets_of(item_id)} == {"processing"}

    q("DELETE FROM jobs WHERE kind IN ('publish_attach_variants', 'media_build_variant')")
    assert media.sweep_unplanned() == 1
    planned = {r["platform"] for r in q(
        "SELECT platform FROM media_variants WHERE asset_id = %s AND purpose = 'primary'",
        (slides[0]["id"],))}
    assert planned == {"telegram", "instagram"}
    assert one("SELECT 1 AS x FROM jobs WHERE kind = 'publish_attach_variants' "
               "AND payload->>'item_id' = %s", (str(item_id),))
    assert media.sweep_unplanned() == 0  # planned once, not on every pass
    assert ("media", "sweep_unplanned") in jobs._SWEEPS
