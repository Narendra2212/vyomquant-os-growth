"""Provenance on every stored asset, and one place to read creative spend from.

TWO GAPS, BOTH OF THE SAME SHAPE: A FEATURE THAT RETURNED NOTHING INSTEAD OF FAILING.

**Provenance.** `media_assets.provider` drives the library's filter and
`media.PROVIDER_LABELS` advertises eight values for it. Only three of the seven writers set it,
so "Uploaded content", "Veo footage" and "FFmpeg renders" each matched zero rows. Nothing threw;
the filter just returned an empty list, which an operator reads as "there are none" rather than
"this filter is broken". These tests assert the stamp at each writer, because the only thing that
makes a provenance filter trustworthy is that every writer participates.

**Spend.** `/admin/creative/usage` aggregated `creative_provider_usage` alone, while Veo spend
is recorded in `veo_usage_events`. Same failure shape: the page rendered, the totals were
confident, and the single most expensive provider was missing from all of them. Migration 020
adds `creative_usage_all` and the dashboard reads that.

WHAT THE SPEND TESTS ARE REALLY PROTECTING. Not the rendering -- the arithmetic. A budget is
compared against `month_to_date_estimate`, and that function read the bare table too, so a Veo
ceiling could never be reached: the limit was real and the spend it compared against was always
zero. `test_a_veo_budget_can_actually_be_reached` is the assertion that matters most in this
file, because it is the one where being wrong costs money rather than clarity.

AND THE DIRECTION OF ERROR IS PINNED TOO. A union over two tables that both hold veo rows would
double-count, so the view takes veo from `veo_usage_events` and excludes veo from the generic
table. `test_veo_rows_are_counted_once_even_if_both_tables_hold_them` writes to both on purpose
and asserts the total does not double.
"""

import io
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")
os.environ.setdefault("GROWTH_SECRET", "test-secret-test-secret-test-secret")

from fastapi import UploadFile  # noqa: E402

from growth_api.app import auth, creative, media, migrate, storage, video  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def local_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setattr(video, "probe_media",
                        lambda _p: {"width": 1920, "height": 1080, "duration_s": 12.0,
                                    "video_codec": "h264", "audio_codec": "aac", "raw": {}})


def make_org(name="Provenance org"):
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"provorg-{tag}"))["id"]


def make_user(role="admin", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"prov-{tag}@x.test", f"Prov {role}", role, org_id))


# ---------------------------------------------------------------------------------------------
# provenance
# ---------------------------------------------------------------------------------------------

class TestProvenance:

    def test_the_label_vocabulary_and_the_check_constraint_agree(self):
        """`media.PROVIDERS` is what the UI offers and the SQL CHECK is what the column accepts.
        If they drift, the library offers a filter the database would reject on write."""
        allowed = one("""SELECT pg_get_constraintdef(oid) AS def
                           FROM pg_constraint
                          WHERE conname = 'media_assets_provider_check'""")
        assert allowed is not None, "the provider CHECK constraint is missing"
        for provider in media.PROVIDERS:
            assert f"'{provider}'" in allowed["def"], provider
        assert set(media.PROVIDER_LABELS) == set(media.PROVIDERS)

    def test_an_upload_is_stamped_as_an_upload(self):
        """The gap that was most visible: every manually uploaded file had provider NULL, so the
        "Uploaded" filter -- the one an operator reaches for first -- matched nothing."""
        user = make_user()
        upload = UploadFile(filename="hand-made.mp4", file=io.BytesIO(FAKE_MP4))
        asset = media.store_upload(upload, org_id=user["org_id"], uploader_id=user["id"])
        assert asset["provider"] == "upload"

    def test_a_pipeline_render_is_stamped_as_a_render(self, tmp_path):
        """The landscape cut, the vertical cut and the thumbnail are all FFmpeg output from the
        same function, so one stamp covers all three."""
        user = make_user()
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar)
                         VALUES (%s,'T','t','educational') RETURNING *""", (user["org_id"],))
        path = tmp_path / "main.mp4"
        path.write_bytes(FAKE_MP4)
        asset = video._store_asset(video.Project.load(project["id"]), path,
                                   kind="video", filename="main.mp4")
        assert asset["provider"] == "render"
        assert asset["origin"] == "generated"

    def test_a_thumbnail_from_the_render_stage_is_also_a_render(self, tmp_path):
        user = make_user()
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar)
                         VALUES (%s,'T','t','educational') RETURNING *""", (user["org_id"],))
        path = tmp_path / "thumb.jpg"
        path.write_bytes(b"\xff\xd8\xff" + b"\x00" * 200)
        asset = video._store_asset(video.Project.load(project["id"]), path,
                                   kind="image", filename="thumb.jpg")
        assert asset["provider"] == "render"

    def test_every_provider_the_library_offers_is_reachable_by_the_filter(self):
        """A filter that can never match is worse than a missing filter: it returns an empty
        list, which reads as "none exist" rather than "this is broken".

        Asserted by writing one asset per provider and checking the filter finds it. This is a
        claim about `list_assets`, not about the writers -- the writers are asserted above and
        the two together are what make the filter honest.
        """
        org_id = make_org()
        for provider in media.PROVIDERS:
            one("""INSERT INTO media_assets
                     (org_id, kind, origin, provider, filename, mime, bytes, sha256, storage_key)
                   VALUES (%s,'video','generated',%s,%s,'video/mp4',1,%s,%s) RETURNING *""",
                (org_id, provider, f"{provider}.mp4", secrets.token_hex(32),
                 f"p/{secrets.token_hex(8)}.mp4"))
        for provider in media.PROVIDERS:
            found = media.list_assets(org_id, provider=provider)
            assert len(found) == 1, provider
            assert found[0]["provider"] == provider

    def test_the_writers_that_already_stamped_still_do(self):
        """Guard against a regression in the other direction while adding the missing three."""
        source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        app = os.path.join(source, "growth_api", "app")
        for filename, expected in (("obsdevice.py", "'obs'"),
                                   ("creative.py", "'vizard'"),
                                   ("veostudio.py", "'veo'"),
                                   ("media.py", "'upload'"),
                                   ("video.py", "'render'")):
            with open(os.path.join(app, filename), encoding="utf-8") as fh:
                body = fh.read()
            insert = body[body.index("INSERT INTO media_assets"):]
            assert "provider" in insert[:400], filename
            assert expected in insert[:800], (filename, expected)


