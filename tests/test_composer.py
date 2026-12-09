"""The FFmpeg composer: `/admin/creative/composer`.

WHAT WAS MISSING. Everything upstream was reachable -- record with OBS, generate Veo scenes, clip
with Vizard, see all three in the media library -- and nothing said what happened when those
clips met the renderer. `creative.ready_clips_for_project` decided the cut order and no surface
displayed it, so the composition step could only be inspected by reading Python. The overview
page even pointed at `/admin/studio` for it, which is the text-post studio and was simply wrong.

WHAT THESE TESTS ARE FOR. Two things that are easy to get wrong and expensive when wrong:

**The blockers are re-checked on the POST, not just rendered.** The button is a form post and a
stale page is the normal way it is reached: an operator leaves the tab open, the voiceover is
deleted, and the disabled button is still disabled only in their browser. A render that starts
and fails thirty seconds into FFmpeg is a much worse way to learn the voiceover is missing.

**Saving the source does not render.** Changing a dropdown must not queue an expensive job, and
`artefacts` is a shared bag -- a writer that replaced it instead of merging would drop the
script, the voiceover and the compliance decision in one go.
"""

import json
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")
os.environ.setdefault("GROWTH_SECRET", "test-secret-test-secret-test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, creative, main, migrate, video, videostudio  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

READY = {
    "script": {"narration": "words " * 500, "sections": [], "short_hook": "hook"},
    "voiceover": {"key": "vo/key.mp3", "bytes": 10, "duration_s": 300.0},
}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def ffmpeg_present(monkeypatch):
    """FFmpeg is absent on this host and on the production web host, which is the whole reason
    the render stage runs on the worker. Stubbed so the blocker logic is what is under test
    rather than the binary's availability."""
    monkeypatch.setattr(video, "ffmpeg_available", lambda: (True, "stubbed for tests"))


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Composer org {tag}", f"comporg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"comp-{tag}@x.test", f"Comp {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def make_campaign(org_id, *, artefacts=None, stage="render", status="queued", title="Campaign"):
    return one("""INSERT INTO video_projects
                    (org_id, title, topic, pillar, stage, status, artefacts)
                  VALUES (%s,%s,'topic','educational',%s,%s,%s::jsonb) RETURNING *""",
               (org_id, title, stage, status, json.dumps(artefacts or {})))


def attach_obs_clip(org_id, campaign_id, label="Screen recording"):
    """An OBS recording attached to a campaign, which is one of the two things
    `ready_clips_for_project` looks for."""
    asset = one("""INSERT INTO media_assets
                     (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                      storage_key, duration_s)
                   VALUES (%s,'video','upload','obs',%s,'video/mp4',10,%s,%s,30.0)
                   RETURNING *""",
                (org_id, f"{label}.mp4", secrets.token_hex(32),
                 f"obs/{secrets.token_hex(8)}.mp4"))
    device = one("""INSERT INTO obs_devices (org_id, device_name, device_status)
                    VALUES (%s,%s,'approved') RETURNING *""",
                 (org_id, f"ws-{secrets.token_hex(3)}"))
    one("""INSERT INTO obs_recordings
             (org_id, device_id, campaign_id, media_asset_id, recording_status, title)
           VALUES (%s,%s,%s,%s,'stored',%s) RETURNING *""",
        (org_id, device["id"], campaign_id, asset["id"], label))
    return asset


# ---------------------------------------------------------------------------------------------
# the visual source
# ---------------------------------------------------------------------------------------------

class TestVisualSource:

    def test_the_source_is_saved_where_the_pipeline_reads_it(self):
        """`video._visual_source` reads `artefacts -> visual_source`. Writing anywhere else
        would mean a control that appears to work and changes nothing."""
        user = make_user()
        campaign = make_campaign(user["org_id"])
        videostudio.set_visual_source(campaign["id"], user["org_id"], "creative")
        row = one("SELECT * FROM video_projects WHERE id = %s", (campaign["id"],))
        assert row["artefacts"]["visual_source"] == "creative"
        assert video._visual_source(video.Project.load(campaign["id"])) == "creative"

    def test_saving_the_source_merges_rather_than_replaces(self):
        """`artefacts` is shared by every stage. A writer that replaced it would drop the
        script, the voiceover and the compliance decision in one statement."""
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts=READY)
        videostudio.set_visual_source(campaign["id"], user["org_id"], "creative")
        art = one("SELECT artefacts FROM video_projects WHERE id = %s",
                  (campaign["id"],))["artefacts"]
        assert art["visual_source"] == "creative"
        assert art["voiceover"]["key"] == "vo/key.mp3", "the voiceover artefact was lost"
        assert art["script"]["short_hook"] == "hook"

    def test_an_unknown_source_is_refused(self):
        user = make_user()
        campaign = make_campaign(user["org_id"])
        with pytest.raises(ValueError):
            videostudio.set_visual_source(campaign["id"], user["org_id"], "vhs")
        assert "visual_source" not in (
            one("SELECT artefacts FROM video_projects WHERE id = %s",
                (campaign["id"],))["artefacts"])

    def test_another_orgs_campaign_cannot_be_repointed(self):
        mine = make_user()
        theirs = make_user()
        campaign = make_campaign(theirs["org_id"])
        with pytest.raises(ValueError):
            videostudio.set_visual_source(campaign["id"], mine["org_id"], "creative")

    def test_saving_the_source_queues_nothing(self):
        """Changing a dropdown must not start an expensive job."""
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts=READY)
        videostudio.set_visual_source(campaign["id"], user["org_id"], "creative")
        assert q("""SELECT id FROM jobs WHERE idempotency_key LIKE %s""",
                 (f"video:{campaign['id']}:%",)) == []

    def test_the_change_is_on_the_event_trail(self):
        """So "why did this render use stock footage" is answerable after the fact."""
        user = make_user()
        campaign = make_campaign(user["org_id"])
        videostudio.set_visual_source(campaign["id"], user["org_id"], "mixed",
                                      actor_id=user["id"])
        events = q("SELECT * FROM video_project_events WHERE project_id = %s",
                   (campaign["id"],))
        assert any("mixed" in (e["detail"] or "") for e in events)

    def test_every_source_the_pipeline_accepts_is_offered(self):
        """The UI's list and `video._visual_source`'s accepted set must agree, or the page
        offers a value the pipeline silently reinterprets as 'mixed'."""
        user = make_user()
        campaign = make_campaign(user["org_id"])
        for source in videostudio.VISUAL_SOURCES:
            videostudio.set_visual_source(campaign["id"], user["org_id"], source)
            assert video._visual_source(video.Project.load(campaign["id"])) == source


