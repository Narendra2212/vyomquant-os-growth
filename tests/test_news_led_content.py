"""News-led content: hook -> news -> transition -> VyomQuant advertisement -> CTA, verified.

Covers what docs/crypto-news/MASTER_CONTENT_SYSTEM_AUDIT.md found broken and what the fix must
prove on real artefacts:

* routing: a video uses the evidence-aware video path whether or not destinations are chosen;
  a carousel is produced with no destination at all; text without a destination still drafts;
* the creative brief: built from the evidence only, validated, no hype, no "breaking" framing
  for an unverified story;
* text: news first, attribution, then exactly one promotion, after compliance;
* carousel: the fixed sequence, real PNGs rendered and opened (size, not blank, brand marks
  drawn, QR code decoded), a manifest, the brand check against the images;
* video: the approved segment placed after the news, its own `vyomquant_ad` scene, an
  advertisement scene that cannot be deleted or edited away, validation that fails when any
  required piece is missing -- and one real render whose final file is inspected.

No routine test calls a model, a voice provider or a feed. The real-render tests use the actual
HyperFrames renderer, FFmpeg and OpenCV and are skipped only where those are not installed.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("GROWTH_API_KEY", "test-api-key")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password-123")
os.environ.setdefault("ADMIN_USER", "owner@vyomquant.in")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("SMTP_FROM", "noreply@vyomquant.in")

from growth_api.app import (auth, brand_promotion as bp, carousel, compliance,  # noqa: E402
                            content_orchestrator as orch, hyperframes, llm, main, media_verify,
                            migrate, qr, storage, storyboard, video)
from growth_api.app.crypto_news import creative_brief  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_TAG = secrets.token_hex(4)
FFMPEG = shutil.which("ffmpeg") is not None
HYPERFRAMES = hyperframes.available()[0]
try:
    import cv2  # noqa: F401
    OPENCV = True
except ImportError:  # pragma: no cover
    OPENCV = False

NEWS = ("A major exchange paused withdrawals for six hours on Tuesday after a wallet upgrade "
        "failed, according to CoinDesk and The Block. Trading stayed open, but spreads widened "
        "on several pairs while transfers were frozen. The exchange said all funds are safe and "
        "that withdrawals have resumed.")


# ------------------------------------------------------------------ fixtures

@pytest.fixture(scope="module")
def world():
    migrate.run()
    org = one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING id",
              (f"News-led {_TAG}", f"news-led-{_TAG}"))["id"]
    admin = one("""INSERT INTO users (email, name, role, active, org_id)
                   VALUES (%s,'Admin','admin',true,%s) RETURNING id, email, name, role, org_id""",
                (f"admin-{_TAG}@x.test", org))
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash, user_id, expires_at) "
      "VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), admin["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    yield {"org": org, "admin": admin, "client": client}
    # Leave nothing that references the organisation: other suites delete organisations.
    from tests._news_cleanup import purge
    purge([org])


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    """Model output for the news story; never a live call."""
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, channel, angle=None, instruction=None:
                        {"title": f"{channel}: exchange pause",
                         "body": NEWS + " Not investment advice."})

    def complete_json(prompt, **kw):
        if "carousel" in prompt:
            return {"slides": [
                {"kind": "cover", "kicker": "In the news",
                 "heading": "An exchange paused withdrawals", "text": "What happened, briefly"},
                {"kind": "point", "heading": "What happened",
                 "text": "Withdrawals paused for six hours after a failed wallet upgrade."},
                {"kind": "list", "heading": "What changed",
                 "items": ["Transfers frozen", "Trading stayed open", "Spreads widened"]},
                {"kind": "point", "heading": "Try VyomQuant now",       # a stray brand slide
                 "text": "VyomQuant is great."},
                {"kind": "cta", "heading": "Go now", "text": "Model-written CTA"}],
                "caption": "An exchange paused withdrawals for six hours."}
        return {"title": "Exchange pause", "body": NEWS + " Not investment advice."}

    monkeypatch.setattr(llm, "complete_json", complete_json)


def make_story(org: int, *, verification: str = "verified", label: str = "trending",
               category: str = "Exchanges") -> int:
    sid = one("""INSERT INTO crypto_news_stories
                   (org_id, primary_title, summary, category, verification_status, status,
                    trend_score, relevance_score, asset_symbols, independent_source_count,
                    trend_label, event_type, supporting_claims)
                 VALUES (%s,%s,%s,%s,%s,'active',81,77,'{BTC,ETH}',2,%s,'exchange_event',
                         %s) RETURNING id""",
              (org, f"Exchange pauses withdrawals after wallet upgrade {_TAG}", NEWS, category,
               verification, label, json.dumps(["Withdrawals were paused for six hours."])))["id"]
    # Two independent reports behind the story, as ingestion would have linked them.
    for publisher, url in (("CoinDesk", "https://www.coindesk.com/markets/exchange-pause"),
                           ("The Block", "https://www.theblock.co/post/exchange-pause")):
        slug = f"{publisher.lower().replace(' ', '-')}-{_TAG}-{sid}"
        src = one("""INSERT INTO crypto_news_sources (org_id, name, slug, feed_url, publisher)
                     VALUES (%s,%s,%s,%s,%s) RETURNING id""",
                  (org, publisher, slug, f"https://feeds.example/{slug}", publisher))["id"]
        item = one("""INSERT INTO crypto_news_items (org_id, source_id, title, canonical_url,
                                                    content_hash, normalized_title, published_at)
                      VALUES (%s,%s,%s,%s,%s,%s, now() - interval '3 hours') RETURNING id""",
                   (org, src, "Exchange pauses withdrawals", f"{url}?{_TAG}{sid}",
                    f"h-{slug}", "exchange pauses withdrawals"))["id"]
        q("""INSERT INTO crypto_news_story_items (org_id, story_id, item_id, publisher_relationship)
             VALUES (%s,%s,%s,'independent')""", (org, sid, item))
    return sid


def evidence(**over) -> dict:
    ev = {"story_id": "7", "headline": "Exchange pauses withdrawals after wallet upgrade",
          "summary": NEWS, "category": "Exchanges", "assets": ["BTC"],
          "verification_status": "verified",
          "sources": [{"publisher": "CoinDesk", "url": "https://www.coindesk.com/x",
                       "published_at": "2026-12-21T10:00:00", "relationship": "independent"},
                      {"publisher": "The Block", "url": "https://www.theblock.co/y",
                       "published_at": "2026-12-21T11:00:00", "relationship": "independent"}],
          "verified_facts": ["Withdrawals were paused for six hours."],
          "unverified_claims": [], "disputed_claims": [],
          "market_relevance": "Trending 81/100", "educational_angle": "Explain execution."}
    ev.update(over)
    return ev


# ------------------------------------------------------------------ creative brief

class TestCreativeBrief:
    def test_the_brief_follows_the_fixed_sequence_and_validates(self):
        brief = creative_brief.build(evidence(), category="Exchanges",
                                     event_type="exchange_event", trend_label="trending")
        assert brief["sequence"] == ["hook", "news", "transition", "vyomquant_ad", "cta"]
        assert creative_brief.validate(brief) == []
        assert "Exchange pauses withdrawals" in brief["hook"]["text"]
        assert "VyomQuant" not in brief["hook"]["text"]          # the hook is the story
        assert brief["news"]["attribution"] == "Reported by CoinDesk, The Block"
        assert "algorithmic crypto trading platform" in brief["advert"]["video_narration"]
        assert bp.approved_destination(brief["cta"]["url"])

    def test_an_unverified_story_is_never_framed_as_breaking(self):
        brief = creative_brief.build(evidence(verification_status="unverified"),
                                     trend_label="breaking")
        styles = {c["style"] for c in brief["hook_candidates"]}
        assert "breaking" not in styles
        assert "reported" in brief["news"]["caveat"].lower()

    def test_hype_never_reaches_a_hook(self):
        hooks = creative_brief.hook_candidates(
            evidence(headline="BTC will skyrocket, guaranteed 100x"), trend_label="hot")
        assert all("skyrocket" not in h["text"] for h in hooks)

    def test_a_story_without_a_headline_cannot_be_briefed(self):
        with pytest.raises(creative_brief.BriefError):
            creative_brief.build(evidence(headline=""))

    def test_a_brief_whose_advert_lost_the_brand_fails_validation(self):
        brief = creative_brief.build(evidence())
        brief["advert"]["video_narration"] = "Test your rules first."
        assert "the advertisement does not name the brand" in creative_brief.validate(brief)


# ------------------------------------------------------------------ routing

class TestRouting:
    def test_a_video_takes_the_same_evidence_path_with_or_without_destinations(self, world,
                                                                               monkeypatch):
        """Destinations used to divert a video into the text autopilot path, losing the
        evidence and the advertisement. Both requests must now produce the same project."""
        made = []
        real = video.create_project

        def spy(**kw):
            made.append(kw)
            return real(**kw)

        monkeypatch.setattr(video, "create_project", spy)
        from growth_api.app import social
        dest = {"id": 990000 + world["org"], "platform": "youtube", "status": "active",
                "destination_name": f"Channel {_TAG}"}
        monkeypatch.setattr(social, "list_destinations",
                            lambda org_id: [dest] if org_id == world["org"] else [])
        sid = make_story(world["org"])
        with_dest = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                            source_type="crypto_news", source_id=sid,
                                            formats=["video"], destination_ids=[dest["id"]])
        without = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                          source_type="crypto_news", source_id=sid,
                                          formats=["video"])
        assert len(made) == 2
        for detail in (with_dest, without):
            out = detail["outputs"][0]
            assert out["generated_asset_type"] == "video_project", out
            art = one("SELECT artefacts, content_run_id FROM video_projects WHERE id = %s",
                      (out["generated_asset_id"],))
            assert art["content_run_id"] == detail["run"]["id"]
            assert art["artefacts"]["crypto_news"]["story_id"] == str(sid)
            assert art["artefacts"]["brand_promotion"]["segment"]
            assert art["artefacts"]["creative_brief"]["sequence"][3] == "vyomquant_ad"
            assert "NEWS-LED STRUCTURE" in art["artefacts"]["direction"]
            assert "CRYPTO NEWS EVIDENCE PACKAGE" in art["artefacts"]["direction"]
        a = one("SELECT artefacts FROM video_projects WHERE id = %s",
                (with_dest["outputs"][0]["generated_asset_id"],))["artefacts"]
        b = one("SELECT artefacts FROM video_projects WHERE id = %s",
                (without["outputs"][0]["generated_asset_id"],))["artefacts"]
        assert a["brand_promotion"] == b["brand_promotion"]
        assert a["crypto_news"] == b["crypto_news"]

    def test_a_carousel_is_planned_without_any_destination(self):
        slots = orch._plan_slots(["carousel"], [], [])
        assert slots == [{"format": "carousel", "channel": "", "destination_id": None}]

    def test_carousel_outputs_queue_on_the_heavy_worker_kind(self, world, monkeypatch):
        from growth_api.app import jobs
        assert "content_output_carousel" in jobs.HEAVY_KINDS
        assert "content_output_carousel" in jobs.HANDLERS
        sid = make_story(world["org"])
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="crypto_news", source_id=sid,
                                         formats=["carousel"])
        out = detail["outputs"][0]
        job = one("SELECT kind FROM jobs WHERE id = %s", (out["job_id"],))
        assert job["kind"] == "content_output_carousel" and out["status"] == "pending"


# ------------------------------------------------------------------ text

class TestText:
    @pytest.mark.parametrize("channel", ["x", "linkedin", "telegram"])
    def test_news_leads_attribution_follows_and_the_promotion_comes_last(self, world, channel):
        sid = make_story(world["org"])
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="crypto_news", source_id=sid,
                                         formats=["text"], channels=[channel])
        out = detail["outputs"][0]
        orch.content_output_generate_job({"payload": {"output_id": out["id"]}})
        row = one("SELECT * FROM content_run_outputs WHERE id = %s", (out["id"],))
        assert row["status"] == "needs_review", row["error_message"]
        body = one("SELECT body FROM drafts WHERE id = %s", (row["generated_asset_id"],))["body"]
        first = body.split(".")[0]
        assert "VyomQuant" not in first                      # the hook is the news
        assert body.index("exchange") < body.lower().index("vyomquant")
        assert bp.site_label() in body
        assert compliance.ASCI_SHORT.split(" and")[0] in body or \
            compliance.ASCI_FULL.split(" and")[0] in body
        assert row["brand_check"]["ok"] is True

    def test_a_passing_brand_check_clears_an_earlier_brand_message(self, world):
        """Seen in production: a video that passed kept 'Brand promotion incomplete: the video
        has not reached its review stage yet' in its detail column."""
        sid = make_story(world["org"])
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="crypto_news", source_id=sid,
                                         formats=["article"])
        oid = detail["outputs"][0]["id"]
        orch._record_brand(oid, bp.BrandCheck(ok=False, missing=("not yet",)), None)
        assert "not yet" in one("SELECT error_message FROM content_run_outputs WHERE id = %s",
                                (oid,))["error_message"]
        orch._record_brand(oid, bp.BrandCheck(ok=True), None)
        assert one("SELECT error_message FROM content_run_outputs WHERE id = %s",
                   (oid,))["error_message"] is None

    def test_the_article_has_a_promotion_section_after_the_reporting(self, world):
        sid = make_story(world["org"])
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="crypto_news", source_id=sid,
                                         formats=["article"])
        out = detail["outputs"][0]
        orch.content_output_generate_job({"payload": {"output_id": out["id"]}})
        row = one("SELECT * FROM content_run_outputs WHERE id = %s", (out["id"],))
        body = one("SELECT body FROM drafts WHERE id = %s", (row["generated_asset_id"],))["body"]
        assert body.index("withdrawals") < body.index("## Where VyomQuant fits")
        assert row["status"] == "needs_review"

    def test_news_first_moves_a_brand_opening_out_of_the_hook(self):
        brief = creative_brief.build(evidence())
        text = orch.news_first("VyomQuant is great. " + NEWS, brief)
        assert not text.startswith("VyomQuant")


