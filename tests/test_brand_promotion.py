"""Mandatory VyomQuant promotion, proved per format rather than asserted once.

Part 11.10's acceptance list. The point of these is that promotion does not rest on the prompt: a
model that ignores the instruction, and a deterministic fallback that never sees one, must both
still produce a branded, validated output.

Nothing here invents brand facts. The expected name, destination and claims all come from
`data/product_facts.json`, which is what `brand_promotion` reads.
"""
from __future__ import annotations

import os
import secrets

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("GROWTH_API_KEY", "test-api-key")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-password-123")
os.environ.setdefault("ADMIN_USER", "owner@vyomquant.in")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("SMTP_FROM", "noreply@vyomquant.in")

from growth_api.app import (  # noqa: E402
    auth,
    brand_promotion as bp,
    carousel,
    content_orchestrator as orch,
    jobs,
    llm,
    main,
    migrate,
)
from growth_api.app.db import one, q  # noqa: E402

_TAG = secrets.token_hex(4)

#: Copy that reports news and mentions nothing about the product, so every test below starts from
#: an output the brand engine has to repair rather than one that happened to be branded.
BARE = ("A regulator published its decision today. Three independent outlets reported the same "
        "filing. Trading involves risk and losses can exceed expectations.")


@pytest.fixture(scope="module")
def world():
    migrate.run()
    org = one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING id",
              (f"Brand {_TAG}", f"brand-{_TAG}"))["id"]
    u = one("""INSERT INTO users (email, name, role, active, org_id)
               VALUES (%s,'Admin','admin',true,%s) RETURNING id, email, name, role, org_id""",
            (f"brand-admin-{_TAG}@x.test", org))
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash, user_id, expires_at) "
      "VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    yield {"org": org, "admin": u, "client": client}
    from tests._news_cleanup import purge
    purge([org])


@pytest.fixture
def bare_model(monkeypatch):
    """A model that ignores the promotion instruction entirely."""
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, channel, angle=None, instruction=None:
                        {"title": "Regulator decides", "body": BARE})
    monkeypatch.setattr(llm, "complete_json",
                        lambda prompt, channel=None, task=None:
                        {"title": "Regulator decides", "body": BARE})


def story(org_id: int, *, trend: str = "trending", category: str = "Bitcoin",
          verification: str = "verified") -> int:
    return one("""INSERT INTO crypto_news_stories
                    (org_id, primary_title, summary, category, trend_label, verification_status,
                     status, trend_score, relevance_score, asset_symbols,
                     independent_source_count)
                  VALUES (%s,%s,%s,%s,%s,%s,'active',80,85,'{BTC}',3) RETURNING id""",
               (org_id, f"A spot ETF decision {_TAG}",
                "A regulator published its decision today.", category, trend,
                verification))["id"]


def run_and_finish(world, *, formats, channels=(), category="Bitcoin", trend="trending"):
    """Create a news run and drain its queued outputs. Returns the output rows."""
    sid = story(world["org"], trend=trend, category=category)
    detail = orch.create_content_run(
        org_id=world["org"], user=world["admin"], source_type="crypto_news", source_id=sid,
        formats=list(formats), channels=list(channels))
    for out in detail["outputs"]:
        if out["job_id"]:
            jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
    return orch.run_detail(detail["run"]["id"], world["org"])["outputs"], detail["run"]


def body_of(output) -> str:
    return str(one("SELECT body FROM drafts WHERE id = %s",
                   (output["generated_asset_id"],))["body"])


# ------------------------------------------------------------------ the policy itself