# ---------------------------------------------------------------------------------------------
# blockers
# ---------------------------------------------------------------------------------------------

class TestBlockers:

    def test_a_ready_campaign_has_none(self):
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts=READY)
        assert videostudio.composition_blockers(campaign, 3) == []

    def test_a_missing_script_blocks(self):
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts={})
        problems = " ".join(videostudio.composition_blockers(campaign, 3))
        assert "no script" in problems

    def test_a_missing_voiceover_blocks(self):
        """The render needs the voiceover's duration to time the visual track, so this is a
        hard prerequisite rather than a quality issue."""
        user = make_user()
        campaign = make_campaign(user["org_id"],
                                 artefacts={"script": {"narration": "words " * 500}})
        problems = " ".join(videostudio.composition_blockers(campaign, 3))
        assert "no voiceover" in problems

    def test_the_creative_source_with_no_clips_blocks(self):
        """The one blocker that is about the composer's own subject: a campaign told to use its
        own footage and having none would render a plain background and look like a bug."""
        user = make_user()
        campaign = make_campaign(user["org_id"],
                                 artefacts={**READY, "visual_source": "creative"})
        problems = " ".join(videostudio.composition_blockers(campaign, 0))
        assert "no clips are attached" in problems

    def test_the_creative_source_with_clips_does_not_block(self):
        user = make_user()
        campaign = make_campaign(user["org_id"],
                                 artefacts={**READY, "visual_source": "creative"})
        assert videostudio.composition_blockers(campaign, 2) == []

    def test_the_mixed_source_with_no_clips_does_not_block(self):
        """'mixed' is the default precisely because it cannot fail for want of material."""
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts={**READY, "visual_source": "mixed"})
        assert videostudio.composition_blockers(campaign, 0) == []

    def test_missing_ffmpeg_blocks(self, monkeypatch):
        monkeypatch.setattr(video, "ffmpeg_available", lambda: (False, "not on PATH"))
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts=READY)
        assert any("FFmpeg" in b for b in
                   videostudio.composition_blockers(campaign, 3))

    def test_a_cancelled_campaign_blocks(self):
        user = make_user()
        campaign = make_campaign(user["org_id"], artefacts=READY, status="cancelled")
        assert any("cancelled" in b for b in videostudio.composition_blockers(campaign, 3))


# ---------------------------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------------------------