# ------------------------------------------------------------------ carousel

class TestCarouselStructure:
    def test_the_slides_are_reshaped_into_hook_news_source_ad_cta(self):
        brief = creative_brief.build(evidence(), category="Exchanges")
        model = [{"kind": "point", "heading": "VyomQuant rocks", "text": "VyomQuant is great"},
                 {"kind": "point", "heading": "What happened", "text": "A pause."},
                 {"kind": "cta", "heading": "Go", "text": "Now"}]
        slides = creative_brief.enforce_carousel(model, brief)
        assert [s["role"] for s in slides] == ["hook", "news", "source", "vyomquant_ad", "cta"]
        assert slides[2]["items"] == ["CoinDesk", "The Block"]
        # The source slide speaks to the reader, never repeats the writers' instruction.
        assert "say what is reported" not in slides[2]["text"]
        assert "algorithmic crypto trading platform" in slides[3]["text"]
        assert all("rocks" not in json.dumps(s) for s in slides)
        assert creative_brief.carousel_order_problems(slides) == []
        check = bp.validate_carousel(slides)
        assert check.ok, check.reason

    def test_an_advert_before_the_news_is_refused(self):
        brief = creative_brief.build(evidence())
        slides = creative_brief.enforce_carousel([], brief)
        ad = slides.pop(3)
        slides.insert(1, ad)
        assert "the advertisement comes before the news explanation" in \
            creative_brief.carousel_order_problems(slides)
        assert not bp.validate_carousel(slides).ok

    def test_a_failed_image_check_fails_the_carousel_whatever_the_copy_says(self):
        brief = creative_brief.build(evidence())
        slides = creative_brief.enforce_carousel([], brief)
        rendered = [{"index": i + 1, "ok": True} for i in range(len(slides))]
        rendered[-1] = {"index": len(slides), "ok": False,
                        "detail": "the closing slide's QR code cannot be read"}
        check = bp.validate_carousel(slides, rendered=rendered)
        assert not check.ok and "QR code" in check.reason