class TestPolicy:
    def test_the_brand_identity_comes_from_the_repository_not_from_this_module(self):
        facts = bp.facts()
        assert bp.brand_name() == facts["name"] == "VyomQuant"
        assert bp.site_url().rstrip("/") == facts["url"].rstrip("/")
        # Every hook leans on a capability product_facts.json actually lists; _verify_hooks()
        # enforces this at import, so reaching here at all is the proof.
        assert bp.PRODUCT_HOOKS and facts["capabilities"]

    def test_promotion_is_mandatory_for_news_and_not_for_manual_content(self):
        for label in ("breaking", "trending", "rising", "hot"):
            assert bp.required_for("crypto_news", label) is True
        assert bp.required_for("manual", "breaking") is False
        assert bp.required_for("evergreen", "trending") is False

    def test_only_the_approved_destination_is_accepted(self):
        assert bp.approved_destination(bp.site_url()) is True
        assert bp.approved_destination(bp.site_url() + "/pricing") is True
        assert bp.approved_destination("https://not-vyomquant.test") is False
        assert bp.approved_destination("") is False

    def test_a_forbidden_claim_never_validates(self):
        for bad in ("VyomQuant guarantees profits; backtest at vyomquant.in",
                    "VyomQuant predicts the price, backtest at vyomquant.in",
                    "Risk-free strategy backtesting with VyomQuant at vyomquant.in",
                    "SOC 2 certified: backtest strategies with VyomQuant at vyomquant.in"):
            check = bp.validate(bad, fmt="text", channel="linkedin")
            assert not check.ok, bad
            assert any("forbidden" in m or "unverified" in m for m in check.missing), bad

    def test_the_promotion_varies_by_topic_instead_of_repeating_one_paragraph(self):
        texts = {bp.promotion_for("text", "linkedin", category=c).text
                 for c in ("Bitcoin", "Exchanges", "Security and Hacks", "ETFs", "DeFi")}
        assert len(texts) == 5

    def test_the_house_rule_of_at_most_one_mention_is_enforced(self):
        twice = ("VyomQuant is a terminal. Backtest your strategies with VyomQuant at "
                 "vyomquant.in.")
        assert not bp.validate(twice, fmt="text", channel="x").ok
        once = bp.promotion_for("text", "x", category="Bitcoin").text
        assert bp.validate(once, fmt="text", channel="x").ok


# ------------------------------------------------------------------ every text format

class TestEveryTextFormatIsBranded:
    @pytest.mark.parametrize("channel", ["x", "linkedin", "telegram", "instagram"])
    def test_a_news_post_carries_a_mention_context_and_cta(self, world, bare_model, channel):
        outputs, _ = run_and_finish(world, formats=["text"], channels=[channel])
        out = [o for o in outputs if o["channel"] == channel][0]
        assert out["status"] == "needs_review", out["error_message"]
        body = body_of(out)
        assert "VyomQuant" in body
        check = bp.validate(body, fmt="text", channel=channel)
        assert check.ok, check.missing
        assert out["brand_check"]["ok"] is True
        assert out["brand_cta_url"].rstrip("/") == bp.site_url().rstrip("/")
        assert out["brand_policy_version"] == bp.POLICY_VERSION

    def test_an_article_carries_a_vyomquant_section(self, world, bare_model):
        outputs, _ = run_and_finish(world, formats=["article"])
        out = outputs[0]
        assert out["status"] == "needs_review", out["error_message"]
        body = body_of(out)
        assert "Where VyomQuant fits" in body
        assert bp.site_label() in body

    def test_the_asci_disclaimer_survives_alongside_the_promotion(self, world, bare_model):
        """claims.md requires the risk disclaimer on anything that promotes the product, and
        making promotion mandatory makes the disclaimer mandatory too."""
        outputs, _ = run_and_finish(world, formats=["text"], channels=["linkedin"])
        body = body_of(outputs[0]).lower()
        assert "unregulated" in body and "vyomquant" in body

    def test_every_output_in_a_multi_format_run_is_branded_independently(self, world, bare_model):
        outputs, run = run_and_finish(world, formats=["text", "article"],
                                      channels=["x", "linkedin", "telegram"])
        drafts = [o for o in outputs if o["generated_asset_type"] == "draft"]
        assert len(drafts) == 4  # x, linkedin, telegram, blog
        assert run["brand_required"] is True
        for out in drafts:
            assert out["brand_required"] is True
            assert out["brand_check"]["ok"] is True, (out["channel"], out["brand_check"])
            assert "VyomQuant" in body_of(out)
        # Four outputs, four independent promotions, not one shared mention.
        assert all("VyomQuant" in body_of(o) for o in drafts)


