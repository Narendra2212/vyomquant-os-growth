"""The FFmpeg pipeline's operator surface: `/admin/video` (videostudio.py).

WHAT THIS SUITE IS ACTUALLY DEFENDING.

`video.py` had a complete seven-stage pipeline with no way into it. No `APIRouter`, no entry in
`main.py`, and `video.create_project` had zero callers, so a `video_projects` row could only be
created by hand in SQL. The existing pipeline tests did not catch that, because they all insert
into `video_projects` directly and then exercise the stages -- which is a reasonable way to test
a stage and a blind spot about reachability.

So the first and most important assertion here is a reachability claim rather than a rendering
one: `test_a_project_can_be_started_over_http`. If somebody removes the router again, that fails.

AND THE CONSEQUENCE IS ASSERTED TOO, not just the cause.
`test_a_started_project_appears_in_the_creative_campaign_picker` goes through two features: it
starts a project over HTTP and then reads the Vizard submission form to prove the campaign
dropdown is populated. That dropdown is `creative._campaign_options`, which selects from
`video_projects`; with no row-creating path it was permanently empty, so no recording, clip or
design could be attributed to a campaign. One test spanning both modules is the only way to
state that the gap is closed, because each module is individually fine.

AUTHORISATION IS ASSERTED PER PATH, NOT ONCE. Reading the pipeline is `viewer` and every action
is `editor`, and the point of separating them is that a `viewer` can see a blocked project
without being able to spend model credit on it. `test_prop_route_roles` already enforces that
every admin route declares a minimum and that a role below it is refused; what it cannot know is
*which* minimum is correct for these routes, so the specific floors are pinned here.

NO STAGE RUNS IN THIS SUITE. Every stage calls a paid model, FFmpeg, or both. The tests assert
that work is *queued* with the right idempotency key and that the project's state moved, which
is exactly the boundary `videostudio` owns: it renders and it calls into `video`, and it decides
nothing about what a stage does.
"""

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

from growth_api.app import auth, jobs, main, migrate, nav, video, videostudio  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from tests._routes import flat_routes  # noqa: E402

