"""Designed carousels (HTML slides rendered by HyperFrames) and the per-plan looks."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

# The test settings are set by these imports; the app must come after.
from tests.test_all_formats import client_for, fakes, owner  # noqa: F401,I001
from tests.test_social_meta import clean, migrated, user  # noqa: F401

from growth_api.app import (autopilot, carousel, carouselhtml, compliance,  # noqa: E402
                            hyperframes, llm, looks, storage)
from growth_api.app.db import one  # noqa: E402

SLIDES = [
    {"kind": "cover", "kicker": "Systematic trading", "heading": "Backtest first",
     "text": "Five steps"},
    {"kind": "point", "heading": "Write the rule", "text": "Entry, exit and a stop."},
    {"kind": "list", "heading": "A strategy needs", "items": ["Entry", "Exit", "Stop"]},
    {"kind": "stat", "value": "0.1%", "label": "Fee per trade", "note": "Fees compound."},
    {"kind": "chart", "heading": "Fees", "labels": ["A", "B"], "values": ["0.10", "0.05"],
     "unit": "%"},
    {"kind": "cta", "heading": "Test it free", "text": "Build, backtest, paper trade.",
     "button": "Start free"},
]


@pytest.fixture
def files(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path)
    return tmp_path


def test_every_slide_kind_renders_into_one_composition_with_the_disclaimer_last():
    html = carouselhtml.compose(SLIDES, theme="aurora", handle="@vq", brand="VQ",
                                disclaimer=compliance.ASCI_FULL)
    assert html.count('class="clip slide"') == len(SLIDES)
    assert 'data-duration="6"' in html and "data-no-timeline" in html
    assert html.count(compliance.ASCI_FULL.split(".")[0]) == 1          # last slide only
    assert "Swipe" in html and "Start free" in html and "width:100.0%" in html
    assert looks.THEMES["aurora"]["font"] in html


def test_slide_text_is_escaped_and_unknown_kinds_become_points():
    html = carouselhtml.compose([{"kind": "weird", "heading": "<b>x</b>", "text": "y"},
                                 {"heading": "old style", "text": "z"}], theme="clean")
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html
    assert html.count('class="num"') == 2


def test_designed_slides_are_stored_in_order_with_their_renderer(owner, monkeypatch, files):
    def fake_render(slides, out_dir, **kw):
        out_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, _ in enumerate(slides):
            p = out_dir / f"slide-{i + 1}.png"
            from PIL import Image
            Image.new("RGB", (1080, 1350), "navy").save(p)
            paths.append(p)
        return paths

    monkeypatch.setattr(carouselhtml, "available", lambda: (True, "fake"))
    monkeypatch.setattr(carouselhtml, "render", fake_render)
    rows = carousel.render(SLIDES, org_id=1, slug="t", theme="sunset")
    assert [r["probe"]["carousel_slide"] for r in rows] == list(range(1, len(SLIDES) + 1))
    assert {r["probe"]["renderer"] for r in rows} == {"html"}
    assert rows[0]["probe"]["theme"] == "sunset"


def test_without_hyperframes_the_basic_renderer_still_makes_every_slide(owner, monkeypatch,
                                                                       files):
    monkeypatch.setattr(carouselhtml, "available", lambda: (False, "no"))
    ok, _ = carousel.available()
    if not ok:
        pytest.skip("Pillow or a font is missing here")
    rows = carousel.render(SLIDES, org_id=1, slug="t")
    assert len(rows) == len(SLIDES) and rows[0]["probe"]["renderer"] == "basic"


def test_a_slide_with_a_return_claim_is_refused(owner, files):
    bad = SLIDES[:2] + [{"kind": "stat", "value": "300%", "label": "guaranteed returns"}]
    with pytest.raises(ValueError, match="compliance"):
        carousel.render(bad, org_id=1, slug="t")


def test_the_copy_prompt_offers_every_slide_kind(monkeypatch):
    seen = {}

    def fake(prompt, **kw):
        seen["prompt"] = prompt
        return {"slides": SLIDES, "caption": "c"}

    monkeypatch.setattr(llm, "complete_json", fake)
    out = autopilot.carousel_copy("Backtesting", "educational")
    # Every kind the model may write. `promo` is the VyomQuant advertisement slide of a news
    # carousel: its wording comes from the approved brief, so the model is never offered it.
    for kind in carouselhtml.KINDS:
        if kind == "promo":
            assert '"promo"' not in seen["prompt"]
            continue
        assert f'"{kind}"' in seen["prompt"]
    assert out["slides"][0]["kind"] == "cover"


def test_a_one_off_run_remembers_its_look_and_narrator(owner):
    from growth_api.app import social
    from tests.test_social_meta import make_destination

    d = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    social.register()
    autopilot.run_once(org_id=1, user=owner, fmt="carousel", destination_ids=[d["id"]],
                       topic="Fees", look="terminal")
    plan = one("SELECT * FROM autopilot_plans ORDER BY id DESC LIMIT 1")
    assert plan["carousel_theme"] == "terminal" and plan["video_theme"] == ""
    autopilot.run_once(org_id=1, user=owner, fmt="video", destination_ids=[d["id"]],
                       topic="Fees", look="aurora", voice="priya")
    plan = one("SELECT * FROM autopilot_plans ORDER BY id DESC LIMIT 1")
    assert (plan["video_theme"], plan["video_voice"]) == ("aurora", "priya")


def test_create_page_offers_formats_looks_and_narrators(owner):
    page = client_for(owner).get("/admin/pipeline/create?fmt=video").text
    assert "What do you want to make?" in page
    for name in ("Midnight", "Aurora", "Clean", "Terminal", "Sunset"):
        assert name in page
    assert "Priya" in page and "name=voice" in page


@pytest.mark.skipif(not hyperframes.available()[0] or not shutil.which("ffmpeg"),
                    reason="needs hyperframes")
def test_hyperframes_really_renders_one_png_per_slide(tmp_path):
    paths = carouselhtml.render(SLIDES[:3], tmp_path, theme="midnight", handle="@vq",
                                brand="VQ", disclaimer="Risky.")
    from PIL import Image

    assert len(paths) == 3
    with Image.open(paths[0]) as img:
        assert img.size == (1080, 1350) and img.mode == "RGB"


def test_retired_paid_providers_are_gone():
    import importlib.util

    for name in ("veo", "veostudio"):
        assert importlib.util.find_spec(f"growth_api.app.{name}") is None
    from growth_api.app import settings

    names = {f.name for s in settings.SECTIONS for f in s.fields}
    assert "PEXELS_API_KEY" not in names and "VEO_ENABLED" not in names
    assert "PIXABAY_API_KEY" in names
    assert json.dumps(carouselhtml.prompt_spec())


def test_every_carousel_ends_on_one_closing_slide_with_a_qr_to_the_site():
    from growth_api.app import carousel

    no_cta = [{"kind": "cover", "heading": "a"}, {"kind": "point", "heading": "b"}]
    assert [s["kind"] for s in carousel.with_closing_cta(no_cta)] == ["cover", "point", "cta"]
    mid_cta = [{"kind": "cover"}, {"kind": "cta", "heading": "x"}, {"kind": "point"},
               {"kind": "cta", "heading": "last"}]
    out = carousel.with_closing_cta(mid_cta)
    assert [s["kind"] for s in out] == ["cover", "point", "cta"] and out[-1]["heading"] == "last"
    many = [{"kind": "point", "heading": str(i)} for i in range(15)]
    out = carousel.with_closing_cta(many)
    assert len(out) == carousel.MAX_SLIDES and out[-1]["kind"] == "cta"

    html = carouselhtml.compose(out, theme="signal", qr_url="https://vyomquant.in/?x=1")
    last = html.split('id="s9"')[1]
    assert "<svg" in last and "Go to vyomquant.in" in last and "Scan to open" in last
    assert "<svg" not in html.split('id="s9"')[0]          # only the closing slide


def test_the_carousel_qr_link_is_tracked_per_carousel():
    from growth_api.app import carousel, qr

    url = qr.tracked_url("carousel", carousel.qr_campaign("Why Backtests Overfit!"))
    assert "utm_source=carousel" in url and "utm_campaign=c-why-backtests-overfit" in url


def test_the_basic_renderer_also_draws_a_scannable_code(tmp_path):
    cv2 = pytest.importorskip("cv2")
    from growth_api.app import carousel

    url = "https://vyomquant.in/?utm_source=carousel&utm_medium=qr&utm_campaign=c-t"
    out = carousel.render_slide({"heading": "Try it", "text": "Backtest first."}, 2, 3,
                                tmp_path / "s.png", qr_url=url)
    assert cv2.QRCodeDetector().detectAndDecode(cv2.imread(str(out)))[0] == url


def test_without_segno_the_carousel_still_renders_just_without_the_code(monkeypatch):
    """CI and the web image have no segno; a missing QR library must not fail a carousel."""
    from growth_api.app import carousel, qr, storyboard

    monkeypatch.setattr(qr, "available", lambda: False)
    assert not storyboard.end_card_on()
    rows = carousel.render([{"kind": "cover", "heading": "a"},
                            {"kind": "point", "heading": "b", "text": "c"}], org_id=1, slug="t")
    assert len(rows) == 3                        # the closing slide is still there