class TestMediaVerify:
    def test_a_qr_code_is_read_back_exactly(self, tmp_path):
        if not (qr.available() and OPENCV):
            pytest.skip("needs segno and opencv")
        url = qr.tracked_url("carousel", "c-test")
        qr.image(url, 330).save(tmp_path / "q.png")
        assert media_verify.decode_qr(tmp_path / "q.png") == url

    def test_a_blank_slide_and_a_missing_mark_are_found(self, tmp_path):
        from PIL import Image
        Image.new("RGB", (1080, 1350), "#0a1628").save(tmp_path / "blank.png")
        out = media_verify.verify_slide(tmp_path / "blank.png", 1, renderer="html",
                                        size=(1080, 1350))
        assert not out["ok"] and "blank" in out["detail"] and "brand mark" in out["detail"]

    def test_content_running_into_the_brand_mark_is_caught(self, tmp_path):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (1080, 1350), "#0a1628")
        draw = ImageDraw.Draw(img)
        draw.rectangle((90, 1240, 400, 1280), fill="#ffffff")          # a "handle"
        for x in range(90, 540, 8):                                     # a pill over the brand
            draw.rectangle((x, 60, x + 5, 116), fill="#1e6fd9")
        draw.rectangle((200, 400, 900, 900), fill="#334455")
        img.save(tmp_path / "overlap.png")
        out = media_verify.verify_slide(tmp_path / "overlap.png", 1, renderer="html",
                                        size=(1080, 1350))
        assert not out["ok"] and "overlaps the brand mark" in out["detail"]

    def test_a_corrupt_png_does_not_decode(self, tmp_path):
        (tmp_path / "bad.png").write_bytes(b"\x89PNG\r\n\x1a\nnot really")
        out = media_verify.verify_slide(tmp_path / "bad.png", 1, renderer="html",
                                        size=(1080, 1350))
        assert not out["ok"] and "does not decode" in out["detail"]

    @pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
    def test_the_ad_window_is_decoded_by_ffmpeg_and_only_that_window(self, tmp_path,
                                                                     monkeypatch):
        """Seen in production: faster-whisper's own decoder failed on the worker's PyAV, and
        the window used `-to` after a seek, so it ran past the advertisement."""
        import sys
        import types
        seen = {}

        class Model:
            def __init__(self, *a, **k):
                pass

            def transcribe(self, audio, **k):
                seen["audio"] = audio
                return [types.SimpleNamespace(text=" VyomQuant is ")], None

        monkeypatch.setitem(sys.modules, "faster_whisper",
                            types.SimpleNamespace(WhisperModel=Model))
        clip = tmp_path / "v.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "sine=f=300:d=30", str(clip)], check=True)
        text = media_verify.transcribe(clip, 20.0, 24.0, tmp_path)
        assert text == "VyomQuant is"
        assert not isinstance(seen["audio"], (str, Path))          # samples, not a file path
        assert abs(len(seen["audio"]) / 16000 - 4.0) < 0.2           # 4 s, not 24 s

    def test_the_spoken_brand_survives_recogniser_spelling(self):
        assert media_verify.spoken_brand("Vyom Quant is an algorithmic", "VyomQuant")
        assert media_verify.spoken_brand("viom quant lets you", "VyomQuant")
        assert not media_verify.spoken_brand("the market moved", "VyomQuant")


