"""The full content pipeline: YouTube uploads, Instagram carousels, X communities, manual
platforms, carousel rendering, and the autopilot's carousel and video formats.

No platform and no model is contacted: HTTP, the LLM and the video pipeline's own stages are
faked. What is pinned is the plumbing that would otherwise fail silently -- the wrong slide
order, a Short without #Shorts, a 308 read as a failure, a video filed before it is rendered.
"""
from __future__ import annotations

import io
import json
import os
import urllib.error

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import (autopilot, carousel, llm, publishing, social,  # noqa: E402
                            storage)
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import instagram, manual, meta, rest, x, youtube  # noqa: E402

from tests.test_social_meta import (FakeMeta, approved_target, clean,  # noqa: E402,F401
                                    make_destination, manager, migrated, user)

SAFE = "Backtests lie when fees and slippage are ignored. Model both before trusting a curve."


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    q("TRUNCATE autopilot_runs, autopilot_plans RESTART IDENTITY CASCADE")
    for name in ("YOUTUBE_ENABLED", "AUTOPILOT_ENABLED", "TELEGRAM_PUBLISH_ENABLED"):
        monkeypatch.setenv(name, "true")
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, channel, angle=None, instruction=None:
                        {"title": f"{channel} title", "body": SAFE})


@pytest.fixture
def owner():
    return user("owner@vyomquant.in", "owner")


