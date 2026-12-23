"""Content Studio: one brief, one production run, many outputs.

These cover the seam the audit found broken (docs/crypto-news/CONTENT_STUDIO_AUDIT.md): a story
reaching the Create stage, several formats produced from one brief under one run id, per-output
state instead of "a job was queued", retry that refuses to duplicate, and the organisation
isolation that the draft path did not have.

No live model and no live feed: `llm.draft_content` and `llm.complete_json` are stubbed, and the
destination-bound path is exercised through `autopilot.run_once`, which only writes a plan row.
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

from growth_api.app import auth, content_orchestrator as orch, jobs, llm, main, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_TAG = secrets.token_hex(4)
SAFE_BODY = ("Backtests lie when fees and slippage are ignored. Model both before trusting a "
             "curve. Not investment advice.")


@pytest.fixture(scope="module")
def world():
    migrate.run()
    orgs = {}
    for key in ("a", "b"):
        orgs[key] = one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING id",
                        (f"Studio {key} {_TAG}", f"studio-{key}-{_TAG}"))["id"]

    def user(org_id: int, role: str):
        u = one("""INSERT INTO users (email, name, role, active, org_id)
                   VALUES (%s,%s,%s,true,%s) RETURNING id, email, name, role, org_id""",
                (f"{role}-{org_id}-{_TAG}@x.test", f"{role} {org_id}", role, org_id))
        token = secrets.token_urlsafe(32)
        q("INSERT INTO sessions (token_hash, user_id, expires_at) "
          "VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), u["id"]))
        client = TestClient(main.app)
        client.cookies.set(auth.SESSION_COOKIE, token)
        return u, client

    admin_a, client_a = user(orgs["a"], "admin")
    viewer_a, client_viewer_a = user(orgs["a"], "viewer")
    admin_b, client_b = user(orgs["b"], "admin")
    yield {"org_a": orgs["a"], "org_b": orgs["b"], "admin_a": admin_a, "admin_b": admin_b,
           "viewer_a": viewer_a, "client_a": client_a, "client_b": client_b,
           "client_viewer_a": client_viewer_a}
    from tests._news_cleanup import purge
    purge(orgs.values())


@pytest.fixture(autouse=True)
def stub_model(monkeypatch):
    """No routine test may call a model."""
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, channel, angle=None, instruction=None:
                        {"title": f"{channel}: draft", "body": SAFE_BODY})
    monkeypatch.setattr(llm, "complete_json",
                        lambda prompt, channel=None, task=None:
                        {"title": "Article", "body": SAFE_BODY})


def story(org_id: int, *, title: str = "", verification: str = "verified",
          status: str = "active") -> int:
    return one("""INSERT INTO crypto_news_stories
                    (org_id, primary_title, summary, category, verification_status, status,
                     trend_score, relevance_score, asset_symbols, independent_source_count)
                  VALUES (%s,%s,%s,'Bitcoin',%s,%s,72.5,81.0,'{BTC}',3) RETURNING id""",
               (org_id, title or f"A spot ETF decision {_TAG}",
                "A regulator published its decision today, reported by three outlets.",
                verification, status))["id"]


def run_outputs(run_id: int):
    return q("SELECT * FROM content_run_outputs WHERE run_id = %s ORDER BY id", (run_id,))


# ------------------------------------------------------------------ source handoff

class TestSourceHandoff:
    def test_a_story_opens_in_content_studio_with_its_brief_prefilled(self, world):
        sid = story(world["org_a"], title=f"Exchange outage hits futures {_TAG}")
        page = world["client_a"].get(
            f"/admin/pipeline/create?source_type=crypto_news&source_id={sid}").text
        assert f"Exchange outage hits futures {_TAG}" in page
        assert f"/admin/crypto-news/stories/{sid}" in page
        # The brief is prefilled from the story, and the source travels with the form.
        assert 'name=source_type value="crypto_news"' in page
        assert f'name=source_id value="{sid}"' in page
        assert "Systematic and algorithmic crypto traders" in page

    def test_an_unknown_story_is_refused_and_the_page_still_works(self, world):
        page = world["client_a"].get(
            "/admin/pipeline/create?source_type=crypto_news&source_id=99999999").text
        assert "was not found" in page
        assert "name=topic" in page  # a typed topic still works

    def test_another_organisations_story_reads_exactly_like_a_missing_one(self, world):
        sid = story(world["org_b"])
        page = world["client_a"].get(
            f"/admin/pipeline/create?source_type=crypto_news&source_id={sid}").text
        assert "was not found" in page
        with pytest.raises(orch.RunError):
            orch.resolve_source(world["org_a"], "crypto_news", sid)

    def test_a_disputed_story_cannot_start_a_run(self, world):
        sid = story(world["org_a"], verification="disputed")
        with pytest.raises(orch.RunError):
            orch.create_content_run(org_id=world["org_a"], user=world["admin_a"],
                                    source_type="crypto_news", source_id=sid,
                                    formats=["article"])

    def test_an_archived_story_cannot_start_a_run(self, world):
        sid = story(world["org_a"], verification="archived")
        with pytest.raises(orch.RunError):
            orch.create_content_run(org_id=world["org_a"], user=world["admin_a"],
                                    source_type="crypto_news", source_id=sid,
                                    formats=["article"])


# ------------------------------------------------------------------ unified production

class TestUnifiedProduction:
    def test_one_brief_makes_an_article_and_several_channel_drafts_in_one_run(self, world):
        sid = story(world["org_a"])
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], source_type="crypto_news",
            source_id=sid, formats=["article", "text"], channels=["x", "linkedin"],
            brief={"tone": "Measured"})
        run = detail["run"]
        outs = run_outputs(run["id"])
        assert {(o["format"], o["channel"]) for o in outs} == {
            ("article", "blog"), ("text", "x"), ("text", "linkedin")}
        # Every output belongs to the one run, and the run knows how many it owes.
        assert all(o["run_id"] == run["id"] for o in outs)
        assert run["requested_outputs"] == 3
        # The brief the operator edited is stored; the story's evidence is snapshotted separately.
        assert run["editorial_brief"]["tone"] == "Measured"
        src = one("SELECT * FROM content_run_sources WHERE run_id = %s", (run["id"],))
        assert src["source_id"] == sid
        assert src["evidence_snapshot"]["verification_status"] == "verified"

    def test_a_video_output_starts_the_existing_pipeline_at_its_first_stage(self, world):
        sid = story(world["org_a"])
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], source_type="crypto_news",
            source_id=sid, formats=["video"],
            video_settings={"length": "short", "approve_script": True})
        out = run_outputs(detail["run"]["id"])[0]
        assert out["generated_asset_type"] == "video_project"
        project = one("SELECT * FROM video_projects WHERE id = %s",
                      (out["generated_asset_id"],))
        # The existing pipeline, at its own first stage, with the run and story on the project.
        assert project["stage"] == "research" and project["status"] == "queued"
        assert project["content_run_id"] == detail["run"]["id"]
        assert project["artefacts"]["crypto_news"]["story_id"] == str(sid)
        assert project["artefacts"]["content_run_id"] == detail["run"]["id"]

    def test_every_output_keeps_the_source_provenance(self, world):
        sid = story(world["org_a"])
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], source_type="crypto_news",
            source_id=sid, formats=["article"])
        for out in run_outputs(detail["run"]["id"]):
            jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
        out = run_outputs(detail["run"]["id"])[0]
        prov = orch.run_for_asset("draft", int(out["generated_asset_id"]), world["org_a"])
        assert prov is not None and prov["source_id"] == sid
        assert prov["evidence_snapshot"]["headline"]

    def test_a_run_without_anything_to_make_is_refused(self, world):
        with pytest.raises(orch.RunError):
            orch.create_content_run(org_id=world["org_a"], user=world["admin_a"],
                                    formats=[])  # nothing chosen at all

    def test_text_with_no_destination_and_no_channel_still_drafts(self, world):
        """Generation never depends on a connected account: a bare text request drafts the
        default platforms for review instead of producing nothing."""
        detail = orch.create_content_run(org_id=world["org_a"], user=world["admin_a"],
                                         topic=f"Fees matter {_TAG}", formats=["text"])
        assert sorted(o["channel"] for o in detail["outputs"]) == sorted(
            orch.DEFAULT_TEXT_CHANNELS)

    def test_a_viewer_cannot_start_a_run_but_an_editor_can(self, world):
        """The floor is an editor, matching the Crypto News API, which editors use today. The
        Create page keeps its own stricter `require_admin`."""
        with pytest.raises(orch.RunError):
            orch.create_content_run(org_id=world["org_a"], user=world["viewer_a"],
                                    topic="x", formats=["article"])
        editor = one("""INSERT INTO users (email, name, role, active, org_id)
                        VALUES (%s,'Ed','editor',true,%s) RETURNING id, email, name, role,
                                org_id""",
                     (f"ed-{_TAG}@x.test", world["org_a"]))
        detail = orch.create_content_run(org_id=world["org_a"], user=editor,
                                         topic="Editors may generate", formats=["article"])
        assert detail["run"]["created_by"] == editor["id"]


# ------------------------------------------------------------------ async lifecycle

class TestAsyncLifecycle:
    def test_a_slow_output_is_queued_not_generated_inside_the_request(self, world):
        """The defect this fixes: the news path made one model call per channel inside one HTTP
        request. Copy outputs must be queued; only the row-insert ones start inline."""
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Fees and slippage",
            formats=["article"])
        out = run_outputs(detail["run"]["id"])[0]
        assert out["status"] == "pending" and out["job_id"]
        job = one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))
        assert job["kind"] == "content_output_generate" and job["status"] == "queued"

        jobs.run_one(dict(job))
        out = run_outputs(detail["run"]["id"])[0]
        assert out["status"] == "needs_review"
        assert out["generated_asset_type"] == "draft" and out["generated_asset_id"]
        run = one("SELECT * FROM content_runs WHERE id = %s", (detail["run"]["id"],))
        assert run["completed_outputs"] == 1 and run["status"] == "completed"

    def test_one_failed_output_keeps_the_others_and_marks_the_run_partial(self, world,
                                                                         monkeypatch):
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Partial failure",
            formats=["text", "article"], channels=["x"])
        outs = run_outputs(detail["run"]["id"])
        assert len(outs) == 2

        # The first output's generator explodes; the second must still be produced.
        boom = [o for o in outs if o["channel"] == "x"][0]
        other = [o for o in outs if o["channel"] == "blog"][0]
        real = orch._generate_draft

        def fail_for_x(run, output):
            if output["channel"] == "x":
                raise RuntimeError("the writer fell over")
            return real(run, output)

        monkeypatch.setattr(orch, "_generate_draft", fail_for_x)
        for o in (boom, other):
            jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (o["job_id"],))))

        after = {o["id"]: o for o in run_outputs(detail["run"]["id"])}
        assert after[boom["id"]]["status"] == "failed"
        assert "fell over" in after[boom["id"]]["error_message"]
        assert after[other["id"]]["status"] == "needs_review"
        run = one("SELECT * FROM content_runs WHERE id = %s", (detail["run"]["id"],))
        assert run["status"] == "partial"
        assert run["completed_outputs"] == 1 and run["failed_outputs"] == 1

    def test_a_failed_output_can_be_retried_and_a_finished_one_cannot(self, world, monkeypatch):
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Retry me",
            formats=["article"])
        out = run_outputs(detail["run"]["id"])[0]
        monkeypatch.setattr(orch, "_generate_draft",
                            lambda run, output: (_ for _ in ()).throw(RuntimeError("nope")))
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
        assert run_outputs(detail["run"]["id"])[0]["status"] == "failed"

        monkeypatch.undo()
        monkeypatch.setattr(llm, "draft_content",
                            lambda topic, channel, angle=None, instruction=None:
                            {"title": "t", "body": SAFE_BODY})
        monkeypatch.setattr(llm, "complete_json",
                            lambda prompt, channel=None, task=None:
                            {"title": "Article", "body": SAFE_BODY})
        job = orch.retry_output(int(out["id"]), world["org_a"], world["admin_a"])
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (job["id"],))))
        done = run_outputs(detail["run"]["id"])[0]
        assert done["status"] == "needs_review" and done["generated_asset_id"]

        # Retrying a finished output would make a second copy, so it is refused.
        with pytest.raises(orch.RunError):
            orch.retry_output(int(out["id"]), world["org_a"], world["admin_a"])

    def test_a_repeated_submit_does_not_make_a_second_copy(self, world):
        """The slot constraint, not a guess: the same (run, format, channel) cannot exist twice."""
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Double click",
            formats=["article"])
        run_id = detail["run"]["id"]
        dup = one("""INSERT INTO content_run_outputs (org_id, run_id, format, channel, status)
                     VALUES (%s,%s,'article','blog','pending')
                     ON CONFLICT ON CONSTRAINT content_run_outputs_slot DO NOTHING
                     RETURNING id""", (world["org_a"], run_id))
        assert dup is None
        assert len(run_outputs(run_id)) == 1

    def test_an_output_whose_run_vanished_fails_cleanly(self, world):
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Orphan",
            formats=["article"])
        out = run_outputs(detail["run"]["id"])[0]
        job = one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))
        q("UPDATE content_runs SET status = 'cancelled' WHERE id = %s", (detail["run"]["id"],))
        jobs.run_one(dict(job))
        assert run_outputs(detail["run"]["id"])[0]["status"] == "cancelled"


# ------------------------------------------------------------------ review and isolation

class TestReviewAndIsolation:
    def test_a_generated_draft_is_org_scoped_and_compliance_checked(self, world):
        """`drafts` had no org_id at all before 044, so a draft made from one organisation's
        story was globally visible."""
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Isolation",
            formats=["article"])
        out = run_outputs(detail["run"]["id"])[0]
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
        draft = one("SELECT * FROM drafts WHERE id = %s",
                    (run_outputs(detail["run"]["id"])[0]["generated_asset_id"],))
        assert draft["org_id"] == world["org_a"]
        assert draft["content_run_id"] == detail["run"]["id"]
        assert draft["compliance"] is not None  # common.save_draft ran the gate

    def test_copy_that_fails_compliance_is_blocked_not_called_a_failure(self, world,
                                                                       monkeypatch):
        monkeypatch.setattr(llm, "complete_json",
                            lambda prompt, channel=None, task=None:
                            {"title": "Guaranteed", "body": "Guaranteed 300% returns every month."})
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Bad copy",
            formats=["article"])
        out = run_outputs(detail["run"]["id"])[0]
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
        after = run_outputs(detail["run"]["id"])[0]
        # The draft exists and an editor can rewrite it; that is not a generation failure.
        assert after["status"] == "compliance_blocked"
        assert after["generated_asset_id"]
        assert one("SELECT status FROM drafts WHERE id = %s",
                   (after["generated_asset_id"],))["status"] == "rejected"

    def test_a_run_from_another_organisation_is_not_readable(self, world):
        detail = orch.create_content_run(
            org_id=world["org_b"], user=world["admin_b"], topic="Org B only",
            formats=["article"])
        assert orch.run_detail(int(detail["run"]["id"]), world["org_a"]) is None
        assert orch.run_detail(int(detail["run"]["id"]), world["org_b"]) is not None
        with pytest.raises(orch.RunError):
            orch.retry_output(int(run_outputs(detail["run"]["id"])[0]["id"]),
                              world["org_a"], world["admin_a"])

    def test_the_create_page_shows_each_output_state_and_a_retry_only_when_failed(self, world,
                                                                                  monkeypatch):
        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Dashboard",
            formats=["article"])
        out = run_outputs(detail["run"]["id"])[0]
        monkeypatch.setattr(orch, "_generate_draft",
                            lambda run, output: (_ for _ in ()).throw(RuntimeError("broke")))
        jobs.run_one(dict(one("SELECT * FROM jobs WHERE id = %s", (out["job_id"],))))
        page = world["client_a"].get("/admin/pipeline/create").text
        assert f"Run #{detail['run']['id']}" in page
        assert "Failed" in page and "broke" in page
        assert f"/admin/pipeline/output/{out['id']}/retry" in page

    def test_a_destination_output_is_reconciled_onto_the_item_autopilot_filed(self, world,
                                                                               monkeypatch):
        """The carry-over from the last report: drive autopilot to completion and prove
        `_reconcile_plan` re-points the output at the `social_content_items` row, rather than
        leaving it at the plan."""
        from cryptography.fernet import Fernet

        from growth_api.app import autopilot, publishing, social

        from tests.test_social_meta import make_destination

        q("UPDATE organisations SET auto_publish_enabled = false WHERE id = %s",
          (world["org_a"],))
        # Destination secrets are encrypted at rest, so creating one needs the key.
        monkeypatch.setenv("SOCIAL_SECRET_KEY", Fernet.generate_key().decode())
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
        social.register()
        dest = make_destination(world["admin_a"], platform="telegram", external="@vq",
                                name="VQ channel", org_id=world["org_a"])

        detail = orch.create_content_run(
            org_id=world["org_a"], user=world["admin_a"], topic="Fees and slippage",
            formats=["text"], destination_ids=[int(dest["id"])])
        out = run_outputs(detail["run"]["id"])[0]
        # Started in the request: a plan exists and the output points at it.
        assert out["status"] == "generating"
        assert out["generated_asset_type"] == "autopilot_plan" and out["generated_asset_id"]

        # Run autopilot's own job to completion.
        plan_id = int(out["generated_asset_id"])
        result = autopilot.run_plan(plan_id)
        assert result.get("item_id"), result

        moved = orch.reconcile_run(int(detail["run"]["id"]))
        assert moved == 1
        after = run_outputs(detail["run"]["id"])[0]
        assert after["generated_asset_type"] == "content_item"
        assert int(after["generated_asset_id"]) == int(result["item_id"])
        assert after["status"] == "needs_review"
        # The item knows which run produced it, so the Review inbox can show provenance.
        item = publishing.get_item(int(result["item_id"]), world["org_a"])
        assert item["content_run_id"] == detail["run"]["id"]
        run = one("SELECT * FROM content_runs WHERE id = %s", (detail["run"]["id"],))
        assert run["status"] == "completed" and run["completed_outputs"] == 1

    def test_the_story_page_starts_runs_and_still_hands_off(self, world):
        """The story page's Make video / Make carousel / Make posts buttons start the same
        Content Studio production run (evidence, brief, verified promotion) -- they are no
        longer a separate generator, which is why the old test forbade them. The configurable
        path into Content Studio stays one link away."""
        sid = story(world["org_a"])
        page = world["client_a"].get(f"/admin/crypto-news/stories/{sid}").text
        assert f"/admin/pipeline/create?source_type=crypto_news&amp;source_id={sid}" in page
        assert f"/admin/crypto-news/stories/{sid}/create-content" in page
        assert f"/admin/crypto-news/stories/{sid}/create-video" in page