@pytest.fixture
def local_media(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
    q("DELETE FROM media_cache")
    return tmp_path


@pytest.mark.skipif(not (HYPERFRAMES and OPENCV), reason="needs HyperFrames and OpenCV")
class TestCarouselRendered:
    def test_a_news_carousel_renders_verifies_and_waits_for_review(self, world, local_media):
        """The whole carousel path with the real renderer: no destination connected."""
        sid = make_story(world["org"])
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="crypto_news", source_id=sid,
                                         formats=["carousel"])
        out = detail["outputs"][0]
        orch.content_output_carousel_job({"payload": {"output_id": out["id"]}})
        row = one("SELECT * FROM content_run_outputs WHERE id = %s", (out["id"],))
        assert row["status"] == "needs_review", row["error_message"]
        assert row["generated_asset_type"] == "carousel"
        manifest = row["asset_manifest"]
        roles = [s["role"] for s in manifest["slides"]]
        assert roles[0] == "hook" and roles[-2:] == ["vyomquant_ad", "cta"]
        assert "source" in roles and "news" in roles
        for slide in manifest["slides"]:
            v = slide["verification"]
            assert v["ok"], v
            assert (v["width"], v["height"]) == (1080, 1350)
            assert v["sha256"] and v["bytes"] > 10_000
        assert manifest["slides"][-1]["verification"]["qr"].startswith(qr.site())
        assert manifest["brand_check"]["ok"]
        assert "CoinDesk" in manifest["caption"] and "VyomQuant" in manifest["caption"]
        # The model's own brand slide and CTA never reached the images.
        for slide in manifest["slides"]:
            asset = one("SELECT probe FROM media_assets WHERE id = %s", (slide["asset_id"],))
            assert asset["probe"]["verification"]["ok"]
        run = one("SELECT status FROM content_runs WHERE id = %s", (detail["run"]["id"],))
        assert run["status"] == "completed"
        keep = os.getenv("NEWS_LED_KEEP")
        if keep:
            for slide in manifest["slides"]:
                shutil.copy(Path(storage.MEDIA_ROOT) / slide["storage_key"],
                            Path(keep) / f"carousel-slide-{slide['position']}.png")
            (Path(keep) / "carousel-manifest.json").write_text(
                json.dumps(manifest, indent=1, default=str))