# ---------------------------------------------------------------------------------------------
# the unified usage view
# ---------------------------------------------------------------------------------------------

def veo_pack(org_id, user_id, project_id=None):
    return one("""INSERT INTO veo_scene_packs
                    (org_id, project_id, title, requested_by, model, aspect_ratio, scene_count)
                  VALUES (%s,%s,'Pack',%s,'veo-3.1-fast-generate-001','16:9',2)
                  RETURNING *""", (org_id, project_id, user_id))


def veo_event(org_id, pack_id, *, event="completed", seconds=8, cost="1.6000", actor=None):
    return one("""INSERT INTO veo_usage_events
                    (org_id, scene_pack_id, actor_id, event, model, billed_seconds,
                     estimated_cost_usd)
                  VALUES (%s,%s,%s,%s,'veo-3.1-fast-generate-001',%s,%s) RETURNING *""",
               (org_id, pack_id, actor, event, seconds, cost))


class TestUnifiedUsageView:

    def test_the_view_exists(self):
        assert one("SELECT 1 AS ok FROM pg_views WHERE viewname = 'creative_usage_all'")

    def test_generic_usage_rows_appear_unchanged(self):
        org_id = make_org()
        creative.record_usage(org_id=org_id, provider="vizard", operation_type="submitted",
                              units=5, unit="minute", estimated=2.5)
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'vizard'""", (org_id,))
        assert row is not None
        assert float(row["estimated_cost"]) == 2.5
        assert row["unit"] == "minute"
        assert row["source_table"] == "creative_provider_usage"

    def test_veo_spend_appears_in_the_view(self):
        """The gap: this row existed all along and no dashboard query could see it."""
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], seconds=8, cost="1.6000")
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))
        assert row is not None
        assert float(row["estimated_cost"]) == 1.6
        assert float(row["units_consumed"]) == 8
        assert row["unit"] == "second"
        assert row["operation_type"] == "completed"
        assert row["source_table"] == "veo_usage_events"

    def test_a_veo_event_inherits_its_packs_campaign(self):
        """So Veo spend can be attributed on the by-campaign table, which is the only view of
        this data that answers "what did this video cost to make"."""
        user = make_user()
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar)
                         VALUES (%s,'Campaign','t','educational') RETURNING *""",
                      (user["org_id"],))
        pack = veo_pack(user["org_id"], user["id"], project_id=project["id"])
        veo_event(user["org_id"], pack["id"])
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))
        assert row["campaign_id"] == project["id"]

    def test_an_unpriced_veo_event_stays_unpriced_rather_than_becoming_free(self):
        """NULL must survive the projection. A coalesce to zero here would tell an operator a
        paid generation cost nothing, which is the one error this dashboard must not make."""
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], cost=None)
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))
        assert row["estimated_cost"] is None

    def test_a_failed_veo_attempt_is_still_counted(self):
        """A generation that failed after the provider accepted it may still be billed, and the
        question "what did this cost including the attempts that produced nothing" is the whole
        reason `veo_usage_events` is append-only."""
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], event="failed", cost="0.8000")
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))
        assert row["operation_type"] == "failed"
        assert float(row["estimated_cost"]) == 0.8

    def test_an_event_with_no_billed_seconds_reports_no_unit(self):
        """`by_unit` filters on `unit <> ''`, so an event with nothing measured must not appear
        there claiming zero seconds."""
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], event="submitted", seconds=None, cost="1.0000")
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))
        assert row["unit"] == ""
        assert row["units_consumed"] is None

    def test_veo_rows_are_counted_once_even_if_both_tables_hold_them(self):
        """The direction of error that matters.

        `creative_provider_usage.provider` permits 'veo' but nothing writes it. If something
        starts to, a naive union would double the bill. The view takes veo only from
        `veo_usage_events` and excludes veo from the generic table, so the failure mode is a
        missing row rather than a doubled total -- and a missing row is the one that gets
        noticed, because somebody is looking for it.
        """
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], cost="1.6000")
        creative.record_usage(org_id=user["org_id"], provider="veo",
                              operation_type="submitted", units=8, unit="second",
                              estimated=1.6)
        total = one("""SELECT coalesce(sum(estimated_cost), 0) AS t FROM creative_usage_all
                        WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))["t"]
        assert float(total) == 1.6, "veo spend was counted twice"

    def test_a_veo_budget_can_actually_be_reached(self):
        """The assertion where being wrong costs money.

        `month_to_date_estimate` is what a budget is compared against. It read
        `creative_provider_usage`, which never contains veo rows, so Veo month-to-date spend was
        permanently zero and a Veo ceiling could never be hit. The ceiling was real; the number
        it was compared against was not.
        """
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], cost="12.0000")
        veo_event(user["org_id"], pack["id"], cost="8.0000")
        assert creative.month_to_date_estimate(user["org_id"], "veo") == 20.0

    def test_a_veo_budget_refuses_once_the_ceiling_is_passed(self):
        """End to end: the spend the view now reports is the spend the refusal uses."""
        user = make_user()
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], cost="25.0000")
        q("""INSERT INTO creative_budgets (org_id, provider, monthly_usd, enabled)
             VALUES (%s,'veo',20,true)""", (user["org_id"],))
        refusal = creative.budget_refusal(user["org_id"], "veo", None, 1.0)
        assert refusal, "a Veo budget that has been exceeded did not refuse"
        assert "20" in refusal

    def test_veo_spend_is_scoped_to_its_org(self):
        mine = make_user()
        theirs = make_user()
        pack = veo_pack(theirs["org_id"], theirs["id"])
        veo_event(theirs["org_id"], pack["id"], cost="9.0000")
        assert creative.month_to_date_estimate(mine["org_id"], "veo") == 0.0

    def test_an_event_whose_pack_was_deleted_still_counts(self):
        """`scene_pack_id` is ON DELETE CASCADE from the pack, so a deleted pack removes its
        events -- but a pack whose *project* was deleted keeps them with a NULL campaign, and
        the LEFT JOIN must not drop those rows. Spend does not stop having happened."""
        user = make_user()
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar)
                         VALUES (%s,'Doomed','t','educational') RETURNING *""",
                      (user["org_id"],))
        pack = veo_pack(user["org_id"], user["id"], project_id=project["id"])
        veo_event(user["org_id"], pack["id"], cost="4.0000")
        q("DELETE FROM video_projects WHERE id = %s", (project["id"],))
        row = one("""SELECT * FROM creative_usage_all
                      WHERE org_id = %s AND provider = 'veo'""", (user["org_id"],))
        assert row is not None
        assert row["campaign_id"] is None
        assert float(row["estimated_cost"]) == 4.0


