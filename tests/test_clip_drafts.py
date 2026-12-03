"""A stored clip becomes a reviewable draft, once, for free.

THE GAP THIS CLOSES. `vizard_fetch` stored clips and stopped. Nothing carried a clip towards an
audience, so the clipping chain ended one step short of its purpose: this module's own docstring
named `publishing.create_item` as the destination and never called it. The clips were in the
library and no operator action could move them on.

WHY THE COPY IS FREE, AND WHAT THAT COSTS. Vizard already returns a headline and a transcript
per clip, paid for by the submission. Rewriting them with a language model would spend credit
per clip to restate text the system already holds, on a draft a human edits anyway. So the draft
is assembled from the provider's words. The honest consequence is that the body is raw material:
a transcript is speech and speech reads badly as a caption. These tests therefore assert *where
it lands* as carefully as what it says -- `preparing`, behind the approval gate, with the
provenance on the approval trail so a reviewer knows the text is unedited.

THE ASSERTION THAT MATTERS MOST is `test_a_second_draft_of_one_clip_is_refused`, and its
database-level twin. This is reached from a button, so two clicks arriving together would both
pass a read-then-write check. Two drafts of one clip could be separately approved and separately
published, which is how one clip silently becomes two posts.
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

import psycopg  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, creative, main, media, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

TRANSCRIPT = (
    "Most backtests look good because they were fitted to the data they were tested on. "
    "You change one parameter, the equity curve improves, and you keep the change. "
    "Do that twenty times and you have a strategy that describes the past perfectly. "
    "The fix is to hold out a period you never look at until the very end. "
) * 4


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Clip org {tag}", f"cliporg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"clip-{tag}@x.test", f"Clip {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def make_clip(org_id, *, status="stored", with_asset=True, aspect="9:16",
              headline="Why your backtest lies to you", transcript=TRANSCRIPT,
              campaign_id=None):
    """A stored clip and everything it hangs off, inserted directly.

    Direct inserts rather than driving the Vizard chain: the chain needs the provider, and what
    is under test here is the step *after* a clip exists.
    """
    source = one("""INSERT INTO media_assets
                      (org_id, kind, origin, provider, filename, mime, bytes, sha256, storage_key)
                    VALUES (%s,'video','upload','obs','recording.mkv','video/x-matroska',
                            100,%s,%s) RETURNING *""",
                 (org_id, secrets.token_hex(32), f"src/{secrets.token_hex(8)}.mkv"))
    requester = one("""INSERT INTO users (email, name, role, active, org_id)
                       VALUES (%s,'Requester','editor',true,%s) RETURNING *""",
                    (f"req-{secrets.token_hex(5)}@x.test", org_id))
    project = one("""INSERT INTO vizard_projects
                       (org_id, source_media_asset_id, campaign_id, requested_by, status,
                        configuration)
                     VALUES (%s,%s,%s,%s,'completed','{}'::jsonb) RETURNING *""",
                  (org_id, source["id"], campaign_id, requester["id"]))
    asset_id = None
    if with_asset:
        asset_id = one("""INSERT INTO media_assets
                            (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                             storage_key, duration_s)
                          VALUES (%s,'video','generated','vizard','clip.mp4','video/mp4',
                                  50,%s,%s,41.5) RETURNING *""",
                       (org_id, secrets.token_hex(32),
                        f"clip/{secrets.token_hex(8)}.mp4"))["id"]
    clip = one("""INSERT INTO vizard_clips
                    (org_id, vizard_project_id, media_asset_id, external_clip_id, title,
                     duration_seconds, aspect_ratio, captions_metadata, status)
                  VALUES (%s,%s,%s,%s,%s,41.5,%s,%s::jsonb,%s) RETURNING *""",
               (org_id, project["id"], asset_id, secrets.token_hex(6), headline, aspect,
                __import__("json").dumps({"title": headline, "transcript": transcript,
                                          "viral_score": "87", "viral_reason": "strong hook"}),
                status))
    return clip, project


# ---------------------------------------------------------------------------------------------
# the copy
# ---------------------------------------------------------------------------------------------

class TestDraftCopy:

    def test_the_headline_becomes_the_title(self):
        clip, project = make_clip(make_org())
        title, _ = creative.draft_copy_from_clip(clip, project)
        assert title == "Why your backtest lies to you"

    def test_the_body_opens_on_the_headline_then_continues(self):
        """A caption that repeats the hook reads better than one starting mid-thought."""
        clip, project = make_clip(make_org())
        _, body = creative.draft_copy_from_clip(clip, project)
        assert body.startswith("Why your backtest lies to you")
        assert "fitted to the data" in body

    def test_no_model_is_called(self):
        """The whole point of choosing the provider's text: zero per-clip cost. Asserted by
        reading the source, because a mocked llm that is never called proves only that the mock
        was not called."""
        source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(source, "growth_api", "app", "creative.py"),
                  encoding="utf-8") as fh:
            body = fh.read()
        start = body.index("def draft_copy_from_clip(")
        end = body.index("def draft_platforms_for(")
        assert "llm" not in body[start:end]
        start = body.index("def draft_from_clip(")
        end = body.index("def ready_clips_for_project(")
        assert "llm" not in body[start:end]

    def test_a_long_transcript_is_trimmed_at_a_sentence_boundary(self):
        """Mid-sentence truncation is what makes assembled copy read as a bug rather than as an
        editing task."""
        clip, project = make_clip(make_org())
        _, body = creative.draft_copy_from_clip(clip, project)
        assert len(body) <= creative.DRAFT_BODY_BUDGET + len(clip["title"]) + 4
        assert body.rstrip().endswith(".")

    def test_a_transcript_with_no_punctuation_falls_back_to_a_word_boundary(self):
        """Common for a transcript, and a hard character cut would split a word."""
        words = "alpha beta gamma delta epsilon " * 200
        trimmed = creative._sentence_trim(words, 100)
        assert len(trimmed) <= 100
        assert not trimmed.endswith("gam")
        assert trimmed.split()[-1] in ("alpha", "beta", "gamma", "delta", "epsilon")

    def test_short_text_is_returned_whole(self):
        assert creative._sentence_trim("Two words.", 500) == "Two words."

    def test_whitespace_is_collapsed(self):
        """Transcripts arrive with newlines from the provider's segmenting."""
        assert creative._sentence_trim("a\n\n  b\tc", 500) == "a b c"

    def test_a_clip_with_no_headline_still_gets_a_usable_title(self):
        """`publishing.create_item` refuses an empty title, so a missing headline must not
        become a 400 the operator cannot fix."""
        clip, project = make_clip(make_org(), headline="")
        title, _ = creative.draft_copy_from_clip(clip, project)
        assert title.strip()
        assert clip["external_clip_id"] in title

    def test_the_default_destinations_follow_the_clips_shape(self):
        """A 9:16 cut belongs on vertical surfaces; offering every platform for every shape
        makes the common case a chore."""
        vertical, _ = make_clip(make_org(), aspect="9:16")
        landscape, _ = make_clip(make_org(), aspect="16:9")
        assert "instagram" in creative.draft_platforms_for(vertical)
        assert "x" not in creative.draft_platforms_for(vertical)
        assert "youtube" in creative.draft_platforms_for(landscape)

    def test_an_unknown_shape_still_offers_something(self):
        clip, _ = make_clip(make_org(), aspect="")
        assert creative.draft_platforms_for(clip)

    def test_only_platforms_this_build_knows_are_offered(self):
        clip, _ = make_clip(make_org(), aspect="9:16")
        for platform in creative.draft_platforms_for(clip):
            assert platform in media.PLATFORM_SPECS