# ------------------------------------------------------------------ fallbacks and failures

class TestNoPathBypassesTheEngine:
    def test_a_model_failure_still_produces_a_branded_output(self, world, monkeypatch):
        """The deterministic fallback never sees a prompt, so if promotion depended on the
        prompt this is where it would be missing."""
        def boom(*a, **kw):
            raise RuntimeError("no model configured")

        monkeypatch.setattr(llm, "draft_content", boom)
        monkeypatch.setattr(llm, "complete_json", boom)
        outputs, _ = run_and_finish(world, formats=["text"], channels=["telegram"])
        out = outputs[0]
        assert out["status"] == "needs_review", out["error_message"]
        body = body_of(out)
        assert "VyomQuant" in body and bp.site_label() in body
        assert bp.validate(body, fmt="text", channel="telegram").ok

    def test_copy_whose_promotion_cannot_be_completed_is_blocked_not_published(self, world,
                                                                              monkeypatch):
        """If `ensure` is defeated, the output must stop at brand_blocked rather than reach
        Review looking finished."""
        monkeypatch.setattr(llm, "draft_content",
                            lambda topic, channel, angle=None, instruction=None:
                            {"title": "t", "body": BARE})
        monkeypatch.setattr(bp, "ensure", lambda text, fmt, channel="", **kw: (text, None))
        outputs, _ = run_and_finish(world, formats=["text"], channels=["x"])
        out = outputs[0]
        assert out["status"] == "brand_blocked"
        assert out["brand_check"]["ok"] is False
        assert out["error_message"]

    def test_a_brand_blocked_output_can_be_retried_and_then_passes(self, world, monkeypatch):
        monkeypatch.setattr(llm, "draft_content",
                            lambda topic, channel, angle=None, instruction=None:
                            {"title": "t", "body": BARE})
        monkeypatch.setattr(bp, "ensure", lambda text, fmt, channel="", **kw: (text, None))
        outputs, _ = run_and_finish(world, formats=["text"], channels=["x"])
        out = outputs[0]
        assert out["status"] == "brand_blocked"

        monkeypatch.undo()  # the engine works again
        monkeypatch.setattr(llm, "draft_content",
                            lambda topic, channel, angle=None, instruction=None:
                            {"title": "t", "body": BARE})
        job = orch.retry_output(int(out["id"]), world["org"], world["admin"])
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (job["id"],))))
        after = one("SELECT * FROM content_run_outputs WHERE id = %s", (out["id"],))
        assert after["status"] == "needs_review"
        assert after["brand_check"]["ok"] is True

    def test_waiving_the_requirement_needs_an_admin_and_a_recorded_reason(self, world,
                                                                         monkeypatch):
        monkeypatch.setattr(llm, "draft_content",
                            lambda topic, channel, angle=None, instruction=None:
                            {"title": "t", "body": BARE})
        monkeypatch.setattr(bp, "ensure", lambda text, fmt, channel="", **kw: (text, None))
        outputs, _ = run_and_finish(world, formats=["text"], channels=["x"])
        out = outputs[0]
        assert out["status"] == "brand_blocked"

        editor = {"id": world["admin"]["id"], "role": "editor"}
        with pytest.raises(orch.RunError):
            orch.override_brand(int(out["id"]), world["org"], editor, "a good long reason here")
        with pytest.raises(orch.RunError):
            orch.override_brand(int(out["id"]), world["org"], world["admin"], "short")

        orch.override_brand(int(out["id"]), world["org"], world["admin"],
                            "Editorially reviewed: the promotion is carried by the thread parent.")
        after = one("SELECT * FROM content_run_outputs WHERE id = %s", (out["id"],))
        # Waived, on the record, and still needing a human approval.
        assert after["status"] == "needs_review"
        assert after["brand_override_by"] == world["admin"]["id"]
        assert "thread parent" in after["brand_override_reason"]
        assert after["brand_override_at"] is not None

    def test_news_driven_autopilot_cannot_publish_an_unbranded_draft(self, world, monkeypatch):
        """Autopilot files through `publishing.create_item`, not Content Studio, so it is the one
        path that could otherwise bypass the engine (11.9)."""
        from growth_api.app import autopilot

        sid = story(world["org"], trend="breaking", category="Exchanges")
        meta = autopilot._news_story_meta(sid, world["org"])
        assert meta["category"] == "Exchanges"

        entries = [{"destination_id": 1, "platform": "x", "title": "t", "body": BARE,
                    "options": {}},
                   {"destination_id": 2, "platform": "linkedin", "title": "t", "body": BARE,
                    "options": {}}]
        out = autopilot._brand_entries(entries, sid, world["org"])
        for entry in out:
            assert "VyomQuant" in entry["body"], entry["platform"]
            assert bp.validate(entry["body"], fmt="text",
                               channel=entry["platform"]).ok, entry["platform"]

    def test_autopilot_leaves_non_news_drafts_alone(self, world):
        from growth_api.app import autopilot

        entries = [{"destination_id": 1, "platform": "x", "title": "t", "body": BARE}]
        assert autopilot._brand_entries(entries, None, world["org"])[0]["body"] == BARE

    def test_manual_content_is_not_forced_to_carry_promotion(self, world, bare_model):
        """11.9: the news policy must not leak into unrelated manual content."""
        detail = orch.create_content_run(org_id=world["org"], user=world["admin"],
                                         source_type="manual", topic="How walk-forward works",
                                         formats=["article"])
        out = detail["outputs"][0]
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
        after = one("SELECT * FROM content_run_outputs WHERE id = %s", (out["id"],))
        assert after["brand_required"] is False
        assert after["status"] == "needs_review"
        assert after["brand_check"] is None