# ---------------------------------------------------------------------------------------------
# the dashboard reads the view
# ---------------------------------------------------------------------------------------------

class TestUsageDashboard:

    def test_the_dashboard_queries_the_view_and_not_the_bare_table(self):
        """Read from the source, because the alternative is asserting four aggregates by
        rendering them and hoping each one is the query that changed."""
        source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(source, "growth_api", "app", "creative.py"),
                  encoding="utf-8") as fh:
            body = fh.read()
        page = body[body.index("def usage_page("):body.index("def budget_route(")]
        # `FROM <table>` rather than the bare name: the comment above those queries names the
        # old table to explain why it is no longer read, and an assertion on the bare name would
        # fail on the explanation rather than on the SQL. Found by this test failing on the
        # comment it was written to justify.
        assert "FROM creative_provider_usage" not in page, \
            "a dashboard aggregate still reads the bare table, so it omits Veo spend"
        assert page.count("FROM creative_usage_all") >= 4

    def test_writes_still_go_to_the_real_table(self):
        """A view cannot be the write path. `record_usage` and the rollup must keep naming the
        table, or an insert fails at runtime on a surface nobody exercises in development."""
        source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(source, "growth_api", "app", "creative.py"),
                  encoding="utf-8") as fh:
            body = fh.read()
        assert "INSERT INTO creative_provider_usage" in body
        assert "INSERT INTO creative_usage_all" not in body
        assert "UPDATE creative_usage_all" not in body

    def test_the_page_renders_veo_spend(self):
        import secrets as _s

        from fastapi.testclient import TestClient

        from growth_api.app import main
        user = make_user("admin")
        pack = veo_pack(user["org_id"], user["id"])
        veo_event(user["org_id"], pack["id"], cost="3.5000")
        token = _s.token_urlsafe(32)
        q("""INSERT INTO sessions (token_hash, user_id, expires_at)
             VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
        client = TestClient(main.app)
        client.cookies.set(auth.SESSION_COOKIE, token)
        body = client.get("/admin/creative/usage").text
        assert "veo" in body
        assert "$3.50" in body
