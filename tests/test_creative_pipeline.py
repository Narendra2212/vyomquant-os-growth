"""The integrated creative pipeline, end to end, and the boundaries it must not cross.

The individual provider suites assert that each tool works. This file asserts the thing that is
actually being built: **one** pipeline, in which four creative tools are sources of media for the
systems that already exist. So the properties here are mostly about what did *not* get
duplicated.

The walk is: OBS recording -> media library -> Vizard -> media library -> the FFmpeg stage's
source list -> a draft through the compliance gate -> the existing approval queue -> publishing.
Every hop is asserted against the database, and the two edges (the provider's HTTP call and the
clip bytes) are the only things faked.

The negative assertions matter as much as the positive ones. No creative module may publish to a
platform, bypass the compliance gate, create a second approval queue, or let one organisation see
another's work -- and those are asserted directly rather than inferred from the absence of a
feature.
"""
import hashlib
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

from growth_api.app import (auth, compliance, creative, jobs, main,  # noqa: E402
                            media, migrate, obsdevice, storage, video, vizard)
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

FAKE_MKV = b"\x1a\x45\xdf\xa3" + b"\x00" * 4096
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 200


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setenv("OBS_UPLOAD_STAGING_DIR", str(tmp_path / "staging"))
    monkeypatch.setenv("OBS_AGENT_ENABLED", "true")
    monkeypatch.setenv("VIZARD_ENABLED", "true")
    monkeypatch.setenv("VIZARDAI_API_KEY", "test-key")
    monkeypatch.setenv("VIZARD_USD_PER_MINUTE", "0.50")
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.test")
    # ffprobe is absent on this host, which is also true of the production API host. The probe
    # is stubbed so the pipeline is exercised rather than the binary's availability.
    monkeypatch.setattr(video, "probe_media",
                        lambda _p: {"width": 1920, "height": 1080, "duration_s": 60.0,
                                    "video_codec": "h264", "audio_codec": "aac", "raw": {}})


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def make_org(name="Pipeline org"):
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"piporg-{tag}"))["id"]