# ------------------------------------------------------------------ video

class TestVideoPromotion:
    def test_a_news_video_carries_the_promotion_brief_into_the_project(self, world):
        outputs, run = run_and_finish(world, formats=["video"])
        out = outputs[0]
        assert out["generated_asset_type"] == "video_project"
        project = one("SELECT artefacts FROM video_projects WHERE id = %s",
                      (out["generated_asset_id"],))
        promo = project["artefacts"]["brand_promotion"]
        assert "VyomQuant" in promo["narration_line"]
        assert bp.site_label() in promo["description_block"]
        assert promo["policy_version"] == bp.POLICY_VERSION
        # The exact spoken line is in the direction the script stage reads.
        assert promo["narration_line"] in project["artefacts"]["direction"]
        # Not ready: a video is only branded once its stages have produced the narration.
        assert out["status"] == "generating"

    def test_the_narration_is_given_the_spoken_line_when_the_model_omits_it(self):
        """`_with_brand_line` reads only `project.artefacts`, so a stand-in carrying that is
        enough and the test does not depend on the Project dataclass's field list."""
        from types import SimpleNamespace

        from growth_api.app import video

        promo = bp.video_brief(length_key="short", category="Bitcoin").as_dict()
        project = SimpleNamespace(artefacts={"brand_promotion": promo})
        out = video._with_brand_line(project, "The regulator decided today.")
        assert "VyomQuant" in out
        assert promo["narration_line"] in out

    def test_a_stray_mention_is_replaced_by_the_dedicated_segment_after_the_news(self):
        """The news video's advertisement is one segment, after the reporting. A mention the
        model wove into the news is removed so the brand is never in the hook and never twice."""
        from types import SimpleNamespace

        from growth_api.app import video

        promo = bp.video_brief(length_key="standard", category="Bitcoin").as_dict()
        project = SimpleNamespace(artefacts={"brand_promotion": promo})
        woven = "The regulator decided. On VyomQuant you can backtest a rule like this."
        out = video._with_brand_line(project, woven)
        assert out.startswith("The regulator decided.")
        assert out.endswith(promo["segment"])
        assert out.count("VyomQuant") == 1
        # Placing it twice is idempotent: the segment is not duplicated.
        assert video._with_brand_line(project, out) == out

    def test_a_video_is_brand_blocked_until_narration_subtitles_and_description_carry_it(self):
        bad = {"script": {"narration": "The regulator decided today."},
               "render": {"subtitles_text": "1\n00:00:00,000 --> 00:00:02,000\nThe regulator.\n",
                          "branding": {"cta": "Start free at vyomquant.in", "font": True,
                                       "logo": True}},
               "seo": {"description": "What the decision means."}}
        check = bp.validate_video(bad)
        assert not check.ok
        assert any("narration" in m for m in check.missing)
        assert any("subtitles" in m for m in check.missing)
        assert any("description" in m for m in check.missing)

    def test_a_fully_branded_video_passes(self):
        line = bp.video_brief(length_key="short", category="Bitcoin").extras["narration_line"]
        good = {"script": {"narration": f"The regulator decided today. {line}"},
                "render": {"subtitles_text": f"1\n00:00:00,000 --> 00:00:03,000\n{line}\n",
                           "branding": {"cta": "Start free at vyomquant.in", "font": True,
                                        "logo": True}},
                "seo": {"description": f"What it means. VyomQuant: backtest at {bp.site_label()}"}}
        check = bp.validate_video(good)
        assert check.ok, check.missing
        assert "narration" in check.found and "subtitles" in check.found

    def test_an_undrawable_on_screen_cta_is_reported_not_counted_as_success(self):
        """11.8: a missing font means the CTA never reached the screen."""
        line = bp.video_brief(length_key="short", category="Bitcoin").extras["narration_line"]
        artefacts = {
            "script": {"narration": line},
            "render": {"subtitles_text": line,
                       "branding": {"cta": "Start free at vyomquant.in", "font": False}},
            "seo": {"description": f"VyomQuant: backtest at {bp.site_label()}"},
        }
        check = bp.validate_video(artefacts)
        assert not check.ok
        assert any("on-screen call to action" in m for m in check.missing)