class TestPage:

    def test_the_page_renders_with_no_campaigns(self):
        """The empty state is real: a fresh deployment has none, and the page has to say where
        a campaign comes from rather than render an empty dropdown."""
        user = make_user("admin")
        body = client_for(user).get("/admin/creative/composer").text
        assert "no campaigns yet" in body
        assert "/admin/video" in body

    def test_the_cut_order_is_shown(self):
        user = make_user("admin")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        attach_obs_clip(user["org_id"], campaign["id"], label="Product walkthrough")
        body = client_for(user).get(
            f"/admin/creative/composer?campaign={campaign['id']}").text
        assert "Product walkthrough" in body
        assert "Cut order" in body

    def test_the_ordering_rule_is_explained(self):
        """It is an editorial decision, so it is stated where somebody can disagree with it."""
        user = make_user("admin")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        raw = client_for(user).get(f"/admin/creative/composer?campaign={campaign['id']}").text
        body = " ".join(raw.split())
        assert "Real product footage from OBS leads" in body
        assert "most expendable" in body

    def test_a_campaign_with_no_clips_says_so(self):
        user = make_user("admin")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        body = client_for(user).get(
            f"/admin/creative/composer?campaign={campaign['id']}").text
        assert "No clips are attached" in body

    def test_blockers_are_shown_and_the_button_is_disabled(self):
        user = make_user("admin")
        campaign = make_campaign(user["org_id"], artefacts={})
        body = client_for(user).get(
            f"/admin/creative/composer?campaign={campaign['id']}").text
        assert "will not render yet" in body
        assert "disabled" in body

    def test_a_ready_campaign_offers_the_render_button(self):
        user = make_user("admin")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        body = client_for(user).get(
            f"/admin/creative/composer?campaign={campaign['id']}").text
        assert "Queue the render stage" in body
        assert "will not render yet" not in body

    def test_another_orgs_campaign_is_not_selectable(self):
        mine = make_user("admin")
        theirs = make_user("admin")
        make_campaign(theirs["org_id"], title="Their campaign")
        body = client_for(mine).get("/admin/creative/composer").text
        assert "Their campaign" not in body

    def test_the_overview_links_to_the_composer(self):
        """The overview used to point at /admin/studio for composition, which is the text-post
        studio and was wrong."""
        user = make_user("admin")
        body = client_for(user).get("/admin/creative").text
        assert "/admin/creative/composer" in body

    def test_the_page_is_readable_by_a_viewer(self):
        user = make_user("viewer")
        assert client_for(user).get("/admin/creative/composer").status_code == 200


# ---------------------------------------------------------------------------------------------
# the actions
# ---------------------------------------------------------------------------------------------

class TestActions:

    def test_the_source_route_saves(self):
        user = make_user("editor")
        campaign = make_campaign(user["org_id"])
        response = client_for(user).post(
            "/admin/creative/composer/source",
            data={"campaign_id": campaign["id"], "source": "creative"},
            follow_redirects=False)
        assert response.status_code == 303
        assert one("SELECT artefacts FROM video_projects WHERE id = %s",
                   (campaign["id"],))["artefacts"]["visual_source"] == "creative"

    def test_the_render_route_queues_the_stage(self):
        user = make_user("editor")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        response = client_for(user).post(
            "/admin/creative/composer/render", data={"campaign_id": campaign["id"]},
            follow_redirects=False)
        assert response.status_code == 303
        job = one("SELECT * FROM jobs WHERE idempotency_key = %s",
                  (f"video:{campaign['id']}:render",))
        assert job is not None
        assert job["kind"] == "video_render"

    def test_the_render_route_rechecks_the_blockers(self):
        """The assertion that matters. The button is disabled in the browser only; a stale tab
        is the normal way this POST arrives after the voiceover was deleted."""
        user = make_user("editor")
        campaign = make_campaign(user["org_id"], artefacts={})
        response = client_for(user).post(
            "/admin/creative/composer/render", data={"campaign_id": campaign["id"]},
            follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        assert one("SELECT * FROM jobs WHERE idempotency_key = %s",
                   (f"video:{campaign['id']}:render",)) is None

    def test_rendering_another_orgs_campaign_is_a_404(self):
        mine = make_user("editor")
        theirs = make_user("editor")
        campaign = make_campaign(theirs["org_id"], artefacts=READY)
        response = client_for(mine).post(
            "/admin/creative/composer/render", data={"campaign_id": campaign["id"]},
            follow_redirects=False)
        assert response.status_code == 404
        assert one("SELECT * FROM jobs WHERE idempotency_key = %s",
                   (f"video:{campaign['id']}:render",)) is None

    @pytest.mark.parametrize("path", ["/admin/creative/composer/source",
                                      "/admin/creative/composer/render"])
    def test_a_viewer_cannot_act(self, path):
        user = make_user("viewer")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        response = client_for(user).post(
            path, data={"campaign_id": campaign["id"], "source": "creative"},
            follow_redirects=False)
        assert response.status_code == 403

    def test_a_missing_campaign_id_is_a_message_not_a_crash(self):
        user = make_user("editor")
        response = client_for(user).post(
            "/admin/creative/composer/source", data={"source": "creative"},
            follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    def test_both_actions_are_audited(self):
        user = make_user("editor")
        campaign = make_campaign(user["org_id"], artefacts=READY)
        client = client_for(user)
        client.post("/admin/creative/composer/source",
                    data={"campaign_id": campaign["id"], "source": "mixed"})
        client.post("/admin/creative/composer/render",
                    data={"campaign_id": campaign["id"]})
        actions = {r["action"] for r in q(
            "SELECT action FROM audit_log WHERE user_id = %s", (user["id"],))}
        assert {"creative.composer.source", "creative.composer.render"} <= actions