def make_user(role="admin", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"pipe-{tag}@x.test", f"Pipeline {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def agent_client():
    return TestClient(main.app)


def make_campaign(user, title="Product launch"):
    return one("""INSERT INTO video_projects (org_id, title, topic, created_by)
                  VALUES (%s,%s,'systematic crypto trading',%s) RETURNING *""",
               (user["org_id"], title, user["id"]))


def enrol_device(user):
    auth.CURRENT_USER.set(user)
    code = obsdevice.mint_enrolment_code(user["org_id"], "", user["id"])
    body = agent_client().post("/obs/v1/enrol", json={
        "code": code, "device_name": "Studio PC", "operating_system": "Windows 11"}).json()
    obsdevice.approve_device(body["device_id"], user["org_id"], user["id"])
    return body["device_id"], body["device_token"]


def record_and_upload(user, device_id, token, campaign_id=None, data=FAKE_MKV):
    """Drive a full OBS recording: queue start, report it, stop it, upload the file."""
    auth.CURRENT_USER.set(user)
    recording = one("""INSERT INTO obs_recordings
                         (org_id, device_id, campaign_id, user_id, template_key, title,
                          recording_status)
                       VALUES (%s,%s,%s,%s,'dashboard_walkthrough','Walkthrough','pending')
                       RETURNING *""",
                    (user["org_id"], device_id, campaign_id, user["id"]))

    start = obsdevice.enqueue_command(device_id, user["org_id"], "start",
                                      recording_id=recording["id"], actor_id=user["id"])
    agent_client().get("/obs/v1/commands", headers={"Authorization": f"Bearer {token}"})
    agent_client().post(f"/obs/v1/commands/{start['id']}/result",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"ok": True, "result": {"recording": True,
                                                     "scene_name": "Dashboard"}})
    stop = obsdevice.enqueue_command(device_id, user["org_id"], "stop",
                                     recording_id=recording["id"], actor_id=user["id"])
    agent_client().get("/obs/v1/commands", headers={"Authorization": f"Bearer {token}"})
    agent_client().post(f"/obs/v1/commands/{stop['id']}/result",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"ok": True, "result": {"recording": False,
                                                     "duration_seconds": 600.0,
                                                     "output_path": r"D:\rec\a.mkv"}})

    headers = {"Authorization": f"Bearer {token}"}
    opened = agent_client().post("/obs/v1/uploads", headers=headers, json={
        "filename": "walkthrough.mkv", "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "recording_id": recording["id"]}).json()
    index, offset = opened["next_index"], opened["received_bytes"]
    while offset < len(data):
        body = agent_client().put(
            f"/obs/v1/uploads/{opened['upload_id']}/chunk?index={index}",
            headers=headers, content=data[offset:offset + opened["chunk_bytes"]]).json()
        offset, index = body["received_bytes"], body["next_index"]
    done = agent_client().post(f"/obs/v1/uploads/{opened['upload_id']}/complete",
                               headers=headers)
    assert done.status_code == 200, done.text
    return recording, done.json()["media_asset_id"]


def prepare_for_clipping(monkeypatch, user, asset_id):
    """Run the container remux an OBS recording needs before Vizard will accept it.

    FFmpeg is faked at the subprocess boundary rather than the function boundary, so the job's
    own logic -- fetching through the storage abstraction, registering a second asset, carrying
    the provider across -- is exercised. The real command is `-c copy`, which is why this is a
    container rewrite and not a re-encode.
    """
    auth.CURRENT_USER.set(user)
    monkeypatch.setattr(creative.video, "ffmpeg_available", lambda: (True, "fake ffmpeg"))
    monkeypatch.setattr(creative.video.shutil, "which", lambda _n: "ffmpeg")

    import subprocess

    def fake_run(args, **_kwargs):
        # The output path is the last argument; write a valid MP4 there.
        assert "-c" in args and "copy" in args, "a remux must stream-copy, never re-encode"
        from pathlib import Path as _Path

        _Path(args[-1]).write_bytes(FAKE_MP4)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    creative.prepare_for_clipping(asset_id, user["org_id"], user["id"])
    creative.remux_job({"payload": {"asset_id": asset_id}, "attempts": 1})
    prepared = one("""SELECT * FROM media_assets
                       WHERE org_id = %s AND probe -> 'remuxed_from' = %s::jsonb""",
                   (user["org_id"], str(asset_id)))
    assert prepared is not None, "the remux must have produced an MP4 copy"
    return prepared["id"]


def clip_through_vizard(monkeypatch, user, asset_id, campaign_id=None, clips=("c1", "c2")):
    """Submit an asset to Vizard and run the whole chain with the provider faked."""
    auth.CURRENT_USER.set(user)
    project = creative.create_vizard_project(
        org_id=user["org_id"], asset_id=asset_id, actor_id=user["id"],
        campaign_id=campaign_id, language="en", prefer_lengths=[0], aspect_ratio=1,
        clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
        auto_emoji=False, highlight_keywords=False, auto_broll=False,
        max_clip_number=None, keywords="", project_name="", template_id=None,
        autostart=False)

    monkeypatch.setattr(vizard, "submit", lambda _r:
                        vizard.Submission(external_project_id="900", accepted=True))
    state = vizard.ProjectState(
        done=True, processing=False,
        clips=tuple(vizard.Clip(external_clip_id=c, url=f"https://cdn.test/{c}.mp4",
                                duration_seconds=45.0, title=f"Clip {c}", transcript="t",
                                viral_score="8", viral_reason="r", editor_url="e")
                    for c in clips))
    monkeypatch.setattr(vizard, "poll", lambda _id: state)

    def download(_url, destination, *, max_bytes, timeout=300):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(FAKE_MP4)
        return len(FAKE_MP4)

    monkeypatch.setattr(creative, "download_to", download)

    creative.start_project(project["id"], user["org_id"])
    creative.submit_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
    creative.poll_project_job({"payload": {"project_id": project["id"]}, "attempts": 1})
    creative.fetch_clips_job({"payload": {"project_id": project["id"]}, "attempts": 1})
    return project


# =============================================================================================
# the whole walk
# =============================================================================================

class TestEndToEnd:
    def test_a_recording_becomes_clips_that_reach_the_renderer_and_then_approval(
            self, monkeypatch):
        """The walk the feature exists to make possible, asserted at every hop.

        Read the assertions as a list of things that are *not* separate systems: the recording
        and the clips are rows in one `media_assets` table, the renderer's source list is the
        same shape a Pexels download produces, and publication goes through the one approval
        queue that already existed.
        """
        user = make_user()
        device_id, token = enrol_device(user)
        campaign = make_campaign(user)

        # 1. OBS recording -> media library.
        recording, asset_id = record_and_upload(user, device_id, token, campaign["id"])
        source = one("SELECT * FROM media_assets WHERE id = %s", (asset_id,))
        assert source["provider"] == "obs"
        assert one("SELECT recording_status FROM obs_recordings WHERE id = %s",
                   (recording["id"],))["recording_status"] == "stored"

        # 2. Media library -> Vizard -> media library.
        clip_source = prepare_for_clipping(monkeypatch, user, asset_id)
        project = clip_through_vizard(monkeypatch, user, clip_source, campaign["id"])
        final = one("SELECT * FROM vizard_projects WHERE id = %s", (project["id"],))
        assert final["status"] == "completed"
        assert final["clips_stored"] == 2
        clip_assets = q("""SELECT a.* FROM vizard_clips c
                             JOIN media_assets a ON a.id = c.media_asset_id
                            WHERE c.vizard_project_id = %s""", (project["id"],))
        assert len(clip_assets) == 2
        assert {a["provider"] for a in clip_assets} == {"vizard"}

        # 3. Everything is in the one library, filterable by provider.
        library = media.list_assets(user["org_id"], limit=50)
        assert {a["id"] for a in library} >= {asset_id} | {a["id"] for a in clip_assets}
        assert len(media.list_assets(user["org_id"], provider="vizard")) == 2
        # Two OBS-provenance assets: the original Matroska recording and the MP4 copy made for
        # clipping. The copy keeps `provider='obs'` because it is still that recording -- only
        # the container changed -- and the original is kept rather than replaced.
        obs_assets = media.list_assets(user["org_id"], provider="obs")
        assert len(obs_assets) == 2
        assert {a["filename"].rsplit(".", 1)[1] for a in obs_assets} == {"mkv", "mp4"}
        derived = next(a for a in obs_assets if a["filename"].endswith(".mp4"))
        assert derived["probe"]["remuxed_from"] == asset_id

        # But only the original is the campaign's footage: the derived copy exists to be
        # submitted, not to be composed, so it must not double-count in the cut.
        assert sum(1 for c in creative.ready_clips_for_project(campaign["id"])
                   if c.get("source") == "obs") == 1

        # 4. The FFmpeg stage's source list, in cut order: real footage leads.
        clips = creative.ready_clips_for_project(campaign["id"])
        assert len(clips) == 3
        assert clips[0]["source"] == "obs", "real product footage opens the cut"
        assert {c["source"] for c in clips[1:]} == {"vizard"}
        # The shape `video._visual_track` already consumes, so no FFmpeg code changed.
        for clip in clips:
            assert set(clip) >= {"key", "query"}
            assert one("SELECT 1 AS ok FROM media_assets WHERE storage_key = %s",
                       (clip["key"],))

        # 5. A draft built from this campaign goes through the existing compliance gate.
        result = compliance.check("A walkthrough of the VyomQuant dashboard.", "youtube",
                                  "content")
        assert result.ok
        # The gate appended the required risk disclaimer rather than letting it be forgotten.
        assert compliance.ASCI_FULL.split(".")[0].lower() in (result.fixed_text or "").lower()

        # 6. Approval: the clip is unapproved until an approved content item references it.
        assert len(media.list_assets(user["org_id"], provider="vizard",
                                     approval="unapproved")) == 2
        assert media.list_assets(user["org_id"], provider="vizard", approval="approved") == []
        item = one("""INSERT INTO social_content_items
                        (org_id, title, body, asset_id, status, created_by)
                      VALUES (%s,'Launch clip','Body text',%s,'approved',%s)
                      RETURNING *""",
                   (user["org_id"], clip_assets[0]["id"], user["id"]))
        assert len(media.list_assets(user["org_id"], provider="vizard",
                                     approval="approved")) == 1
        assert item["status"] == "approved"

    def test_a_veo_scene_and_a_vizard_clip_share_one_source_list(self, monkeypatch):
        """Adding Veo did not add a renderer, and adding Vizard did not either. Both arrive as
        stored keys in one list that the FFmpeg filter chain treats identically."""
        user = make_user()
        device_id, token = enrol_device(user)
        campaign = make_campaign(user)
        _recording, asset_id = record_and_upload(user, device_id, token, campaign["id"])
        clip_through_vizard(monkeypatch, user,
                            prepare_for_clipping(monkeypatch, user, asset_id),
                            campaign["id"], clips=("v1",))

        # A Veo scene for the same campaign, as veostudio would have stored it.
        tag = secrets.token_hex(8)
        veo_asset = one("""INSERT INTO media_assets
                             (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                              storage_key, duration_s, probe)
                           VALUES (%s,'video','generated','veo','veo.mp4','video/mp4',10,%s,%s,
                                   8.0,'{}') RETURNING *""",
                        (user["org_id"], tag, f"org/{user['org_id']}/video/{tag}.mp4"))
        pack = one("""INSERT INTO veo_scene_packs
                        (org_id, project_id, requested_by, model, aspect_ratio, scene_count,
                         status)
                      VALUES (%s,%s,%s,'veo-3.1-fast-generate-001','16:9',1,'ready')
                      RETURNING *""", (user["org_id"], campaign["id"], user["id"]))
        # `storage_key` as well as `media_asset_id`: veostudio.ready_clips_for_project reads the
        # key directly, because the renderer wants a storage key and not an asset row.
        q("""INSERT INTO veo_scenes
               (org_id, scene_pack_id, project_id, scene_index, prompt, model, model_tier,
                duration_seconds, aspect_ratio, resolution, status, media_asset_id,
                storage_key, duration_actual_s)
             VALUES (%s,%s,%s,1,'a cinematic shot','veo-3.1-fast-generate-001','fast',8,
                     '16:9','720p','ready',%s,%s,8.0)""",
          (user["org_id"], pack["id"], campaign["id"], veo_asset["id"],
           veo_asset["storage_key"]))

        clips = creative.ready_clips_for_project(campaign["id"])
        sources = [c.get("source") for c in clips]
        assert "obs" in sources and "vizard" in sources
        assert any(c["key"] == veo_asset["storage_key"] for c in clips), \
            "a Veo scene must appear in the same source list"
        # OBS leads, which is the editorial rule the ordering encodes.
        assert sources[0] == "obs"

    def _project(self, visual_source):
        return video.Project(id=0, org_id=1, title="t", topic="t", pillar="auto",
                             stage="broll", status="running",
                             artefacts={"visual_source": visual_source})

    def test_the_visual_source_setting_accepts_the_creative_set(self):
        """`video._visual_source` gained `creative`; `veo` keeps its narrower meaning so an
        existing project's behaviour does not change under it."""
        assert video._visual_source(self._project("creative")) == "creative"
        assert video._visual_source(self._project("veo")) == "veo"
        assert video._visual_source(self._project("pexels")) == "pexels"

    def test_an_unknown_visual_source_falls_back_to_mixed(self):
        assert video._visual_source(self._project("nonsense")) == "mixed"


# =============================================================================================
# the boundaries
# =============================================================================================

class TestNothingPublishesDirectly:
    def test_no_creative_module_writes_a_publishing_target(self):
        """Publication is `publishing.create_item` and the existing approval path. Asserted
        over the source because the guarantee is the absence of a code path: a module that
        never writes `social_platform_targets` cannot publish, whatever its logic does."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "growth_api" / "app"
        for name in ("creative.py", "obsdevice.py", "vizard.py", "adobe_express.py"):
            source = (root / name).read_text(encoding="utf-8")
            # Writes only. These modules may *read* the publishing tables -- the library's
            # approval filter is a subquery against `social_content_items`, which is the point:
            # approval has one source of truth and it is not a column these modules own.
            for statement in ("INSERT INTO social_platform_targets",
                              "UPDATE social_platform_targets",
                              "INSERT INTO social_content_items",
                              "UPDATE social_content_items",
                              "INSERT INTO social_approvals"):
                assert statement not in source, (name, statement)

    def test_no_creative_module_calls_a_social_platform(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "growth_api" / "app"
        for name in ("creative.py", "obsdevice.py", "vizard.py", "adobe_express.py"):
            source = (root / name).read_text(encoding="utf-8")
            for platform in ("graph.facebook.com", "api.twitter.com", "api.telegram.org",
                             "googleapis.com/youtube", "api.linkedin.com"):
                assert platform not in source, (name, platform)

    def test_no_creative_module_weakens_or_reimplements_the_compliance_gate(self):
        """The gate is mandatory and has one implementation. A creative module that defined its
        own BLOCK_PATTERNS would be a second gate that could drift from the first."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "growth_api" / "app"
        for name in ("creative.py", "obsdevice.py", "vizard.py", "adobe_express.py"):
            source = (root / name).read_text(encoding="utf-8")
            assert "BLOCK_PATTERNS = " not in source, name
            assert "ASCI_FULL = " not in source, name

    def test_the_vizard_instruction_gate_reuses_the_veo_vocabulary(self):
        """One vocabulary of forbidden claims, so a rule added for generated video also covers
        clipped video. Asserted by identity, not by similarity."""
        from growth_api.app import veo

        assert vizard.veo.PROMPT_BLOCK_PATTERNS is veo.PROMPT_BLOCK_PATTERNS

    def test_a_clip_is_not_publishable_merely_by_existing(self, monkeypatch):
        """Existence in the library is not approval. The approved filter is a subquery against
        the existing publishing table rather than a column on the asset, so there is no second
        source of truth for approval."""
        user = make_user()
        device_id, token = enrol_device(user)
        _recording, asset_id = record_and_upload(user, device_id, token)
        project = clip_through_vizard(
            monkeypatch, user, prepare_for_clipping(monkeypatch, user, asset_id), clips=("x",))
        clip = one("""SELECT * FROM vizard_clips WHERE vizard_project_id = %s""",
                   (project["id"],))
        assert clip["status"] == "stored"
        approved = media.list_assets(user["org_id"], provider="vizard", approval="approved")
        assert approved == []


class TestOrganisationIsolation:
    def test_one_organisation_cannot_see_another_s_creative_assets(self, monkeypatch):
        user_a = make_user()
        user_b = make_user()
        device_a, token_a = enrol_device(user_a)
        _recording, asset_id = record_and_upload(user_a, device_a, token_a)
        clip_through_vizard(monkeypatch, user_a,
                            prepare_for_clipping(monkeypatch, user_a, asset_id), clips=("iso",))

        assert len(media.list_assets(user_a["org_id"], provider="vizard")) == 1
        assert media.list_assets(user_b["org_id"], provider="vizard") == []
        assert media.list_assets(user_b["org_id"], provider="obs") == []

    def test_one_organisation_cannot_read_another_s_vizard_project(self, monkeypatch):
        user_a = make_user()
        user_b = make_user()
        device_a, token_a = enrol_device(user_a)
        _recording, asset_id = record_and_upload(user_a, device_a, token_a)
        project = clip_through_vizard(
            monkeypatch, user_a, prepare_for_clipping(monkeypatch, user_a, asset_id),
            clips=("iso2",))

        assert creative.get_project(project["id"], user_a["org_id"]) is not None
        assert creative.get_project(project["id"], user_b["org_id"]) is None
        response = client_for(user_b).get(f"/admin/creative/vizard/{project['id']}")
        assert response.status_code == 404

    def test_one_organisation_s_clips_do_not_reach_another_s_render(self, monkeypatch):
        """The render source list is campaign-scoped and campaigns are organisation-scoped, so
        this is the property that keeps a tenant's footage out of another's cut."""
        user_a = make_user()
        user_b = make_user()
        device_a, token_a = enrol_device(user_a)
        campaign_a = make_campaign(user_a)
        campaign_b = make_campaign(user_b)
        _recording, asset_id = record_and_upload(user_a, device_a, token_a, campaign_a["id"])
        clip_through_vizard(monkeypatch, user_a,
                            prepare_for_clipping(monkeypatch, user_a, asset_id),
                            campaign_a["id"], clips=("x",))

        assert creative.ready_clips_for_project(campaign_a["id"])
        assert creative.ready_clips_for_project(campaign_b["id"]) == []

    def test_usage_and_budgets_are_organisation_scoped(self):
        user_a = make_user()
        user_b = make_user()
        creative.record_usage(org_id=user_a["org_id"], provider="vizard",
                              operation_type="test", units=5, unit="clips", estimated=1.0)
        assert creative.month_to_date_estimate(user_a["org_id"], "vizard") == pytest.approx(1.0)
        assert creative.month_to_date_estimate(user_b["org_id"], "vizard") == 0


class TestRolePermissions:
    @pytest.mark.parametrize("path", [
        "/admin/creative", "/admin/creative/vizard", "/admin/creative/obs",
        "/admin/creative/adobe", "/admin/creative/usage",
    ])
    def test_a_viewer_can_read_every_studio_page(self, path):
        """Provider status and the spend trail must be readable by anyone in the admin area: a
        creative budget nobody can see is a budget nobody checks."""
        user = make_user("viewer")
        assert client_for(user).get(path).status_code == 200

    @pytest.mark.parametrize("path", [
        "/admin/creative", "/admin/creative/vizard", "/admin/creative/obs",
        "/admin/creative/adobe", "/admin/creative/usage",
    ])
    def test_an_unauthenticated_visitor_is_sent_to_sign_in(self, path):
        response = TestClient(main.app).get(path, follow_redirects=False)
        assert response.status_code == 303
        assert "/login" in response.headers["location"]

    def test_a_viewer_cannot_submit_a_billable_clipping_job(self):
        user = make_user("viewer")
        response = client_for(user).post("/admin/creative/vizard/submit",
                                         data={"asset_id": "1"})
        assert response.status_code == 403

    def test_an_editor_cannot_change_a_budget(self):
        """A budget authorises or withdraws spending, so it is an admin decision."""
        user = make_user("editor")
        response = client_for(user).post("/admin/creative/usage/budget",
                                         data={"provider": "vizard", "monthly_usd": "0"})
        assert response.status_code == 403

    def test_an_admin_can_set_a_budget(self):
        user = make_user("admin")
        response = client_for(user).post(
            "/admin/creative/usage/budget",
            data={"provider": "vizard", "monthly_usd": "25", "max_job_usd": "5",
                  "alert_at": "0.8", "enabled": "1"}, follow_redirects=False)
        assert response.status_code == 303
        budget = one("""SELECT * FROM creative_budgets
                         WHERE org_id = %s AND provider = 'vizard' AND campaign_id IS NULL""",
                     (user["org_id"],))
        assert float(budget["monthly_usd"]) == 25
        assert float(budget["max_job_usd"]) == 5

    def test_saving_a_budget_twice_updates_rather_than_duplicating(self):
        """Two partial unique indexes, because NULL is not equal to NULL and the
        organisation-wide row would otherwise be insertable twice."""
        user = make_user("admin")
        client = client_for(user)
        for ceiling in ("10", "20"):
            client.post("/admin/creative/usage/budget",
                        data={"provider": "vizard", "monthly_usd": ceiling,
                              "alert_at": "0.8", "enabled": "1"}, follow_redirects=False)
        rows = q("""SELECT * FROM creative_budgets
                     WHERE org_id = %s AND provider = 'vizard' AND campaign_id IS NULL""",
                 (user["org_id"],))
        assert len(rows) == 1
        assert float(rows[0]["monthly_usd"]) == 20

    def test_an_editor_cannot_approve_or_revoke_a_device(self):
        owner = make_user("admin")
        device_id, _token = enrol_device(owner)
        editor = make_user("editor", org_id=owner["org_id"])
        client = client_for(editor)
        assert client.post(f"/admin/creative/obs/{device_id}/approve").status_code == 403
        assert client.post(f"/admin/creative/obs/{device_id}/revoke").status_code == 403


class TestJobWiring:
    def test_every_new_kind_has_a_registered_handler(self):
        """A kind with no handler is a job that fails three times and lands on the operations
        page. Asserted against `HANDLERS` rather than trusting the module list to stay in
        step."""
        jobs.register_handlers()
        for kind in ("vizard_submit", "vizard_poll", "vizard_fetch", "vizard_sweep",
                     "obs_upload_finalise", "obs_sweep", "adobe_asset_import",
                     "creative_usage_rollup"):
            assert kind in jobs.HANDLERS, kind

    def test_the_heavy_kinds_all_exist_as_handlers(self):
        """`HEAVY_KINDS` is a label the worker filters on, so a name in it with no handler means
        the worker claims work nothing can run."""
        jobs.register_handlers()
        for kind in jobs.HEAVY_KINDS:
            assert kind in jobs.HANDLERS, kind

    def test_the_light_sweeps_are_deliberately_not_heavy(self):
        """They must keep running on a deployment with no worker, and `obs_sweep` cleans the
        staging directory of whichever host accepted the chunks -- which is the web host."""
        for kind in ("obs_sweep", "vizard_sweep", "creative_usage_rollup"):
            assert kind not in jobs.HEAVY_KINDS, kind

    def test_the_sweep_endpoint_requires_the_shared_api_key(self):
        client = TestClient(main.app)
        assert client.post("/creative/sweep").status_code == 401
        assert client.post("/creative/sweep",
                           headers={"X-API-Key": os.environ["GROWTH_API_KEY"]}
                           ).status_code == 200

    def test_the_sweep_endpoint_enqueues_rather_than_running_inline(self):
        """A sweep that ran inline would do its work inside n8n's HTTP request, on whichever
        host answered rather than the worker that owns it."""
        client = TestClient(main.app)
        client.post("/creative/sweep", headers={"X-API-Key": os.environ["GROWTH_API_KEY"]})
        for kind in ("obs_sweep", "vizard_sweep", "creative_usage_rollup"):
            assert q("SELECT 1 FROM jobs WHERE kind = %s AND status = 'queued'", (kind,)), kind

    def test_the_sweep_endpoint_is_idempotent_within_a_minute(self):
        """The key carries the minute, so n8n retrying a tick does not queue a second sweep."""
        client = TestClient(main.app)
        headers = {"X-API-Key": os.environ["GROWTH_API_KEY"]}
        client.post("/creative/sweep", headers=headers)
        before = len(q("SELECT id FROM jobs WHERE kind = 'obs_sweep'"))
        client.post("/creative/sweep", headers=headers)
        after = len(q("SELECT id FROM jobs WHERE kind = 'obs_sweep'"))
        assert before == after


class TestMigration:
    def test_applying_the_migration_twice_is_a_no_op(self):
        """`migrate.run()` executes every file on every startup, so a file that is not
        idempotent raises on the second boot."""
        first = migrate.run()
        second = migrate.run()
        assert "019_creative_production.sql" in first
        assert first == second

    def test_the_new_tables_all_carry_an_organisation(self):
        """Every table added from 012 onward carries `org_id NOT NULL`, which is what makes an
        organisation-scoped query possible at all."""
        for table in ("creative_sessions", "obs_devices", "obs_enrolment_codes",
                      "obs_commands", "obs_recordings", "obs_upload_sessions",
                      "vizard_projects", "vizard_clips", "adobe_express_sessions",
                      "adobe_brand_kits", "creative_provider_usage", "creative_budgets"):
            column = one("""SELECT is_nullable FROM information_schema.columns
                             WHERE table_name = %s AND column_name = 'org_id'""", (table,))
            assert column is not None, f"{table} has no org_id"
            assert column["is_nullable"] == "NO", table

    def test_the_provider_column_was_added_to_the_existing_table(self):
        column = one("""SELECT data_type, is_nullable FROM information_schema.columns
                         WHERE table_name = 'media_assets' AND column_name = 'provider'""")
        assert column is not None
        # Nullable with no backfill: an existing row's provider is genuinely unknown, and
        # inferring one would put a guess in a provenance column.
        assert column["is_nullable"] == "YES"

    def test_the_provider_vocabulary_is_constrained(self):
        import psycopg

        tag = secrets.token_hex(8)
        with pytest.raises(psycopg.errors.CheckViolation):
            q("""INSERT INTO media_assets
                   (org_id, kind, origin, provider, filename, mime, bytes, sha256, storage_key)
                 VALUES (1,'video','upload','not-a-provider','a.mp4','video/mp4',1,%s,%s)""",
              (tag, f"org/1/x/{tag}.mp4"))

    def test_the_migration_did_not_edit_an_earlier_file(self):
        """The baseline set keeps its meaning; a new feature adds a numbered file instead."""
        from pathlib import Path

        sql_dir = Path(__file__).resolve().parent.parent / "growth_api" / "app" / "sql"
        names = sorted(p.name for p in sql_dir.glob("*.sql"))
        assert names[:4] == ["001_schema.sql", "002_affiliates_referrals_launch.sql",
                             "003_content_studio.sql", "004_users_sessions_audit.sql"]
        # Deliberately not `names[-1] == "019..."`. The first version asserted that and it
        # failed as soon as the next feature added 020 -- which is the thing this test exists to
        # encourage. Pinning the tail turns "additive changes are welcome" into "no further
        # migrations allowed", and the failure arrives on a correct change.
        assert "019_creative_production.sql" in names
        # Unique numbers earn an assertion instead: two people adding a migration at the same
        # time both reach for the next integer, and two files sharing a prefix would apply in an
        # order decided by the rest of the filename.
        numbers = [n.split("_", 1)[0] for n in names]
        duplicates = sorted({n for n in numbers if numbers.count(n) > 1})
        assert duplicates == [], f"two migrations share a number: {duplicates}"

    def test_migrations_replay_cleanly_with_data_present(self):
        """`migrate.run()` executes every file on every startup, so the second run matters more
        than the first and is the one nothing else tests.

        THE BUG THIS CATCHES, because it already happened. A later migration widened a CHECK
        that 019 drops and re-adds. On a fresh database that looks fine: 019 narrows, the later
        file widens, done. On the *next* boot, with a row written under the wider vocabulary,
        019's `ADD CONSTRAINT` validates existing rows, fails, and every migration after it
        stops running -- on a deployment that worked the day before.

        A row per allowed provider value is inserted first, because a CHECK that re-adds
        successfully against an empty table proves nothing at all.
        """
        from growth_api.app import media as media_module
        org = one("SELECT id FROM organisations ORDER BY id LIMIT 1")["id"]
        for provider in media_module.PROVIDERS:
            tag = secrets.token_hex(16)
            q("""INSERT INTO media_assets
                   (org_id, kind, origin, provider, filename, mime, bytes, sha256, storage_key)
                 VALUES (%s,'video','generated',%s,'replay.mp4','video/mp4',1,%s,%s)""",
              (org, provider, tag, f"replay/{tag}.mp4"))
        # The assertion is simply that this does not raise.
        applied = migrate.run()
        assert "019_creative_production.sql" in applied
        # And every value is still storable afterwards, which is the property that broke.
        for provider in media_module.PROVIDERS:
            tag = secrets.token_hex(16)
            q("""INSERT INTO media_assets
                   (org_id, kind, origin, provider, filename, mime, bytes, sha256, storage_key)
                 VALUES (%s,'video','generated',%s,'replay2.mp4','video/mp4',1,%s,%s)""",
              (org, provider, tag, f"replay2/{tag}.mp4"))

    def test_the_new_migration_declares_itself_idempotent(self):
        from pathlib import Path

        text = (Path(__file__).resolve().parent.parent / "growth_api" / "app" / "sql" /
                "019_creative_production.sql").read_text(encoding="utf-8").upper()
        assert "IF NOT EXISTS" in text


class TestExistingPipelineRegression:
    def test_the_media_library_still_lists_assets_with_no_provider(self):
        """Existing rows keep `provider IS NULL`, and the library must still show them."""
        user = make_user()
        tag = secrets.token_hex(8)
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, filename, mime, bytes, sha256, storage_key)
                       VALUES (%s,'video','upload','legacy.mp4','video/mp4',10,%s,%s)
                       RETURNING *""", (user["org_id"], tag, f"org/x/{tag}.mp4"))
        assert asset["provider"] is None
        listed = media.list_assets(user["org_id"])
        assert asset["id"] in {a["id"] for a in listed}
        # And they are filterable as unspecified rather than guessed into a category.
        assert asset["id"] in {a["id"] for a in
                               media.list_assets(user["org_id"], provider="unspecified")}

    def test_an_unknown_provider_filter_is_ignored_rather_than_passed_to_the_database(self):
        user = make_user()
        assert media.list_assets(user["org_id"], provider="'; DROP TABLE media_assets--") \
            is not None

    def test_the_existing_media_library_page_still_renders(self):
        user = make_user()
        response = client_for(user).get("/admin/media")
        assert response.status_code == 200
        assert "Media library" in response.text

    def test_the_new_provider_filter_control_is_offered(self):
        user = make_user()
        response = client_for(user).get("/admin/media")
        for label in ("OBS recording", "Vizard clip", "Adobe Express graphic", "Veo footage"):
            assert label in response.text

    def test_the_creative_studio_is_a_tab_of_the_create_stage(self):
        """Content is one five-stage workspace; the creative studio is a Create tab, and the
        Create stage is in the sidebar for every role that could see the studio before."""
        from growth_api.app import nav, workspace

        stage, tab = workspace.locate("/admin/creative")
        assert stage.key == "create" and tab.href == "/admin/creative"
        assert workspace.locate("/admin/creative/composer")[0].key == "create"
        groups, _active = nav.build_nav("viewer", pending=0)
        content = next(g for g in groups if g.name == "Content")
        assert stage.href in [i.href for i in content.items]

    def test_the_existing_jobs_page_still_renders_with_the_new_kinds(self):
        user = make_user("admin")
        jobs.enqueue("vizard_poll", {"project_id": 1}, org_id=user["org_id"],
                     idempotency_key=f"reg:{secrets.token_hex(4)}")
        response = client_for(user).get("/admin/jobs")
        assert response.status_code == 200
        assert "vizard_poll" in response.text

    def test_matroska_was_added_without_disturbing_the_existing_allow_list(self):
        """A new container must not change how an existing one validates."""
        assert storage.check_type("a.mp4", FAKE_MP4[:16]) == "video/mp4"
        assert storage.check_type("a.png", FAKE_PNG[:16]) == "image/png"
        assert storage.check_type("a.mkv", FAKE_MKV[:16]) == "video/x-matroska"
        # `.webm` shares the EBML signature but was accepted on its extension alone before this
        # change, and adding a signature requirement to it would start rejecting valid uploads.
        assert storage.check_type("a.webm", b"anything at all") == "video/webm"

    def test_every_provider_value_maps_to_a_storable_asset_kind(self):
        """The same consistency property `test_media.py` asserts for MIME types, extended to the
        provider vocabulary: a value here that the schema refuses would fail at the insert."""
        constraint = one("""SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint
                             WHERE conname = 'media_assets_provider_check'""")
        assert constraint is not None
        for provider in media.PROVIDERS:
            assert f"'{provider}'" in constraint["d"], provider
            assert provider in media.PROVIDER_LABELS, provider


class TestRemuxForClipping:
    """The container boundary between OBS and Vizard, which is the one place the "integrated"
    claim could have quietly become a manual step.

    OBS records Matroska because a truncated `.mkv` is still playable; Vizard documents mp4,
    3gp, avi and mov. Rather than reconfiguring someone's OBS or asking them to re-export by
    hand, the pipeline stream-copies the container -- so these tests are mostly about proving it
    is a copy and not a re-encode, and that the original survives.
    """

    def _obs_asset(self, user, filename="walkthrough.mkv", mime="video/x-matroska"):
        tag = secrets.token_hex(8)
        return one("""INSERT INTO media_assets
                        (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                         storage_key, duration_s, probe)
                      VALUES (%s,'video','upload','obs',%s,%s,4096,%s,%s,600.0,'{}')
                      RETURNING *""",
                   (user["org_id"], filename, mime, tag,
                    f"org/{user['org_id']}/recording/{tag}.mkv"))

    def test_matroska_is_identified_as_needing_preparation(self):
        user = make_user()
        assert creative.needs_remux_for_clipping(self._obs_asset(user)) is True

    def test_an_mp4_needs_no_preparation(self):
        user = make_user()
        asset = self._obs_asset(user, filename="already.mp4", mime="video/mp4")
        assert creative.needs_remux_for_clipping(asset) is False

    def test_preparing_an_already_submittable_asset_is_refused(self):
        from fastapi import HTTPException

        user = make_user()
        asset = self._obs_asset(user, filename="already.mp4", mime="video/mp4")
        with pytest.raises(HTTPException, match="already in a container"):
            creative.prepare_for_clipping(asset["id"], user["org_id"], user["id"])

    def test_a_container_that_cannot_be_stream_copied_is_refused_with_advice(self):
        from fastapi import HTTPException

        user = make_user()
        tag = secrets.token_hex(8)
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                          storage_key, probe)
                       VALUES (%s,'video','upload','upload','a.m4v','video/x-m4v',10,%s,%s,'{}')
                       RETURNING *""", (user["org_id"], tag, f"org/z/{tag}.m4v"))
        with pytest.raises(HTTPException, match="stream-copied"):
            creative.prepare_for_clipping(asset["id"], user["org_id"], user["id"])

    def test_preparing_is_idempotent_so_two_presses_do_not_run_ffmpeg_twice(self, monkeypatch):
        user = make_user()
        device_id, token = enrol_device(user)
        _recording, asset_id = record_and_upload(user, device_id, token)
        prepared = prepare_for_clipping(monkeypatch, user, asset_id)

        again = creative.prepare_for_clipping(asset_id, user["org_id"], user["id"])
        assert again["already_prepared"] is True
        assert again["asset_id"] == prepared

    def test_the_remux_is_a_stream_copy_and_the_original_survives(self, monkeypatch):
        """`-c copy` means no generation loss and seconds of CPU rather than minutes. The
        original is kept because it is the master an operator may still want."""
        user = make_user()
        device_id, token = enrol_device(user)
        _recording, asset_id = record_and_upload(user, device_id, token)
        prepared_id = prepare_for_clipping(monkeypatch, user, asset_id)

        original = one("SELECT * FROM media_assets WHERE id = %s", (asset_id,))
        prepared = one("SELECT * FROM media_assets WHERE id = %s", (prepared_id,))
        assert original is not None, "the original recording must not be replaced"
        assert original["mime"] == "video/x-matroska"
        assert prepared["mime"] == "video/mp4"
        # Provenance carries across: it is still that OBS recording, in a different container.
        assert prepared["provider"] == "obs"
        assert prepared["origin"] == "generated"
        assert prepared["probe"]["remuxed_from"] == asset_id

    def test_the_prepared_copy_is_submittable(self, monkeypatch):
        user = make_user()
        device_id, token = enrol_device(user)
        _recording, asset_id = record_and_upload(user, device_id, token)
        prepared_id = prepare_for_clipping(monkeypatch, user, asset_id)
        prepared = one("SELECT * FROM media_assets WHERE id = %s", (prepared_id,))
        assert creative.needs_remux_for_clipping(prepared) is False

    def test_submitting_a_matroska_recording_names_the_fix(self):
        """The refusal tells the operator what to do, not only what is wrong."""
        from fastapi import HTTPException

        user = make_user()
        asset = self._obs_asset(user)
        auth.CURRENT_USER.set(user)
        with pytest.raises(HTTPException) as exc:
            creative.create_vizard_project(
                org_id=user["org_id"], asset_id=asset["id"], actor_id=user["id"],
                campaign_id=None, language="en", prefer_lengths=[0], aspect_ratio=1,
                clip_model="clip_v1", subtitles=True, headline=True, remove_silence=False,
                auto_emoji=False, highlight_keywords=False, auto_broll=False,
                max_clip_number=None, keywords="", project_name="", template_id=None)
        assert "Prepare for clipping" in exc.value.detail

    def test_the_remux_job_refuses_to_run_without_ffmpeg(self, monkeypatch):
        """Raised rather than returned, so the job retries on a host that has FFmpeg. On a
        single-host deployment it fails visibly, which is correct: the work cannot be done
        there."""
        user = make_user()
        asset = self._obs_asset(user)
        monkeypatch.setattr(creative.video, "ffmpeg_available",
                            lambda: (False, "ffmpeg is not on PATH in this container."))
        with pytest.raises(RuntimeError, match="cannot remux"):
            creative.remux_job({"payload": {"asset_id": asset["id"]}, "attempts": 1})

    def test_the_remux_records_worker_compute_as_usage(self, monkeypatch):
        """FFmpeg time is a real cost and the usage dashboard tracks it separately from the
        providers, which is what requirement 11.1 asks for."""
        user = make_user()
        device_id, token = enrol_device(user)
        _recording, asset_id = record_and_upload(user, device_id, token)
        prepare_for_clipping(monkeypatch, user, asset_id)
        usage = one("""SELECT * FROM creative_provider_usage
                        WHERE org_id = %s AND provider = 'ffmpeg'""", (user["org_id"],))
        assert usage is not None
        assert usage["unit"] == "GB_processed"
        # No rate is configured for worker compute, so the cost is unknown rather than zero.
        assert usage["estimated_cost"] is None

    def test_a_prepared_copy_is_offered_in_the_clipping_source_list(self, monkeypatch):
        user = make_user("editor")
        device_id, token = enrol_device(user)
        _recording, asset_id = record_and_upload(user, device_id, token)
        prepared_id = prepare_for_clipping(monkeypatch, user, asset_id)

        response = client_for(user).get("/admin/creative/vizard")
        assert response.status_code == 200
        assert f'value="{prepared_id}"' in response.text
        # And the Matroska original is listed under "needs preparing" rather than hidden.
        assert "Needs preparing first" in response.text

    def test_preparing_requires_editor(self):
        user = make_user("viewer")
        response = client_for(user).post("/admin/creative/vizard/prepare",
                                         data={"asset_id": "1"})
        assert response.status_code == 403

    def test_one_organisation_cannot_prepare_another_s_recording(self):
        from fastapi import HTTPException

        user_a = make_user()
        user_b = make_user()
        asset = self._obs_asset(user_a)
        with pytest.raises(HTTPException) as exc:
            creative.prepare_for_clipping(asset["id"], user_b["org_id"], user_b["id"])
        assert exc.value.status_code == 404