# ------------------------------------------------------------------ carousel

class TestCarouselPromotion:
    def test_every_slide_carries_the_brand_mark_and_the_last_slide_is_the_cta(self):
        slides = carousel.with_closing_cta([
            {"kind": "cover", "heading": "What the decision says", "text": "Three outlets agree."},
            {"kind": "point", "heading": "Why it matters",
             "text": "Backtest a rule before trading it."},
        ])
        assert str(slides[-1].get("kind")) == "cta"
        check = bp.validate_carousel(slides, handle_text=bp.handle())
        assert check.ok, check.missing
        assert "closing CTA slide" in check.found

    def test_a_carousel_without_a_closing_cta_fails_validation(self):
        check = bp.validate_carousel(
            [{"kind": "point", "heading": "A point", "text": "Backtest your strategy."}],
            handle_text=bp.handle())
        assert not check.ok
        assert any("call-to-action slide" in m for m in check.missing)

    def test_a_carousel_with_no_brand_mark_configured_fails(self):
        slides = carousel.with_closing_cta([{"kind": "point", "heading": "A",
                                            "text": "Backtest your strategy."}])
        check = bp.validate_carousel(slides, handle_text="   ")
        assert not check.ok
        assert any("brand mark" in m for m in check.missing)

    def test_the_closing_slide_names_the_brand_and_the_renderer_puts_a_qr_to_the_site(self):
        assert "VyomQuant" in carousel.DEFAULT_CTA["heading"]
        from growth_api.app import qr
        assert qr.site_label() == bp.site_label()


# ------------------------------------------------------------------ review surface

class TestReviewShowsBrandState:
    def test_the_create_page_shows_the_brand_state_and_the_mandatory_notice(self, world,
                                                                            bare_model):
        sid = story(world["org"])
        page = world["client"].get(
            f"/admin/pipeline/create?source_type=crypto_news&source_id={sid}").text
        assert "automatically includes a VyomQuant promotion" in page
        assert bp.site_label() in page

    def test_a_branded_output_reports_its_cta_on_the_create_page(self, world, bare_model):
        outputs, run = run_and_finish(world, formats=["text"], channels=["linkedin"])
        assert outputs[0]["status"] == "needs_review"
        page = world["client"].get("/admin/pipeline/create").text
        assert f"Run #{run['id']}" in page
        assert "brand ok" in page.lower()