# ------------------------------------------------------------------ video structure

def _promo() -> dict:
    return bp.video_brief(length_key="standard", category="Exchanges").as_dict()


class TestVideoStructure:
    def test_the_segment_is_split_into_news_transition_ad_and_disclaimer_scenes(self):
        promo = _promo()
        narration = NEWS + " " + promo["segment"] + " " + compliance.ASCI_FULL
        news, parts, tail = storyboard.split_news_led(narration, promo)
        assert news == " ".join(NEWS.split()) and tail == compliance.ASCI_FULL
        texts = storyboard.split_narration(news, words_per_minute=130)
        scenes = storyboard.news_led_scenes(
            [{"narration": t, "template": "cta" if i == len(texts) - 1 else "title",
              "props": {"headline": "h"}} for i, t in enumerate(texts)], parts, tail, promo)
        segs = [s["segment"] for s in scenes]
        assert segs[0] == "hook" and segs[-1] == "disclaimer"
        assert segs.index("vyomquant_ad") > segs.index("transition") > 0
        ad = scenes[segs.index("vyomquant_ad")]
        assert ad["template"] == "promo" and "VyomQuant" in ad["narration"]
        assert ad["props"]["cta"].startswith("Start free at")
        assert all(s["template"] != "cta" for s in scenes)    # the news never ends on a CTA
        assert " ".join(s["narration"] for s in scenes).split() == narration.split()

    def test_an_edited_script_still_gets_its_advertisement_rebuilt(self):
        """If the approved segment was edited away on the script page, the storyboard rebuilds
        the advertisement from the approved wording instead of quietly dropping it."""
        promo = _promo()
        narration = NEWS + " VyomQuant rocks. " + compliance.ASCI_FULL
        news, parts, tail = storyboard.split_news_led(narration, promo)
        assert parts["ad"] == promo["ad_line"] and parts.get("rebuilt")
        assert "VyomQuant" not in news and tail == compliance.ASCI_FULL

    def test_validation_fails_without_an_ad_scene_or_with_it_before_the_news(self):
        art = {"narration_final": NEWS + " " + _promo()["segment"]}
        good = [{"segment": "hook", "narration": "a"}, {"segment": "news", "narration": "b"},
                {"segment": "transition", "narration": "c"},
                {"segment": "vyomquant_ad", "narration": _promo()["ad_line"]},
                {"segment": "disclaimer", "narration": compliance.ASCI_FULL}]
        assert bp.validate_video(art, good).ok
        assert "no dedicated VyomQuant advertisement scene" in \
            bp.validate_video(art, [s for s in good if s["segment"] != "vyomquant_ad"]).reason
        early = [good[0], good[3], good[1], good[2], good[4]]
        assert "after the news" in bp.validate_video(art, early).reason

    def test_a_rendered_video_must_carry_its_verification(self):
        art = {"narration_final": NEWS + " " + _promo()["segment"],
               "render": {"subtitles_text": "VyomQuant is an algorithmic"}}
        scenes = [{"segment": "hook", "narration": "a"}, {"segment": "news", "narration": "b"},
                  {"segment": "vyomquant_ad", "narration": _promo()["ad_line"]}]
        check = bp.validate_video(art, scenes)
        assert not check.ok and "not verified after rendering" in check.reason
        art["render"]["verification"] = {
            "ad_visual": {"ok": True}, "end_card_qr": {"ok": True},
            "disclaimer_seconds": {"ok": True}, "ad_spoken": {"checked": True, "ok": False}}
        assert "not heard" in bp.validate_video(art, scenes).reason
        art["render"]["verification"]["ad_spoken"] = {"checked": False}
        assert bp.validate_video(art, scenes).ok

    def test_the_ad_scene_cannot_be_deleted_or_edited_away(self, world):
        promo = _promo()
        p = one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage, status,
                                               artefacts)
                   VALUES (%s,'t','educational',%s,'review','awaiting_review',%s::jsonb)
                   RETURNING id""",
                (world["org"], world["admin"]["id"],
                 json.dumps({"engine": "storyboard", "brand_promotion": promo})))
        sid = one("""INSERT INTO video_scenes (org_id, project_id, position, narration, template,
                                               props, segment)
                     VALUES (%s,%s,3,%s,'promo','{}'::jsonb,'vyomquant_ad') RETURNING id""",
                  (world["org"], p["id"], promo["ad_line"]))["id"]
        with pytest.raises(ValueError, match="cannot be deleted"):
            storyboard.delete_scene(sid)
        with pytest.raises(ValueError, match="must still name VyomQuant"):
            storyboard.update_scene(sid, narration="A generic closing line.", template="title",
                                    props={"headline": "x"})
        storyboard.update_scene(sid, narration=promo["ad_line"].replace("where you can",
                                                                        "and you can"),
                                template="promo", props={"headline": "Backtest first"})

    def test_a_model_written_transition_or_social_cta_is_not_spoken_twice(self):
        """Seen in production: the model wrote the transition (and 'Follow for more') itself,
        so the film said it twice."""
        from types import SimpleNamespace
        promo = _promo()
        project = SimpleNamespace(artefacts={"brand_promotion": promo})
        out = video._with_brand_line(
            project, NEWS + " " + promo["transition_line"] + " Follow for more market breakdowns.")
        assert out.count(promo["transition_line"]) == 1
        assert "Follow" not in out and out.endswith(promo["segment"])

    def test_the_script_stage_places_the_segment_after_the_news_once(self):
        from types import SimpleNamespace
        promo = _promo()
        project = SimpleNamespace(artefacts={"brand_promotion": promo})
        out = video._with_brand_line(project, "Start free at vyomquant.in. " + NEWS)
        assert out.startswith("A major exchange") and out.endswith(promo["segment"])


# ------------------------------------------------------------------ one real render

def _tone(text, dest, *, voice, rate):
    seconds = max(1.5, len(text.split()) / 2.4)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=f=220:d={seconds:.2f}", str(dest)], check=True)
    return dest


@pytest.mark.skipif(not (FFMPEG and HYPERFRAMES and OPENCV and qr.available()),
                    reason="needs FFmpeg, HyperFrames, OpenCV and segno")
class TestVideoRendered:
    def test_a_news_video_renders_and_its_final_file_shows_the_ad_and_the_qr(
            self, world, local_media, monkeypatch):
        """Storyboard -> voice -> render with the real renderer, then the final file opened:
        the advertisement scene is on screen at its time, the end card's QR code opens the
        platform, the disclaimer card holds five seconds, the captions carry the brand."""
        video.register_voice_provider(video.VoiceProvider(
            name="tone", available=lambda: (True, "ok"), synthesise=_tone))
        monkeypatch.setattr(video, "VOICE_PROVIDER", "tone")
        monkeypatch.delenv("VIDEO_VOICE_PROVIDER", raising=False)
        monkeypatch.setenv("VIDEO_CAPTION_TIMING", "proportional")
        monkeypatch.setenv("VIDEO_MUSIC", "false")
        monkeypatch.setattr(storyboard, "music_bed", lambda *a, **k: None)
        monkeypatch.setattr(storyboard, "ai_footage_ready", lambda: False)
        # No speech recogniser can download a model in the sandbox; production checks it.
        monkeypatch.setattr(media_verify, "transcribe", lambda *a, **k: None)
        monkeypatch.setattr(llm, "complete_json", lambda prompt, **kw: {"scenes": []})

        promo = _promo()
        narration = NEWS + " " + promo["segment"] + " " + compliance.ASCI_FULL
        p = one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage, status,
                                               artefacts)
                   VALUES (%s,'Exchange pause','educational',%s,'storyboard','queued',%s::jsonb)
                   RETURNING *""",
                (world["org"], world["admin"]["id"],
                 json.dumps({"engine": "storyboard", "narration_final": narration,
                             "length": {"kind": "short", "seconds": 60},
                             "brand_promotion": promo})))
        for stage, fn in (("storyboard", video._storyboard), ("voiceover", video._voiceover),
                          ("broll", video._broll), ("render", video._render)):
            video._run_stage(stage, {"payload": {"project_id": p["id"]}}, fn)
        row = one("SELECT artefacts, status, last_error FROM video_projects WHERE id = %s",
                  (p["id"],))
        render = row["artefacts"].get("render") or {}
        assert render, row["last_error"]
        v = render["verification"]
        assert v["ad_visual"]["ok"], v
        assert v["end_card_qr"]["ok"], v
        assert v["disclaimer_seconds"]["ok"], v
        assert "VyomQuant" in render["subtitles_text"]
        assert render["qc"]["passed"]
        scenes = storyboard.scenes_of(p["id"])
        check = bp.validate_video(row["artefacts"], scenes)
        assert "narration" in check.found and "advertisement scene after the news" in check.found
        # Keep the evidence for the verification report when asked to.
        keep = os.getenv("NEWS_LED_KEEP")
        if keep:
            asset = one("SELECT storage_key FROM media_assets WHERE id = %s",
                        (render["main"]["asset_id"],))
            shutil.copy(storage.local_path(asset["storage_key"])
                        if hasattr(storage, "local_path")
                        else Path(storage.MEDIA_ROOT) / asset["storage_key"],
                        Path(keep) / "news-led-sample.mp4")
            (Path(keep) / "news-led-sample.json").write_text(json.dumps(
                {"verification": v, "qc": render["qc"], "scenes": [
                    {"position": s["position"], "segment": s["segment"],
                     "template": s["template"], "narration": s["narration"]}
                    for s in scenes]}, indent=1, default=str))