_RUN = secrets.token_hex(4)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def make_org(name="Video org"):
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"vidorg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"vid-{tag}@x.test", f"Video {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def insert_project(org_id, **over):
    """A project inserted directly, for tests about *rendering* existing state.

    Used deliberately alongside the HTTP-creation test rather than instead of it: this is the
    shortcut the older pipeline tests take, and taking it here too is fine as long as at least
    one test refuses to.
    """
    fields = {"title": "Backtest overfitting", "topic": "overfitting", "pillar": "educational",
              "stage": "research", "status": "queued", "artefacts": "{}"}
    fields.update(over)
    return one("""INSERT INTO video_projects
                    (org_id, title, topic, pillar, stage, status, artefacts)
                  VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING *""",
               (org_id, fields["title"], fields["topic"], fields["pillar"], fields["stage"],
                fields["status"], fields["artefacts"]))


# ---------------------------------------------------------------------------------------------
# the reachability claim: the gap this module closed
# ---------------------------------------------------------------------------------------------

class TestReachability:
    """The pipeline is startable from the product, not only from a Python shell."""

    def test_the_router_is_mounted(self):
        """Stated against the live route table rather than the import, because an import that
        is never passed to `include_router` is exactly the failure that existed."""
        paths = {r.path for r in flat_routes(main.app) if getattr(r, "path", None)}
        assert "/admin/video" in paths
        assert "/admin/video/new" in paths
        assert "/admin/video/{project_id}" in paths

    def test_a_project_can_be_started_over_http(self):
        """The assertion that would have caught the original gap.

        A row in `video_projects` plus a queued research job, produced by an HTTP request and
        nothing else. No direct INSERT anywhere in this test.
        """
        user = make_user("editor")
        before = one("SELECT count(*) AS n FROM video_projects WHERE org_id = %s",
                     (user["org_id"],))["n"]
        response = client_for(user).post("/admin/video/new",
                                         data={"topic": "position sizing", "pillar": "howto"},
                                         follow_redirects=False)
        assert response.status_code == 303
        row = one("""SELECT * FROM video_projects WHERE org_id = %s
                      ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert one("SELECT count(*) AS n FROM video_projects WHERE org_id = %s",
                   (user["org_id"],))["n"] == before + 1
        assert row["topic"] == "position sizing"
        assert row["pillar"] == "howto"
        assert row["stage"] == "research"
        assert row["status"] == "queued"
        assert response.headers["location"] == f"/admin/video/{row['id']}"

    def test_starting_a_project_queues_the_research_stage(self):
        user = make_user("editor")
        client_for(user).post("/admin/video/new", data={"topic": "t", "pillar": "educational"})
        project = one("SELECT * FROM video_projects WHERE org_id = %s ORDER BY id DESC LIMIT 1",
                      (user["org_id"],))
        job = one("SELECT * FROM jobs WHERE idempotency_key = %s",
                  (f"video:{project['id']}:research",))
        assert job is not None, "the research stage was not queued"
        assert job["kind"] == "video_research"
        assert job["status"] == "queued"

    def test_an_empty_topic_is_the_auto_mode_rather_than_an_error(self):
        """`video.create_project` documents an empty topic as the mode where the research stage
        chooses inside the pillar. The form must not turn that into a validation failure."""
        user = make_user("editor")
        response = client_for(user).post("/admin/video/new",
                                         data={"topic": "   ", "pillar": "myth"},
                                         follow_redirects=False)
        assert response.status_code == 303
        row = one("SELECT * FROM video_projects WHERE org_id = %s ORDER BY id DESC LIMIT 1",
                  (user["org_id"],))
        assert row["topic"] == ""
        assert row["pillar"] == "myth"

    def test_an_unknown_pillar_falls_back_instead_of_failing(self):
        """The pillar only shapes a prompt, and `create_project` deliberately substitutes
        'educational' rather than rejecting. Asserted here so a future form-level validation
        does not quietly contradict the pipeline."""
        user = make_user("editor")
        client_for(user).post("/admin/video/new", data={"topic": "x", "pillar": "nonsense"})
        row = one("SELECT * FROM video_projects WHERE org_id = %s ORDER BY id DESC LIMIT 1",
                  (user["org_id"],))
        assert row["pillar"] == "educational"

    def test_creation_is_audited(self):
        user = make_user("editor")
        client_for(user).post("/admin/video/new", data={"topic": "audited", "pillar": "feature"})
        row = one("""SELECT * FROM audit_log WHERE user_id = %s AND action = 'video.project.create'
                      ORDER BY id DESC LIMIT 1""", (user["id"],))
        assert row is not None
        assert "feature" in row["detail"]

    def test_a_started_project_appears_in_the_creative_campaign_picker(self):
        """The consequence of the gap, asserted across two features.

        `creative._campaign_options` populates the campaign dropdown on the Vizard submission
        form from `video_projects`. Before this router existed the dropdown was always empty, so
        no clip could be attributed to a campaign. Starting a project over HTTP has to make an
        option appear, or the fix is only half done.
        """
        user = make_user("admin")
        client = client_for(user)
        client.post("/admin/video/new", data={"topic": "campaign picker", "pillar": "educational"})
        project = one("SELECT * FROM video_projects WHERE org_id = %s ORDER BY id DESC LIMIT 1",
                      (user["org_id"],))
        body = client.get("/admin/creative/vizard").text
        assert f'<option value="{project["id"]}"' in body
        assert "campaign picker" in body


# ---------------------------------------------------------------------------------------------
# authorisation
# ---------------------------------------------------------------------------------------------

class TestAuthorisation:

    def test_the_overview_is_readable_by_a_viewer(self):
        """A blocked project nobody can see is a project nobody unblocks."""
        user = make_user("viewer")
        response = client_for(user).get("/admin/video")
        assert response.status_code == 200
        assert "Video pipeline" in response.text

    def test_a_viewer_cannot_start_a_project(self):
        """The research stage calls a paid model immediately, so creation is `editor`."""
        user = make_user("viewer")
        response = client_for(user).post("/admin/video/new",
                                         data={"topic": "t", "pillar": "educational"},
                                         follow_redirects=False)
        assert response.status_code == 403
        assert one("SELECT count(*) AS n FROM video_projects WHERE org_id = %s",
                   (user["org_id"],))["n"] == 0

    @pytest.mark.parametrize("suffix", ["retry", "narration", "cancel"])
    def test_a_viewer_cannot_act_on_a_project(self, suffix):
        user = make_user("viewer")
        project = insert_project(user["org_id"])
        response = client_for(user).post(f"/admin/video/{project['id']}/{suffix}",
                                         data={"stage": "script", "narration": "x " * 500},
                                         follow_redirects=False)
        assert response.status_code == 403
        assert one("SELECT status FROM video_projects WHERE id = %s",
                   (project["id"],))["status"] == "queued"

    def test_a_signed_out_visitor_is_sent_to_sign_in(self):
        response = TestClient(main.app).get("/admin/video", follow_redirects=False)
        assert response.status_code == 303
        assert "/login" in response.headers["location"]

    def test_the_declared_minimums_are_the_intended_ones(self):
        """Pinned per path. `test_prop_route_roles` proves the declared minimum is *enforced*;
        it cannot know which minimum is right, so the floors live here."""
        from growth_api.app.auth import ROLE_RANK

        def declared(path, method):
            for route in flat_routes(main.app):
                if getattr(route, "path", None) == path and method in (route.methods or set()):
                    for dep in _all_deps(route):
                        call = getattr(dep, "call", None)
                        if getattr(call, "__qualname__", "").startswith("require_role."):
                            for cell in getattr(call, "__closure__", None) or ():
                                if (isinstance(cell.cell_contents, str)
                                        and cell.cell_contents in ROLE_RANK):
                                    return cell.cell_contents
            return None

        assert declared("/admin/video", "GET") == "viewer"
        assert declared("/admin/video/{project_id}", "GET") == "viewer"
        assert declared("/admin/video/new", "POST") == "editor"
        assert declared("/admin/video/{project_id}/retry", "POST") == "editor"
        assert declared("/admin/video/{project_id}/narration", "POST") == "editor"
        assert declared("/admin/video/{project_id}/cancel", "POST") == "editor"


def _all_deps(route):
    found, stack = [], list(getattr(getattr(route, "dependant", None), "dependencies", []) or [])
    while stack:
        dep = stack.pop()
        found.append(dep)
        stack.extend(getattr(dep, "dependencies", []) or [])
    return found


# ---------------------------------------------------------------------------------------------
# org scoping
# ---------------------------------------------------------------------------------------------

class TestOrgScoping:

    def test_another_orgs_project_is_not_listed(self):
        mine = make_user("admin")
        theirs = make_user("admin")
        insert_project(theirs["org_id"], title="Not yours")
        body = client_for(mine).get("/admin/video").text
        assert "Not yours" not in body

    def test_another_orgs_project_detail_is_a_404_not_a_403(self):
        """404 rather than 403 on purpose: a different status code would confirm the row is
        there, which is the same disclosure the scoping is meant to prevent."""
        mine = make_user("admin")
        theirs = make_user("admin")
        project = insert_project(theirs["org_id"])
        response = client_for(mine).get(f"/admin/video/{project['id']}")
        assert response.status_code == 404

    def test_a_missing_project_is_a_404(self):
        user = make_user("admin")
        assert client_for(user).get("/admin/video/99999999").status_code == 404

    @pytest.mark.parametrize("suffix,data", [
        ("retry", {"stage": "script"}),
        ("narration", {"narration": "words " * 100}),
        ("cancel", {}),
    ])
    def test_actions_on_another_orgs_project_are_refused(self, suffix, data):
        """The scope check is in every action, not only in the page that links to them. A POST
        is reachable without the page."""
        mine = make_user("admin")
        theirs = make_user("admin")
        project = insert_project(theirs["org_id"])
        response = client_for(mine).post(f"/admin/video/{project['id']}/{suffix}", data=data,
                                          follow_redirects=False)
        assert response.status_code == 404
        assert one("SELECT status FROM video_projects WHERE id = %s",
                   (project["id"],))["status"] == "queued"


# ---------------------------------------------------------------------------------------------
# operator actions
# ---------------------------------------------------------------------------------------------

class TestOperatorActions:

    def test_a_stage_can_be_re_run(self):
        user = make_user("editor")
        project = insert_project(user["org_id"], stage="render", status="blocked")
        response = client_for(user).post(f"/admin/video/{project['id']}/retry",
                                          data={"stage": "script"}, follow_redirects=False)
        assert response.status_code == 303
        row = one("SELECT * FROM video_projects WHERE id = %s", (project["id"],))
        assert row["stage"] == "script"
        assert row["status"] == "queued"
        assert row["last_error"] is None
        assert one("SELECT * FROM jobs WHERE idempotency_key = %s",
                   (f"video:{project['id']}:script",)) is not None

    def test_a_terminal_stage_cannot_be_re_run(self):
        """`review` and `done` are terminal and `video.retry_stage` raises on them. The route
        has to turn that into a message rather than a 500, because the stage name arrives in a
        form field and a crafted POST should not be an error page."""
        user = make_user("editor")
        project = insert_project(user["org_id"], stage="render", status="blocked")
        response = client_for(user).post(f"/admin/video/{project['id']}/retry",
                                          data={"stage": "review"}, follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        row = one("SELECT * FROM video_projects WHERE id = %s", (project["id"],))
        assert row["stage"] == "render", "a refused re-run must not move the stage pointer"

    def test_an_unknown_stage_is_refused(self):
        user = make_user("editor")
        project = insert_project(user["org_id"])
        response = client_for(user).post(f"/admin/video/{project['id']}/retry",
                                          data={"stage": "../../etc/passwd"},
                                          follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    def test_narration_is_saved_and_sent_back_through_compliance(self):
        """The important half is the second one. An edit does not mark the project compliant:
        the new text re-runs the compliance stage, so an edit that removes one blocking phrase
        and introduces another is caught rather than trusted.
        """
        user = make_user("editor")
        project = insert_project(
            user["org_id"], stage="voiceover", status="blocked",
            artefacts='{"script": {"narration": "old text", "sections": []}}')
        new_text = "Position sizing is the part most people skip. " * 20
        response = client_for(user).post(f"/admin/video/{project['id']}/narration",
                                          data={"narration": new_text}, follow_redirects=False)
        assert response.status_code == 303
        row = one("SELECT * FROM video_projects WHERE id = %s", (project["id"],))
        assert row["artefacts"]["script"]["narration"].startswith("Position sizing")
        assert row["stage"] == "compliance", "the edit must re-enter the pipeline at compliance"
        assert row["status"] == "queued"
        assert one("SELECT * FROM jobs WHERE idempotency_key = %s",
                   (f"video:{project['id']}:compliance",)) is not None

    def test_an_empty_narration_changes_nothing(self):
        """Refused at the route rather than in the pipeline: `edit_narration` would store the
        empty string and the compliance stage would then block on a script that is not there,
        which is a confusing way to learn you submitted a blank form."""
        user = make_user("editor")
        project = insert_project(user["org_id"], stage="voiceover",
                                 artefacts='{"script": {"narration": "keep me"}}')
        response = client_for(user).post(f"/admin/video/{project['id']}/narration",
                                          data={"narration": "  \n "}, follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        row = one("SELECT * FROM video_projects WHERE id = %s", (project["id"],))
        assert row["artefacts"]["script"]["narration"] == "keep me"
        assert row["stage"] == "voiceover"

    def test_cancelling_stops_the_project_and_its_queued_jobs(self):
        user = make_user("editor")
        project = insert_project(user["org_id"])
        jobs.enqueue("video_render", {"project_id": project["id"]}, org_id=user["org_id"],
                     idempotency_key=f"video:{project['id']}:render")
        response = client_for(user).post(f"/admin/video/{project['id']}/cancel",
                                          follow_redirects=False)
        assert response.status_code == 303
        assert one("SELECT status FROM video_projects WHERE id = %s",
                   (project["id"],))["status"] == "cancelled"
        assert one("SELECT status FROM jobs WHERE idempotency_key = %s",
                   (f"video:{project['id']}:render",))["status"] == "cancelled"

    def test_cancelling_keeps_the_artefacts(self):
        """Stated because the reason a project was cancelled is usually visible in what it had
        already produced, so deleting on cancel would destroy the evidence."""
        user = make_user("editor")
        project = insert_project(user["org_id"],
                                 artefacts='{"script": {"narration": "evidence"}}')
        client_for(user).post(f"/admin/video/{project['id']}/cancel")
        row = one("SELECT * FROM video_projects WHERE id = %s", (project["id"],))
        assert row["artefacts"]["script"]["narration"] == "evidence"

    def test_actions_are_audited(self):
        user = make_user("editor")
        project = insert_project(user["org_id"])
        client = client_for(user)
        client.post(f"/admin/video/{project['id']}/retry", data={"stage": "script"})
        client.post(f"/admin/video/{project['id']}/cancel")
        actions = {r["action"] for r in q(
            "SELECT action FROM audit_log WHERE user_id = %s", (user["id"],))}
        assert {"video.stage.retry", "video.project.cancel"} <= actions


# ---------------------------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------------------------

class TestRendering:

    def test_the_overview_renders_with_no_projects(self):
        """The empty state is a real state: a fresh deployment has no projects and the page is
        the first thing an operator opens."""
        user = make_user("admin")
        body = client_for(user).get("/admin/video").text
        assert "No video projects yet" in body
        assert "Start a project" in body

    def test_every_pillar_is_offered(self):
        """The pillar list comes from `video.PILLARS` rather than from a copy in the template,
        so a new pillar reaches the form without anyone editing HTML."""
        user = make_user("admin")
        body = client_for(user).get("/admin/video").text
        for pillar in video.PILLARS:
            assert f'value="{pillar}"' in body, pillar

    def test_only_re_runnable_stages_are_offered(self):
        """Offering `review` or `done` would be offering an error, since `retry_stage` raises
        on them."""
        user = make_user("admin")
        project = insert_project(user["org_id"])
        body = client_for(user).get(f"/admin/video/{project['id']}").text
        assert 'value="script"' in body
        assert 'value="review"' not in body
        assert 'value="done"' not in body

    def test_the_stage_strip_marks_progress(self):
        """Everything before `stage` is done, `stage` itself is pending, everything after has
        not started. The strip is how an operator sees that without reading the event list."""
        user = make_user("admin")
        project = insert_project(user["org_id"], stage="render", status="running")
        strip = videostudio._stage_strip(
            one("SELECT * FROM video_projects WHERE id = %s", (project["id"],)))
        # Counting the completed-cell class, not the word "done": the last stage in
        # `video.STAGES` is itself called `done`, so the substring appears once more than the
        # number of completed stages and an assertion on it would be off by one for every
        # project. Found by this test failing on its first run.
        assert strip.count('"pill ok"') == video.STAGES.index("render")
        assert "running" in strip
        assert "pending" in strip

    def test_a_blocked_project_shows_its_error_and_what_to_do(self):
        user = make_user("admin")
        q("""UPDATE video_projects SET status = 'blocked', last_error = %s WHERE id = %s""",
          ("ffmpeg is not installed on this host", insert_project(user["org_id"])["id"]))
        body = client_for(user).get("/admin/video").text
        assert "ffmpeg is not installed" in body
        assert "Blocked" in body

    def test_blocked_and_failed_are_explained_differently(self):
        """They look equally alarming and need opposite responses: a failed stage retries on its
        own, a blocked one waits for a person."""
        assert "retry will not fix" in videostudio.STATUS_HELP["blocked"]
        assert "retries with backoff" in videostudio.STATUS_HELP["failed"]

    def test_the_detail_page_renders_every_artefact_section(self):
        user = make_user("admin")
        project = insert_project(user["org_id"], stage="review", status="awaiting_review",
                                 artefacts="""{
            "research": {"topic": "Overfitting", "audience": "retail quants"},
            "script": {"narration": "spoken words here",
                       "sections": [{"label": "Hook", "broll": "charts", "overlay": "90%"}]},
            "compliance_warnings": ["mentions returns"],
            "voiceover": {"duration_s": 612.4},
            "broll": {"clips": [{"query": "candlestick chart", "provider": "pexels"}],
                      "source": "pexels", "note": "3 pexels clip(s)."},
            "seo": {"title": "Why your backtest lies", "description": "A hook line.",
                    "tags": ["backtesting", "quant"]}
        }""")
        body = client_for(user).get(f"/admin/video/{project['id']}").text
        assert "Overfitting" in body
        assert "Hook" in body and "charts" in body
        assert "mentions returns" in body
        assert "candlestick chart" in body
        assert "Why your backtest lies" in body
        assert "backtesting" in body
        assert "spoken words here" in body

    def test_an_unrecognised_artefact_key_is_still_visible(self):
        """Every artefact is dumped as JSON as well as rendered structurally, so a stage that
        starts emitting something new is visible before anyone writes a renderer for it. A
        pipeline under development is the normal case, not the exception.
        """
        user = make_user("admin")
        project = insert_project(
            user["org_id"],
            artefacts='{"research": {"brand_new_key": "surprising value"}}')
        body = client_for(user).get(f"/admin/video/{project['id']}").text
        assert "brand_new_key" in body
        assert "surprising value" in body

    def test_rendered_assets_link_into_the_media_library(self):
        """Linking rather than re-rendering: the library already knows how to show an asset and
        a second renderer here would be a second thing to keep correct."""
        user = make_user("admin")
        asset = one("""INSERT INTO media_assets
                         (org_id, kind, filename, mime, bytes, sha256, storage_key)
                       VALUES (%s,'video','main.mp4','video/mp4',10,%s,%s) RETURNING *""",
                    (user["org_id"], secrets.token_hex(32), f"vid/{secrets.token_hex(6)}.mp4"))
        project = insert_project(user["org_id"])
        q("UPDATE video_projects SET main_asset_id = %s WHERE id = %s",
          (asset["id"], project["id"]))
        body = client_for(user).get(f"/admin/video/{project['id']}").text
        assert f'/admin/media/{asset["id"]}"' in body
        assert f'/admin/media/{asset["id"]}/download' in body

    def test_a_project_with_no_assets_says_none_rather_than_linking_nowhere(self):
        user = make_user("admin")
        project = insert_project(user["org_id"])
        body = client_for(user).get(f"/admin/video/{project['id']}").text
        assert "Main cut: none" in body

    def test_the_jobs_table_finds_jobs_through_the_idempotency_key(self):
        """The page needs no extra column: `video._queue` derives the key as
        `video:{id}:{stage}`, and reading jobs back through the same derivation means the page
        cannot disagree with the queue about which job belongs to which project."""
        user = make_user("admin")
        project = insert_project(user["org_id"])
        jobs.enqueue("video_broll", {"project_id": project["id"]}, org_id=user["org_id"],
                     idempotency_key=f"video:{project['id']}:broll")
        body = client_for(user).get(f"/admin/video/{project['id']}").text
        assert "video_broll" in body

    def test_the_capability_panel_reports_the_render_host(self):
        user = make_user("admin")
        body = client_for(user).get("/admin/video").text
        for capability in video.capabilities():
            assert capability in body, capability

    def test_the_page_is_in_the_sidebar_for_a_viewer(self):
        user = make_user("viewer")
        body = client_for(user).get("/admin/video").text
        assert 'href="/admin/video"' in body

    def test_the_nav_entry_is_declared_once(self):
        """The video studio is one tab of the Create stage of the content workspace."""
        from growth_api.app import workspace
        tabs = [t for s in workspace.STAGES for t in s.tabs if t.href == "/admin/video"]
        assert len(tabs) == 1
        assert tabs[0].min_role == "viewer"
        assert workspace.locate("/admin/video")[0].key == "create"


# ---------------------------------------------------------------------------------------------
# the worker warning
# ---------------------------------------------------------------------------------------------

class TestWorkerWarning:
    """The heavy stages run on the media worker, not on the API.

    On a deployment that sets `JOB_EXCLUDE_KINDS=heavy` with no worker container running, every
    project silently stops at the voiceover stage. The warning is computed from the queue rather
    than from the environment variable on purpose: configuration can claim a worker exists, and
    only a job that has been queued for an hour proves one does not.
    """

    def test_the_heavy_kinds_come_from_the_job_registry(self):
        """Derived, not retyped, so adding a heavy video stage cannot leave this behind."""
        assert set(videostudio.HEAVY_VIDEO_KINDS) == {
            k for k in jobs.HEAVY_KINDS if k.startswith("video_")}
        assert "video_render" in videostudio.HEAVY_VIDEO_KINDS

    def test_a_freshly_queued_heavy_job_is_not_a_warning(self):
        """Otherwise the page would cry wolf on every normal render."""
        user = make_user("admin")
        project = insert_project(user["org_id"])
        jobs.enqueue("video_render", {"project_id": project["id"]}, org_id=user["org_id"],
                     idempotency_key=f"video:{project['id']}:render")
        assert videostudio.stalled_heavy_jobs(user["org_id"]) is None
        assert "not being picked up" not in client_for(user).get("/admin/video").text

    def test_a_long_queued_heavy_job_is_reported(self):
        user = make_user("admin")
        project = insert_project(user["org_id"])
        jobs.enqueue("video_render", {"project_id": project["id"]}, org_id=user["org_id"],
                     idempotency_key=f"video:{project['id']}:render")
        q("""UPDATE jobs SET created_at = now() - interval '3 hours'
              WHERE idempotency_key = %s""", (f"video:{project['id']}:render",))
        stalled = videostudio.stalled_heavy_jobs(user["org_id"])
        assert stalled is not None
        assert stalled["kind"] == "video_render"
        body = client_for(user).get("/admin/video").text
        assert "not being picked up" in body
        assert "media worker" in body

    def test_a_long_queued_light_job_is_not_reported(self):
        """Only the heavy kinds need a worker. A slow research job is a different problem and
        reporting it as a missing worker would send an operator to the wrong place."""
        user = make_user("admin")
        project = insert_project(user["org_id"])
        jobs.enqueue("video_research", {"project_id": project["id"]}, org_id=user["org_id"],
                     idempotency_key=f"video:{project['id']}:research")
        q("""UPDATE jobs SET created_at = now() - interval '3 hours'
              WHERE idempotency_key = %s""", (f"video:{project['id']}:research",))
        assert videostudio.stalled_heavy_jobs(user["org_id"]) is None

    def test_another_orgs_stalled_job_is_not_reported(self):
        mine = make_user("admin")
        theirs = make_user("admin")
        project = insert_project(theirs["org_id"])
        jobs.enqueue("video_render", {"project_id": project["id"]}, org_id=theirs["org_id"],
                     idempotency_key=f"video:{project['id']}:render")
        q("""UPDATE jobs SET created_at = now() - interval '3 hours'
              WHERE idempotency_key = %s""", (f"video:{project['id']}:render",))
        assert videostudio.stalled_heavy_jobs(mine["org_id"]) is None


# ---------------------------------------------------------------------------------------------
# small helpers whose failure modes matter
# ---------------------------------------------------------------------------------------------

class TestHelpers:

    @pytest.mark.parametrize("project,expected", [
        ({"main_asset_id": None, "shorts": 0}, "no"),
        ({"main_asset_id": 5, "shorts": 0}, "yes"),
        ({"main_asset_id": 5, "shorts": 2}, "yes +2 short"),
    ])
    def test_rendered_summarises_the_output(self, project, expected):
        assert videostudio._rendered(project) == expected

    def test_an_empty_artefact_renders_nothing_rather_than_an_empty_block(self):
        assert videostudio._json_block("x", {}) == ""
        assert videostudio._json_block("x", None) == ""
        assert videostudio._json_block("x", []) == ""

    def test_a_json_block_survives_a_value_json_cannot_encode(self):
        """Artefacts come from a model and from `probe_media`; a renderer that raised on an
        unexpected type would take the whole page down with it."""
        class Odd:
            def __repr__(self):
                return "<odd>"

        assert "odd" in videostudio._json_block("x", {"k": Odd()})

    def test_flash_text_is_escaped(self):
        """The flash text arrives in a query parameter, so it is attacker-influenced."""
        user = make_user("admin")
        body = client_for(user).get("/admin/video?error=<script>alert(1)</script>").text
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body

    @pytest.mark.parametrize("seconds,expected", [
        (30, "30s"), (600, "10m"), (7200, "2h"), (200000, "2d"), (None, ""),
    ])
    def test_ago_reads_as_a_duration(self, seconds, expected):
        assert videostudio._ago(seconds) == expected