def asset(kind="image", name="a.png", org_id=1, duration=None):
    return one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes, sha256,
                                           storage_key, duration_s, width, height)
                  VALUES (%s,%s,'generated',%s,%s,10,'x',%s,%s,1080,1920) RETURNING *""",
               (org_id, kind, name, "image/png" if kind == "image" else "video/mp4",
                f"k/{name}-{os.urandom(4).hex()}", duration))


# ---------------------------------------------------------------- registry

def test_every_requested_platform_is_registered():
    social.register()
    for key in ("youtube", "instagram", "linkedin", "telegram", "reddit", "x", "threads",
                "discord", "whatsapp", "tradingview"):
        assert key in social.PROVIDERS, key
        from growth_api.app import media
        assert key in media.PLATFORM_SPECS, key


def test_manual_platforms_can_never_be_published_automatically():
    social.register()
    for key in ("whatsapp", "tradingview"):
        assert key not in publishing.CONNECTORS
        r = social.readiness(key)
        assert not r.ok and r.mode == "manual" and "API" in r.detail


def test_manual_pack_carries_text_and_rules(manager):
    dest = make_destination(manager, platform="tradingview", external="vq", name="VQ ideas")
    target = approved_target(manager, dest, "tradingview", body="An idea about BTC structure.")
    pack = manual.tradingview_pack(target, dest)
    assert pack["body"] == "An idea about BTC structure." and pack["mode"] == "manual"
    assert pack["submit_url"].startswith("https://www.tradingview.com/")
    assert manual.TRADINGVIEW.publish(target, dest)["error"]


# ---------------------------------------------------------------- X communities

def test_x_community_destination():
    assert x.community_of({"destination_type": "group",
                           "external_destination_id": "https://x.com/i/communities/1493446837214187523"}) \
        == "1493446837214187523"
    assert x.community_of({"destination_type": "profile", "external_destination_id": "vq"}) == ""
    assert x.community_of({"destination_type": "group", "external_destination_id": "not-a-number"}) == ""
    assert x.community_of({"metadata": {"community_id": "42"}}) == "42"
    assert x.PROVIDER.many_destinations


# ---------------------------------------------------------------- YouTube

def test_youtube_metadata_for_a_short():
    meta_ = youtube.build_metadata({"title": "Fees <explained>", "body": "a > b",
                                    "options": {"short": True, "synthetic": True,
                                                "tags": ["algo", "algo", "x" * 600]}})
    assert meta_["snippet"]["title"].endswith("#Shorts")
    assert "<" not in meta_["snippet"]["title"] and ">" not in meta_["snippet"]["description"]
    assert meta_["snippet"]["tags"] == ["algo"]
    assert meta_["status"]["containsSyntheticMedia"] is True
    assert meta_["status"]["privacyStatus"] == "public"


def test_youtube_unknown_privacy_falls_back_to_private(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PRIVACY", "everyone")
    assert youtube.build_metadata({"title": "t", "body": ""})["status"]["privacyStatus"] == "private"


def test_youtube_publish_uploads_and_confirms(manager, monkeypatch, tmp_path):
    dest = make_destination(manager, platform="youtube", external="UCabc", name="VQ",
                            secret="refresh-1")
    video = asset("video", "v.mp4", duration=40)
    target = approved_target(manager, dest, "youtube", body="Description")
    q("UPDATE social_content_items SET asset_id = %s WHERE id = %s", (video["id"], target["item_id"]))
    q("UPDATE social_platform_targets SET options = %s WHERE id = %s",
      (json.dumps({"short": True}), target["id"]))
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
    file = tmp_path / "v.mp4"
    file.write_bytes(b"0" * 1000)
    monkeypatch.setattr(storage, "fetch_to", lambda key, dst: file)
    calls = []
    monkeypatch.setattr(rest, "call", lambda url, **kw: (calls.append((url, kw)),
                        rest.Reply(200, {"access_token": "at"}))[1])
    monkeypatch.setattr(youtube, "_start_session",
                        lambda token, md, size, mime: (calls.append(("session", md, size)),
                                                       "https://upload/session")[1])
    monkeypatch.setattr(youtube, "upload_file",
                        lambda s, p, size, mime, token: {"id": "vid123",
                                                         "status": {"privacyStatus": "public"}})
    out = youtube.publish(target, dest)
    assert out["external_post_id"] == "vid123"
    assert out["external_url"] == "https://www.youtube.com/shorts/vid123"
    assert b"refresh_token=refresh-1" in calls[0][1]["data"]
    assert calls[1][2] == 1000 and calls[1][1]["snippet"]["title"].endswith("#Shorts")


def test_youtube_refuses_without_a_video(manager):
    dest = make_destination(manager, platform="youtube", external="UCabc", name="VQ")
    target = approved_target(manager, dest, "youtube", body="Description")
    assert "video" in youtube.publish(target, dest)["error"]


def test_youtube_chunked_upload_resumes_after_308(monkeypatch, tmp_path):
    monkeypatch.setattr(youtube, "CHUNK_BYTES", 4)
    path = tmp_path / "f.bin"
    path.write_bytes(b"abcdefghij")
    sent = []

    def opener(request, timeout=0):
        sent.append((request.get_header("Content-range"), request.data))
        if len(sent) < 3:
            end = request.get_header("Content-range").split()[1].split("/")[0].split("-")[1]
            raise urllib.error.HTTPError(request.full_url, 308, "Resume", {"Range": f"bytes=0-{end}"},
                                         io.BytesIO(b""))

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        return R(b'{"id": "done"}')

    monkeypatch.setattr(youtube._OPENER, "open", opener)
    assert youtube.upload_file("https://s", path, 10, "video/mp4", "t") == {"id": "done"}
    assert [s[0] for s in sent] == ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]
    assert b"".join(s[1] for s in sent) == b"abcdefghij"


def test_youtube_verify_refuses_another_channel(manager, monkeypatch):
    dest = make_destination(manager, platform="youtube", external="UCmine", name="VQ")
    replies = [rest.Reply(200, {"access_token": "at"}),
               rest.Reply(200, {"items": [{"id": "UCother", "snippet": {"title": "x"}}]})]
    monkeypatch.setattr(rest, "call", lambda url, **kw: replies.pop(0))
    v = youtube.verify(dest)
    assert v.status == "needs_permission" and "UCother" in v.detail


# ---------------------------------------------------------------- Instagram carousel

def test_instagram_publishes_several_assets_as_one_carousel(manager, monkeypatch):
    monkeypatch.setenv("INSTAGRAM_ENABLED", "true")
    monkeypatch.setattr(instagram, "STATUS_POLL_SECONDS", 0)
    dest = make_destination(manager, platform="instagram", external="1784", name="ig")
    target = approved_target(manager, dest, "instagram", body="Caption")
    ids = [asset("image", f"s{i}.png")["id"] for i in range(3)]
    q("UPDATE social_content_items SET asset_id = %s WHERE id = %s", (ids[0], target["item_id"]))
    social.set_assets(target["item_id"], 1, ids)
    monkeypatch.setattr(meta, "public_media_url", lambda a, **k: (f"https://cdn/{a['filename']}", ""))
    ready = {"status_code": "FINISHED"}
    fake = FakeMeta({"id": "c1"}, ready, {"id": "c2"}, ready, {"id": "c3"}, ready,
                    {"id": "parent"}, ready, {"id": "media9"}, {"permalink": "https://ig/p/9"})
    monkeypatch.setattr(meta, "request", fake)
    out = instagram.publish(target, dest)
    assert out["external_post_id"] == "media9"
    children = [c for c in fake.calls if c["form"].get("is_carousel_item")]
    assert [c["form"]["image_url"] for c in children] == ["https://cdn/s0.png", "https://cdn/s1.png",
                                                          "https://cdn/s2.png"]
    parent = next(c for c in fake.calls if c["form"].get("media_type") == "CAROUSEL")
    assert parent["form"]["children"] == "c1,c2,c3" and parent["form"]["caption"] == "Caption"


# ---------------------------------------------------------------- carousel rendering

def test_carousel_renders_branded_slides_as_assets():
    ok, why = carousel.available()
    if not ok:
        pytest.skip(why)
    rows = carousel.render([{"heading": "Why backtests lie", "text": ""},
                            {"heading": "Fees", "text": "A long explanation " * 20},
                            {"heading": "Takeaway", "text": "Model costs."}],
                           org_id=1, slug="t")
    # The copy had no closing slide, so the QR call-to-action slide is added as the fourth.
    assert [r["filename"] for r in rows] == ["t-slide-1.png", "t-slide-2.png", "t-slide-3.png",
                                             "t-slide-4.png"]
    assert all(r["kind"] == "image" and r["width"] == 1080 for r in rows)
    from PIL import Image
    path = storage.MEDIA_ROOT / rows[0]["storage_key"]
    if path.exists():
        assert Image.open(path).size == (1080, 1350)


def test_carousel_needs_two_slides():
    if not carousel.available()[0]:
        pytest.skip("no Pillow")
    with pytest.raises(ValueError):
        carousel.render([{"heading": "one"}], org_id=1, slug="t")


# ---------------------------------------------------------------- autopilot formats

def plan(owner, dests, fmt, **kw):
    return one("""INSERT INTO autopilot_plans (org_id, name, enabled, destination_ids, topics,
                                              angles, posts_per_week, auto_approve, created_by,
                                              format)
                  VALUES (1,'p',true,%s,%s,%s,3,%s,%s,%s) RETURNING *""",
               ([d["id"] for d in dests], ["Fees and slippage"], ["educational"],
                kw.get("auto_approve", False), owner["id"], fmt))


def test_format_eligibility():
    assert not autopilot.accepts("instagram", "text")[0]
    assert autopilot.accepts("instagram", "carousel")[0]
    assert autopilot.accepts("youtube", "video")[0]
    assert autopilot.accepts("linkedin", "video")[0]          # through Postiz
    assert not autopilot.accepts("kick", "video")[0]
    assert not autopilot.accepts("devto", "carousel")[0]
    assert autopilot.accepts("whatsapp", "text")[0] and autopilot.accepts("tradingview", "text")[0]


def test_carousel_plan_renders_and_files_one_item_with_ordered_slides(owner, monkeypatch):
    if not carousel.available()[0]:
        pytest.skip("no Pillow")
    ig = make_destination(owner, platform="instagram", external="1784", name="ig")
    tg = make_destination(owner, platform="telegram", external="@vq", name="tg")
    li = make_destination(owner, platform="linkedin", external="urn:li:person:A1", name="li")
    p = plan(owner, [ig, tg, li], "carousel")
    out = autopilot.run_plan(p["id"])
    assert out["status"] == "rendering"
    monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {
        "slides": [{"heading": f"H{i}", "text": "t"} for i in range(5)],
        "caption": "Carousel caption #algo"})
    result = autopilot.autopilot_carousel_job({"payload": {"run_id": out["run_id"]}})
    assert result["slides"] == 6              # five slides + the closing QR slide
    item_assets = social.assets_of(result["item_id"])
    assert [a["filename"].rsplit("-", 1)[-1] for a in item_assets] == \
        [f"{i}.png" for i in range(1, 7)]
    targets = {t["platform"]: t for t in publishing.targets_of(result["item_id"])}
    assert set(targets) == {"instagram", "telegram", "linkedin"}  # LinkedIn via Postiz
    assert targets["instagram"]["body"].startswith("Carousel caption")
    run = one("SELECT * FROM autopilot_runs WHERE id = %s", (out["run_id"],))
    assert run["status"] == "drafted"
    note = one("""SELECT note FROM social_approvals WHERE item_id = %s ORDER BY id LIMIT 1""",
               (result["item_id"],))["note"]
    assert "Not drafted" not in note          # every destination took the carousel


def test_video_plan_files_long_and_short_when_render_finishes(owner):
    yt = make_destination(owner, platform="youtube", external="UCabc", name="yt")
    ig = make_destination(owner, platform="instagram", external="1784", name="ig")
    tg = make_destination(owner, platform="telegram", external="@vq", name="tg")
    p = plan(owner, [yt, ig, tg], "video")
    out = autopilot.run_plan(p["id"])
    assert out["status"] == "rendering" and out["video_project_id"]

    # Not finished yet: the sweep files nothing.
    assert autopilot.sweep_videos() == 0

    main, short, thumb = asset("video", "main.mp4", duration=400), \
        asset("video", "short.mp4", duration=45), asset("image", "thumb.jpg")
    artefacts = {"render": {"main": {"asset_id": main["id"]}, "short": {"asset_id": short["id"]},
                            "thumbnail": {"asset_id": thumb["id"]}},
                 "seo": {"title": "Fees, explained", "description": "Long description",
                         "tags": ["algo trading", "crypto"], "short_title": "Fees #Shorts",
                         "short_text": "Short caption"}}
    q("""UPDATE video_projects SET stage = 'review', status = 'awaiting_review',
                                   artefacts = %s WHERE id = %s""",
      (json.dumps(artefacts), out["video_project_id"]))
    assert autopilot.sweep_videos() == 1
    result = autopilot.autopilot_file_video_job({"payload": {"run_id": out["run_id"]}})

    long_targets = publishing.targets_of(result["item_id"])
    assert [t["platform"] for t in long_targets] == ["youtube"]
    assert long_targets[0]["title"] == "Fees, explained"
    assert long_targets[0]["options"]["thumbnail_asset_id"] == thumb["id"]
    assert one("SELECT asset_id FROM social_content_items WHERE id = %s",
               (result["item_id"],))["asset_id"] == main["id"]

    short_targets = {t["platform"]: t for t in publishing.targets_of(result["short_item_id"])}
    assert set(short_targets) == {"youtube", "instagram", "telegram"}
    assert short_targets["youtube"]["options"]["short"] is True
    assert short_targets["instagram"]["body"].startswith("Short caption")
    assert one("SELECT asset_id FROM social_content_items WHERE id = %s",
               (result["short_item_id"],))["asset_id"] == short["id"]
    assert one("SELECT status FROM autopilot_runs WHERE id = %s", (out["run_id"],))["status"] \
        == "drafted"
    # Filed once: a second sweep finds nothing.
    assert autopilot.sweep_videos() == 0


def test_a_cancelled_video_fails_the_run(owner):
    yt = make_destination(owner, platform="youtube", external="UCabc", name="yt")
    p = plan(owner, [yt], "video")
    out = autopilot.run_plan(p["id"])
    q("UPDATE video_projects SET status = 'cancelled' WHERE id = %s", (out["video_project_id"],))
    autopilot.sweep_videos()
    autopilot.autopilot_file_video_job({"payload": {"run_id": out["run_id"]}})
    assert one("SELECT status FROM autopilot_runs WHERE id = %s", (out["run_id"],))["status"] \
        == "failed"


def test_auto_approved_manual_destinations_are_not_scheduled(owner):
    wa = make_destination(owner, platform="whatsapp", external="https://whatsapp.com/channel/x",
                          name="wa")
    tg = make_destination(owner, platform="telegram", external="@vq", name="tg")
    p = plan(owner, [wa, tg], "text", auto_approve=True)
    out = autopilot.run_plan(p["id"])
    statuses = {t["platform"]: t["status"] for t in publishing.targets_of(out["item_id"])}
    assert statuses == {"whatsapp": "approved", "telegram": "scheduled"}