# ---------------------------------------------------------------------------------------------
# creating the draft
# ---------------------------------------------------------------------------------------------

class TestDraftCreation:

    def test_a_stored_clip_becomes_an_item_with_targets(self):
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["instagram", "youtube"], actor=user)
        item = one("SELECT * FROM social_content_items WHERE id = %s", (result["item_id"],))
        assert item["status"] == "preparing"
        targets = q("SELECT platform FROM social_platform_targets WHERE item_id = %s",
                    (item["id"],))
        assert {t["platform"] for t in targets} == {"instagram", "youtube"}

    def test_the_clip_records_its_draft(self):
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["youtube"], actor=user)
        assert one("SELECT content_item_id FROM vizard_clips WHERE id = %s",
                   (clip["id"],))["content_item_id"] == result["item_id"]

    def test_the_clips_asset_is_what_publishes(self):
        """Not the source recording. Publishing the hour-long source instead of the 40-second
        cut would be the worst possible version of this bug, and nothing else would catch it."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["youtube"], actor=user)
        item = one("SELECT * FROM social_content_items WHERE id = %s", (result["item_id"],))
        assert item["asset_id"] == clip["media_asset_id"]

    def test_the_item_names_the_clip_as_its_single_source(self):
        """`social_content_items_one_source` permits at most one of asset / video project /
        draft, and the source of this item is the clip that publishes.

        The first version of `draft_from_clip` passed the campaign as well, and the constraint
        refused it -- correctly. An item whose source was both an asset and a campaign would be
        ambiguous about what it publishes, which is exactly what the constraint exists to stop.
        """
        user = make_user("editor")
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar)
                         VALUES (%s,'Campaign','t','educational') RETURNING *""",
                      (user["org_id"],))
        clip, _ = make_clip(user["org_id"], campaign_id=project["id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["youtube"], actor=user)
        item = one("SELECT * FROM social_content_items WHERE id = %s", (result["item_id"],))
        assert item["asset_id"] == clip["media_asset_id"]
        assert item["video_project_id"] is None
        assert item["draft_id"] is None

    def test_the_campaign_is_still_reachable_by_join(self):
        """Attribution is not lost by obeying the constraint: the clip knows its Vizard project
        and that project knows its campaign. A join to the truth beats a second copy of it."""
        user = make_user("editor")
        project = one("""INSERT INTO video_projects (org_id, title, topic, pillar)
                         VALUES (%s,'Campaign','t','educational') RETURNING *""",
                      (user["org_id"],))
        clip, _ = make_clip(user["org_id"], campaign_id=project["id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["youtube"], actor=user)
        row = one("""SELECT p.campaign_id FROM social_content_items i
                       JOIN vizard_clips k ON k.content_item_id = i.id
                       JOIN vizard_projects p ON p.id = k.vizard_project_id
                      WHERE i.id = %s""", (result["item_id"],))
        assert row["campaign_id"] == project["id"]

    def test_the_provenance_is_on_the_approval_trail_not_in_the_body(self):
        """The reviewer must know the copy is unedited provider text. The audience must not be
        told how the post was assembled, so it cannot go in the body -- the body publishes."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["youtube"], actor=user)
        notes = " ".join(r["note"] or "" for r in q(
            "SELECT note FROM social_approvals WHERE item_id = %s", (result["item_id"],)))
        assert "unedited source text" in notes
        assert "No language model" in notes
        item = one("SELECT body FROM social_content_items WHERE id = %s", (result["item_id"],))
        assert "language model" not in item["body"]
        assert "Vizard" not in item["body"]

    def test_the_compliance_gate_runs_at_creation(self):
        """Clip text is model-generated from a recording, which is the material most likely to
        carry an unqualified performance claim. `create_item` stores the check; a draft with no
        compliance record would mean the gate was skipped."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"],
                                          platforms=["youtube"], actor=user)
        item = one("SELECT compliance FROM social_content_items WHERE id = %s",
                   (result["item_id"],))
        assert item["compliance"], "no compliance decision was recorded for this draft"

    def test_the_action_is_audited(self):
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"], actor=user)
        assert one("""SELECT * FROM audit_log WHERE user_id = %s
                       AND action = 'creative.clip.drafted'""", (user["id"],)) is not None


# ---------------------------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------------------------

class TestRefusals:

    def test_a_second_draft_of_one_clip_is_refused(self):
        """One clip, one draft. Two could be separately approved and separately published."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"], actor=user)
        with pytest.raises(HTTPException) as exc:
            creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                     actor=user)
        assert exc.value.status_code == 400
        assert "already has draft" in str(exc.value.detail)
        assert len(q("""SELECT id FROM social_content_items WHERE asset_id = %s""",
                     (clip["media_asset_id"],))) == 1

    def test_the_database_refuses_a_duplicate_too(self):
        """The guard that survives a race. Two clicks arriving together both pass the read-then-
        write check above, and only a unique index refuses the second write."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                          actor=user)
        other, _ = make_clip(user["org_id"])
        with pytest.raises(psycopg.errors.UniqueViolation):
            q("UPDATE vizard_clips SET content_item_id = %s WHERE id = %s",
              (result["item_id"], other["id"]))

    def test_an_unstored_clip_is_refused(self):
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"], status="reported", with_asset=False)
        with pytest.raises(HTTPException) as exc:
            creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                     actor=user)
        assert exc.value.status_code == 400
        assert "not stored yet" in str(exc.value.detail)

    def test_a_clip_with_no_asset_is_refused(self):
        """Status can say stored while the asset is gone: `media_asset_id` is ON DELETE SET
        NULL, so deleting the asset leaves exactly this shape."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"], status="stored", with_asset=False)
        with pytest.raises(HTTPException):
            creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                     actor=user)

    def test_another_orgs_clip_is_a_404(self):
        mine = make_user("editor")
        theirs = make_user("editor")
        clip, _ = make_clip(theirs["org_id"])
        with pytest.raises(HTTPException) as exc:
            creative.draft_from_clip(clip["id"], mine["org_id"], platforms=["youtube"],
                                     actor=mine)
        assert exc.value.status_code == 404

    def test_deleting_the_draft_frees_the_clip(self):
        """ON DELETE SET NULL, deliberately: a reviewer who rejected and deleted a draft may
        well want a fresh one, and the clip cost provider minutes either way."""
        user = make_user("editor")
        clip, _ = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                          actor=user)
        q("DELETE FROM social_content_items WHERE id = %s", (result["item_id"],))
        assert one("SELECT content_item_id FROM vizard_clips WHERE id = %s",
                   (clip["id"],))["content_item_id"] is None
        again = creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                         actor=user)
        assert again["item_id"] != result["item_id"]


# ---------------------------------------------------------------------------------------------
# the route
# ---------------------------------------------------------------------------------------------

class TestRoute:

    def test_the_route_creates_a_draft_and_redirects_to_it(self):
        user = make_user("editor")
        clip, project = make_clip(user["org_id"])
        response = client_for(user).post(
            f"/admin/creative/vizard/clip/{clip['id']}/draft",
            data={"platform": ["youtube"], "project_id": project["id"]},
            follow_redirects=False)
        assert response.status_code == 303
        item_id = one("SELECT content_item_id FROM vizard_clips WHERE id = %s",
                      (clip["id"],))["content_item_id"]
        assert response.headers["location"] == f"/admin/publishing/{item_id}"

    def test_choosing_no_destination_is_refused_with_a_message(self):
        user = make_user("editor")
        clip, project = make_clip(user["org_id"])
        response = client_for(user).post(
            f"/admin/creative/vizard/clip/{clip['id']}/draft",
            data={"project_id": project["id"]}, follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        assert one("SELECT content_item_id FROM vizard_clips WHERE id = %s",
                   (clip["id"],))["content_item_id"] is None

    def test_an_unknown_platform_is_discarded(self):
        """The platform list arrives from a form, so it is attacker-influenced. An unknown
        value must not reach `create_item`, which would refuse the whole request."""
        user = make_user("editor")
        clip, project = make_clip(user["org_id"])
        response = client_for(user).post(
            f"/admin/creative/vizard/clip/{clip['id']}/draft",
            data={"platform": ["youtube", "myspace"], "project_id": project["id"]},
            follow_redirects=False)
        assert response.status_code == 303
        item_id = one("SELECT content_item_id FROM vizard_clips WHERE id = %s",
                      (clip["id"],))["content_item_id"]
        targets = q("SELECT platform FROM social_platform_targets WHERE item_id = %s", (item_id,))
        assert {t["platform"] for t in targets} == {"youtube"}

    def test_a_viewer_cannot_draft(self):
        user = make_user("viewer")
        clip, project = make_clip(user["org_id"])
        response = client_for(user).post(
            f"/admin/creative/vizard/clip/{clip['id']}/draft",
            data={"platform": ["youtube"], "project_id": project["id"]},
            follow_redirects=False)
        assert response.status_code == 403
        assert one("SELECT content_item_id FROM vizard_clips WHERE id = %s",
                   (clip["id"],))["content_item_id"] is None

    def test_the_second_click_lands_on_a_message_rather_than_an_error_page(self):
        """A double click is the normal way this is reached, so the refusal has to be a flash
        rather than a 400 the operator reads as a crash."""
        user = make_user("editor")
        clip, project = make_clip(user["org_id"])
        client = client_for(user)
        payload = {"platform": ["youtube"], "project_id": project["id"]}
        client.post(f"/admin/creative/vizard/clip/{clip['id']}/draft", data=payload)
        second = client.post(f"/admin/creative/vizard/clip/{clip['id']}/draft", data=payload,
                             follow_redirects=False)
        assert second.status_code == 303
        assert "error=" in second.headers["location"]


# ---------------------------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------------------------

class TestPage:

    def test_a_stored_clip_offers_the_action(self):
        user = make_user("admin")
        clip, project = make_clip(user["org_id"])
        body = client_for(user).get(f"/admin/creative/vizard/{project['id']}").text
        assert f"/admin/creative/vizard/clip/{clip['id']}/draft" in body
        assert "Draft" in body

    def test_the_default_destinations_are_pre_checked(self):
        user = make_user("admin")
        clip, project = make_clip(user["org_id"], aspect="9:16")
        body = client_for(user).get(f"/admin/creative/vizard/{project['id']}").text
        assert 'value="instagram" checked' in body

    def test_a_drafted_clip_links_to_its_draft_instead(self):
        user = make_user("editor")
        clip, project = make_clip(user["org_id"])
        result = creative.draft_from_clip(clip["id"], user["org_id"], platforms=["youtube"],
                                          actor=user)
        body = client_for(user).get(f"/admin/creative/vizard/{project['id']}").text
        assert f'/admin/publishing/{result["item_id"]}' in body
        assert f"/admin/creative/vizard/clip/{clip['id']}/draft" not in body

    def test_an_unstored_clip_offers_nothing(self):
        user = make_user("admin")
        clip, project = make_clip(user["org_id"], status="reported", with_asset=False)
        body = client_for(user).get(f"/admin/creative/vizard/{project['id']}").text
        assert f"/admin/creative/vizard/clip/{clip['id']}/draft" not in body
        assert "not stored" in body

    def test_the_page_says_the_copy_is_unedited(self):
        """The operator-facing half of the honesty this feature needs: the button produces raw
        material, and a page that implied otherwise would get unedited transcripts approved.

        Whitespace is normalised before matching. The page is HTML, where runs of whitespace are
        insignificant, and the phrase sits in a wrapped source literal -- so asserting on the raw
        text would fail on where a line happens to break rather than on what the page says.
        """
        user = make_user("admin")
        _, project = make_clip(user["org_id"])
        raw = client_for(user).get(f"/admin/creative/vizard/{project['id']}").text
        body = " ".join(raw.split())
        assert "unedited source text" in body
        assert "costs nothing" in body
        assert "no path from there to published that skips a person" in body