# ------------------------------------------------------------------ news page -> carousel/video

class TestNewsPageFlow:
    """From a Crypto News story straight to a video or a carousel, through the real routes.

    Before this the news pages only linked to Content Studio, and the Carousel and Video cards
    there dropped the story, so only text ever came out of a news story."""

    def test_every_story_offers_video_carousel_and_posts(self, world):
        sid = make_story(world["org"])
        for page in (world["client"].get("/admin/crypto-news").text,
                     world["client"].get(f"/admin/crypto-news/stories/{sid}").text):
            assert f"/admin/crypto-news/stories/{sid}/create-video" in page
            assert 'name=format value=carousel' in page
            assert "Make video" in page and "Make carousel" in page

    def test_make_carousel_queues_on_the_worker_and_opens_the_run(self, world, monkeypatch):
        sid = make_story(world["org"])
        rendered = []
        monkeypatch.setattr(carousel, "render", lambda *a, **k: rendered.append(1) or [])
        r = world["client"].post(f"/admin/crypto-news/stories/{sid}/create-content",
                                 data={"format": "carousel"}, follow_redirects=False)
        assert r.status_code == 303, r.text
        loc = r.headers["location"]
        assert loc.startswith("/admin/pipeline/create?fmt=carousel&source_type=crypto_news")
        assert f"source_id={sid}" in loc and "error" not in loc
        assert not rendered                                    # never in the web request
        run = one("""SELECT r.id, r.source_id FROM content_runs r
                      WHERE r.org_id = %s ORDER BY r.id DESC LIMIT 1""", (world["org"],))
        assert run["source_id"] == sid
        outs = q("SELECT format, channel, status, job_id FROM content_run_outputs "
                 "WHERE run_id = %s", (run["id"],))
        assert [(o["format"], o["status"]) for o in outs] == [("carousel", "pending")]
        assert one("SELECT kind FROM jobs WHERE id = %s",
                   (outs[0]["job_id"],))["kind"] == "content_output_carousel"

    def test_make_video_starts_a_news_led_project(self, world):
        sid = make_story(world["org"])
        r = world["client"].post(f"/admin/crypto-news/stories/{sid}/create-video",
                                 data={"length": "short"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/admin/video/"), \
            r.headers.get("location")
        pid = int(r.headers["location"].rsplit("/", 1)[-1])
        art = one("SELECT artefacts FROM video_projects WHERE id = %s", (pid,))["artefacts"]
        assert art["crypto_news"]["story_id"] == str(sid)
        assert art["brand_promotion"]["segment"]

    def test_switching_format_in_content_studio_keeps_the_story(self, world):
        sid = make_story(world["org"])
        page = world["client"].get(
            f"/admin/pipeline/create?source_type=crypto_news&source_id={sid}").text
        for fmt in ("carousel", "video"):
            assert (f"/admin/pipeline/create?fmt={fmt}&amp;source_type=crypto_news"
                    f"&amp;source_id={sid}") in page
        video_page = world["client"].get(
            f"/admin/pipeline/create?fmt=video&source_type=crypto_news&source_id={sid}").text
        assert f'name=source_id value="{sid}"' in video_page

    def test_news_drafts_for_unconnected_platforms_are_run_outputs(self, world):
        sid = make_story(world["org"])
        r = world["client"].post("/admin/pipeline/create/run", data={
            "format": "text", "source_type": "crypto_news", "source_id": str(sid),
            "topic": "", "angle": "educational", "draft_platforms": ["x", "linkedin"]},
            follow_redirects=False)
        assert r.status_code == 303 and "error" not in r.headers["location"], \
            r.headers["location"]
        assert f"source_id={sid}" in r.headers["location"]
        run = one("SELECT id FROM content_runs WHERE org_id = %s ORDER BY id DESC LIMIT 1",
                  (world["org"],))
        chans = sorted(o["channel"] for o in q(
            "SELECT channel FROM content_run_outputs WHERE run_id = %s", (run["id"],)))
        assert chans == ["linkedin", "x"]


# ------------------------------------------------------------------ production failures

class TestProductionFailures:
    """What broke carousels and renders in production on 2026-12-23."""

    def test_a_host_that_cannot_render_never_claims_heavy_work(self, monkeypatch):
        from growth_api.app import jobs, settings
        monkeypatch.delenv("JOB_EXCLUDE_KINDS", raising=False)
        monkeypatch.setattr(jobs, "IS_WORKER", False)
        monkeypatch.setattr(settings, "host_can_render", lambda: False)
        monkeypatch.setattr(settings, "live_workers", lambda: [])   # worker being rebuilt
        excluded = jobs._exclusions()
        assert "content_output_carousel" in excluded and "video_render" in excluded

    def test_a_carousel_on_a_host_without_a_renderer_waits_instead_of_failing(self, world,
                                                                             monkeypatch):
        from growth_api.app import carouselhtml
        monkeypatch.setattr(carouselhtml, "available", lambda: (False, "no chrome"))
        monkeypatch.setattr(carousel, "available", lambda: (False, "no pillow"))
        sid = make_story(world["org"])
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="crypto_news", source_id=sid,
                                         formats=["carousel"])
        out = detail["outputs"][0]
        res = orch.content_output_carousel_job({"payload": {"output_id": out["id"]}})
        assert "waiting" in res
        row = one("SELECT status, error_message FROM content_run_outputs WHERE id = %s",
                  (out["id"],))
        assert row["status"] == "pending" and "media worker" in row["error_message"]
        again = q("SELECT kind, run_after FROM jobs WHERE kind = 'content_output_carousel' "
                  "AND payload->>'output_id' = %s ORDER BY id", (str(out["id"]),))
        assert len(again) == 2 and again[-1]["run_after"] > again[0]["run_after"]

    def test_one_non_compliant_slide_no_longer_fails_the_carousel(self, monkeypatch):
        from growth_api.app import compliance

        real = compliance.check

        def check(text, channel, kind="content"):
            if "guaranteed" in text.lower():
                return real("Guaranteed returns of 20% every month", channel, kind)
            return real(text, channel, kind)

        monkeypatch.setattr(compliance, "check", check)
        brief = creative_brief.build(evidence())
        slides = creative_brief.enforce_carousel(
            [{"kind": "cover", "heading": "Guaranteed gains ahead"},
             {"kind": "point", "heading": "What happened", "text": "A pause."},
             {"kind": "point", "heading": "Guaranteed", "text": "guaranteed upside"}], brief)
        kept, dropped = orch.compliant_slides(slides, brief)
        roles = [s["role"] for s in kept]
        assert roles[0] == "hook" and "Guaranteed" not in kept[0]["heading"]
        assert "news" in roles and roles[-2:] == ["vyomquant_ad", "cta"]
        assert len(dropped) == 2
        assert not creative_brief.carousel_order_problems(kept)


def test_a_busy_worker_keeps_reporting_in(monkeypatch):
    """The heartbeat no longer waits for the current job to end (a long render made the worker
    look offline, and the web host then took heavy jobs it could not run)."""
    import time as _time

    from growth_api.app import settings, worker
    beats = []
    monkeypatch.setattr(worker, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(settings, "worker_capabilities", lambda: {"ffmpeg": [True, "ok"]})
    monkeypatch.setattr(settings, "beat", lambda *a, **k: beats.append(_time.monotonic()))
    worker._stop = False
    try:
        worker._start_heartbeat_thread("all")
        _time.sleep(0.4)                       # "a long job": the main loop never beats
    finally:
        worker._stop = True
    assert len(beats) >= 3


def test_an_autopilot_video_output_follows_its_video_project(world):
    """Seen in production: video outputs routed through autopilot stayed 'generating' after the
    video was made and filed, because the reconciler only looked for a post item."""
    plan = one("""INSERT INTO autopilot_plans (org_id, name, enabled, destination_ids, format,
                                                one_off, created_by)
                  VALUES (%s,'old video',false,'{}','video',true,%s) RETURNING id""",
               (world["org"], world["admin"]["id"]))
    vid = one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage, status,
                                              artefacts)
                 VALUES (%s,'t','educational',%s,'review','awaiting_review','{}'::jsonb)
                 RETURNING id""", (world["org"], world["admin"]["id"]))["id"]
    q("""INSERT INTO autopilot_runs (org_id, plan_id, topic, angle, status, detail,
                                     video_project_id)
         VALUES (%s,%s,'t','educational','drafted','Short filed.',%s)""",
      (world["org"], plan["id"], vid))
    run = one("""INSERT INTO content_runs (org_id, created_by, source_type, topic, angle,
                                           editorial_brief, status, requested_outputs)
                 VALUES (%s,%s,'manual','t','educational','{}'::jsonb,'running',1)
                 RETURNING id""", (world["org"], world["admin"]["id"]))["id"]
    out = one("""INSERT INTO content_run_outputs (org_id, run_id, format, channel, status,
                                                  generated_asset_type, generated_asset_id)
                 VALUES (%s,%s,'video','','generating','autopilot_plan',%s) RETURNING id""",
              (world["org"], run, plan["id"]))["id"]
    assert orch.reconcile_run(run) == 1
    row = one("SELECT status, generated_asset_type, generated_asset_id FROM content_run_outputs "
              "WHERE id = %s", (out,))
    assert (row["status"], row["generated_asset_type"], row["generated_asset_id"]) == \
        ("needs_review", "video_project", vid)
