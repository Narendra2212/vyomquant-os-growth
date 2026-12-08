"""Media library and variant planner tests.

The planner is the part worth testing hardest: it is where every "can this be published there"
judgement lives, and a wrong answer either blocks a publishable asset or — far worse — lets a
truncated video reach a reviewer who thinks they are approving the whole thing.

`plan_for_asset` is pure, so most of this needs no database. The rows-and-jobs half does.
"""
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402

from growth_api.app import auth, jobs, media, storage  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402


def asset(kind="video", duration=60.0, width=1920, height=1080, probed=True, **kw):
    """An asset row shaped like the planner reads it, without touching the database."""
    row = {"id": 1, "org_id": 1, "kind": kind, "origin": "upload", "filename": "clip.mp4",
           "mime": "video/mp4", "bytes": 10 * 1024 * 1024, "sha256": "abc",
           "storage_key": "org/1/media/x.mp4", "width": width, "height": height,
           "duration_s": duration, "video_codec": "h264", "audio_codec": "aac",
           "probe": {"ok": True} if probed else None, "uploaded_by": 1}
    row.update(kw)
    return row


def decisions(a, platforms=media.PLATFORMS):
    return media.plan_for_asset(a, platforms)


def by_platform(plans, platform):
    return [p for p in plans if p.platform == platform]


def primary(plans, platform):
    hits = [p for p in plans if p.platform == platform and p.purpose == "primary"]
    assert hits, f"no primary rendition planned for {platform}"
    return hits[0]


# =============================================================================================
# The spec table's own consistency
# =============================================================================================

class TestSpecTable:
    def test_every_platform_key_matches_its_entry(self):
        for key, spec in media.PLATFORM_SPECS.items():
            assert spec.key == key

    def test_every_rendition_purpose_is_one_the_schema_allows(self):
        """`media_variants.purpose` has a CHECK constraint. A purpose absent from it would pass
        the planner and fail at the insert, which is the worst place to find out."""
        allowed = {"primary", "thumbnail", "cover", "preview", "caption", "audio"}
        for spec in media.PLATFORM_SPECS.values():
            for kind, renditions in spec.renditions.items():
                for rendition in renditions:
                    assert rendition.purpose in allowed, (spec.key, kind, rendition.purpose)

    def test_every_accepted_kind_has_at_least_one_rendition(self):
        """A platform that accepts a kind but plans nothing for it would show as supported and
        produce no file."""
        for spec in media.PLATFORM_SPECS.values():
            for kind in spec.accepts:
                assert spec.renditions.get(kind), (spec.key, kind)

    def test_no_rendition_defines_a_duration_cap_it_would_silently_enforce(self):
        """`trim_allowed` must be explicit per rendition. The default is False, and this asserts
        nothing in the table has quietly opted into truncation."""
        trimmers = [(s.key, r.purpose) for s in media.PLATFORM_SPECS.values()
                    for rs in s.renditions.values() for r in rs if r.trim_allowed]
        assert trimmers == [], trimmers

    def test_every_platform_declares_whether_it_has_a_native_draft(self):
        """Requirement 4.6: an internal draft must never be presented as a platform draft."""
        for spec in media.PLATFORM_SPECS.values():
            assert isinstance(spec.native_draft, bool)
            assert spec.api_note, spec.key

    def test_only_youtube_claims_a_native_draft(self):
        """Recorded as a test so adding one is a deliberate act with a citation, not a guess.
        YouTube's private upload is the pre-publication state; the other four APIs have no draft
        endpoint, so Growth OS holds an internal draft and says so."""
        native = {k for k, s in media.PLATFORM_SPECS.items() if s.native_draft}
        assert native == {"youtube"}

    def test_every_platform_declares_a_text_limit_or_none_deliberately(self):
        for spec in media.PLATFORM_SPECS.values():
            assert spec.text_limit is None or spec.text_limit > 0

    def test_x_has_the_tightest_text_limit(self):
        """A sanity check on the table rather than on the code: if this ever stops holding, the
        table has been edited carelessly."""
        limits = {k: s.text_limit for k, s in media.PLATFORM_SPECS.items() if s.text_limit}
        assert min(limits, key=limits.get) == "x"


# =============================================================================================
# Planner decisions
# =============================================================================================

class TestPlannerBasics:
    def test_a_short_landscape_video_is_planned_for_every_platform(self):
        plans = decisions(asset(duration=45))
        # Every platform whose spec accepts video. Facebook (image only until Meta's resumable
        # upload is implemented), Bluesky, LinkedIn and Dev.to are text/image destinations and
        # are skipped with a reason rather than planned.
        for platform, spec in media.PLATFORM_SPECS.items():
            if "video" in spec.accepts:
                assert primary(plans, platform).status == "planned", platform
            else:
                assert primary(plans, platform).status == "skipped", platform

    def test_youtube_gets_a_video_a_thumbnail_and_a_caption(self):
        plans = by_platform(decisions(asset()), "youtube")
        assert {p.purpose for p in plans} == {"primary", "thumbnail", "caption"}

    def test_an_unknown_platform_is_ignored_rather_than_erroring(self):
        """A stale checkbox value from a cached page must not 500 the upload."""
        assert decisions(asset(), ["youtube", "myspace"]) == \
            decisions(asset(), ["youtube"])

    def test_an_image_is_skipped_for_a_video_only_platform(self):
        plans = by_platform(decisions(asset(kind="image", duration=None)), "youtube")
        assert len(plans) == 1
        assert plans[0].status == "skipped"
        assert "does not accept image" in plans[0].note

    def test_the_skip_reason_names_what_the_platform_does_accept(self):
        plans = by_platform(decisions(asset(kind="document", duration=None)), "instagram")
        assert plans[0].status == "skipped"
        assert "video" in plans[0].note and "image" in plans[0].note

    def test_a_document_is_planned_for_the_platforms_that_take_a_file(self):
        """Telegram and Discord both send an arbitrary file as an attachment, unaltered.

        Renamed from "only for telegram" when the Discord provider landed. The old name described
        the platform list of the day rather than the rule, so it read as a failure the moment a
        second platform could do the same thing.
        """
        plans = decisions(asset(kind="document", duration=None))
        planned = {p.platform for p in plans if p.status == "planned"}
        assert planned == {"telegram", "discord"}

    def test_an_image_is_planned_for_the_platforms_that_take_images(self):
        plans = decisions(asset(kind="image", duration=None, width=1080, height=1080))
        planned = {p.platform for p in plans if p.status == "planned"}
        native = {"instagram", "x", "reddit", "telegram", "discord", "facebook",
                  "threads", "bluesky", "mastodon", "whatsapp", "tradingview",
                  "tiktok", "pinterest", "linkedin"}
        through_postiz = {k for k, spec in media.PLATFORM_SPECS.items()
                          if "image" in spec.accepts and k not in native}
        assert planned == native | through_postiz
        assert {"gmb", "lemmy", "slack", "skool"} <= through_postiz


class TestDurationCaps:
    def test_a_long_video_is_skipped_for_reels_not_truncated(self):
        """The decision this module exists to get right. An 11-minute explainer cut to its
        first 90 seconds is different content, and a reviewer shown a thumbnail would approve
        it without knowing."""
        plan = primary(decisions(asset(duration=11 * 60)), "instagram")
        assert plan.status == "skipped"
        assert "trim_to_seconds" not in plan.spec

    def test_the_skip_reason_quotes_both_durations(self):
        plan = primary(decisions(asset(duration=11 * 60)), "instagram")
        assert "11m 00s" in plan.note
        assert "1m 30s" in plan.note

    def test_the_skip_reason_says_what_to_do_instead(self):
        plan = primary(decisions(asset(duration=11 * 60)), "instagram")
        assert "vertical cut" in plan.note or "short cut" in plan.note

    def test_a_long_video_is_skipped_for_x_too(self):
        plan = primary(decisions(asset(duration=300)), "x")
        assert plan.status == "skipped"
        assert "2m 20s" in plan.note

    def test_the_same_long_video_is_still_planned_where_it_fits(self):
        """One impossible destination must not cost the possible ones — this is the whole point
        of a per-destination decision."""
        plans = decisions(asset(duration=11 * 60))
        assert primary(plans, "youtube").status == "planned"
        assert primary(plans, "reddit").status == "planned"
        assert primary(plans, "instagram").status == "skipped"
        assert primary(plans, "x").status == "skipped"

    def test_a_video_exactly_at_the_cap_is_planned(self):
        """The comparison is `>`, not `>=`: a 90.0 second source is within a 90 second cap."""
        assert primary(decisions(asset(duration=90.0)), "instagram").status == "planned"

    def test_a_video_a_hair_over_the_cap_is_skipped(self):
        assert primary(decisions(asset(duration=90.4)), "instagram").status == "skipped"

    def test_a_derived_rendition_is_not_duration_checked(self):
        """A thumbnail of an 11-minute video is a still frame; it has no duration to cap."""
        plans = by_platform(decisions(asset(duration=11 * 60)), "instagram")
        cover = [p for p in plans if p.purpose == "cover"][0]
        assert cover.status == "planned"

    def test_a_video_with_an_unknown_duration_is_planned(self):
        """Duration 0 means unprobed-or-unknown. Planning it and letting the build report the
        real problem beats refusing something that may well be fine."""
        assert primary(decisions(asset(duration=0)), "instagram").status == "planned"

    def test_trim_is_recorded_in_the_spec_when_a_rendition_allows_it(self, monkeypatch):
        """No rendition currently opts in, so the mechanism is tested against one that does —
        otherwise the branch would be dead code nobody has run."""
        spec = media.PLATFORM_SPECS["instagram"]
        trimmable = media.Rendition("primary", size=(1080, 1920), max_seconds=90,
                                    trim_allowed=True)
        patched = media.PlatformSpec(
            key="instagram", label="Instagram", accepts=("video",),
            renditions={"video": (trimmable,)}, native_draft=spec.native_draft,
            api_note=spec.api_note)
        monkeypatch.setitem(media.PLATFORM_SPECS, "instagram", patched)
        plan = primary(decisions(asset(duration=600), ["instagram"]), "instagram")
        assert plan.status == "planned"
        assert plan.spec["trim_to_seconds"] == 90


class TestSpecPayload:
    def test_the_plan_carries_the_target_size_and_container(self):
        plan = primary(decisions(asset()), "instagram")
        assert plan.spec["size"] == [1080, 1920]
        assert plan.spec["container"] == "mp4"

    def test_the_plan_carries_the_byte_cap(self):
        plan = primary(decisions(asset()), "telegram")
        assert plan.spec["max_bytes"] == 50 * 1024 * 1024

    def test_the_thumbnail_plan_targets_jpg(self):
        plans = by_platform(decisions(asset()), "youtube")
        thumb = [p for p in plans if p.purpose == "thumbnail"][0]
        assert thumb.spec["container"] == "jpg"
        assert thumb.spec["size"] == [1280, 720]

    def test_a_rendition_with_no_size_keeps_the_source_geometry(self):
        """X's image rendition constrains bytes but not dimensions, so `size` must be None
        rather than a guess."""
        plan = primary(decisions(asset(kind="image", duration=None)), "x")
        assert plan.spec["size"] is None


class TestDurationFormatting:
    @pytest.mark.parametrize("seconds,expected", [
        (0, "0s"), (45, "45s"), (59.4, "59s"), (60, "1m 00s"), (90, "1m 30s"),
        (660, "11m 00s"), (3600, "1h 00m"), (3661, "1h 01m"),
    ])
    def test_durations_read_naturally(self, seconds, expected):
        assert media._mmss(seconds) == expected

    def test_none_is_tolerated(self):
        assert media._mmss(None) == "0s"


class TestKindDetection:
    @pytest.mark.parametrize("mime,kind", [
        ("image/png", "image"), ("image/webp", "image"),
        ("video/mp4", "video"), ("video/quicktime", "video"),
        ("audio/mpeg", "audio"),
        ("application/x-subrip", "subtitle"), ("text/vtt", "subtitle"),
        ("application/pdf", "document"), ("text/plain", "document"),
        ("application/zip", "document"),
    ])
    def test_the_kind_follows_the_stored_mime_type(self, mime, kind):
        assert media._kind_of(mime) == kind

    def test_every_allowed_upload_type_maps_to_a_schema_kind(self):
        """`media_assets.kind` has a CHECK constraint. A MIME type the allow-list permits but
        which maps outside it would fail at the insert."""
        allowed = {"image", "video", "audio", "document", "subtitle"}
        for mime in set(storage.ALLOWED_TYPES.values()):
            assert media._kind_of(mime) in allowed, mime


# =============================================================================================
# Persistence, jobs and isolation
# =============================================================================================

@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated):
    q("""TRUNCATE media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    auth.CURRENT_USER.set(None)
    yield
    auth.CURRENT_USER.set(None)


@pytest.fixture
def editor():
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES ('ed@vyomquant.in','Ed','editor',1,'x')
                 RETURNING id, email, name, role, org_id""")
    auth.CURRENT_USER.set(row)
    return row


def insert_asset(org_id=1, *, kind="video", duration=60.0, probed=True, sha="abc",
                 uploader=None, filename="clip.mp4"):
    return one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes, sha256,
                                            storage_key, width, height, duration_s, probe,
                                            uploaded_by)
                  VALUES (%s,%s,'upload',%s,'video/mp4',1048576,%s,%s,1920,1080,%s,%s,%s)
                  RETURNING *""",
               (org_id, kind, filename, sha, f"org/{org_id}/media/{sha}-{filename}", duration,
                '{"ok": true}' if probed else None, uploader))


class TestPlanPersistence:
    def test_planning_writes_one_row_per_rendition(self, editor):
        a = insert_asset()
        result = media.plan_variants(a["id"], 1, ["youtube", "instagram"])
        rows = media.asset_variants(a["id"])
        assert len(rows) == 5  # youtube: video+thumb+caption, instagram: reel+cover
        assert result["planned"] + result["skipped"] == 5

    def test_a_skipped_rendition_is_stored_as_skipped_with_its_reason(self, editor):
        a = insert_asset(duration=11 * 60)
        media.plan_variants(a["id"], 1, ["instagram"])
        row = one("""SELECT status, note FROM media_variants
                      WHERE asset_id = %s AND platform = 'instagram' AND purpose = 'primary'""",
                  (a["id"],))
        assert row["status"] == "skipped"
        assert "caps this format" in row["note"]

    def test_only_planned_renditions_get_a_build_job(self, editor):
        a = insert_asset(duration=11 * 60)
        media.plan_variants(a["id"], 1, ["instagram"])
        queued = q("SELECT payload FROM jobs WHERE kind = 'media_build_variant'")
        built = {j["payload"]["variant_id"] for j in queued}
        skipped = {r["id"] for r in q(
            "SELECT id FROM media_variants WHERE asset_id = %s AND status = 'skipped'",
            (a["id"],))}
        assert built & skipped == set()

    def test_replanning_is_idempotent(self, editor):
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        before = len(media.asset_variants(a["id"]))
        media.plan_variants(a["id"], 1, ["youtube"])
        assert len(media.asset_variants(a["id"])) == before
        assert one("SELECT count(*) n FROM jobs WHERE kind='media_build_variant'")["n"] == before

    def test_replanning_updates_a_stale_skip(self, editor):
        """A platform limit change, or a re-probe, should revise the decision."""
        a = insert_asset(duration=11 * 60)
        media.plan_variants(a["id"], 1, ["instagram"])
        assert one("""SELECT status FROM media_variants WHERE asset_id = %s
                       AND platform='instagram' AND purpose='primary'""",
                   (a["id"],))["status"] == "skipped"
        q("UPDATE media_assets SET duration_s = 45 WHERE id = %s", (a["id"],))
        media.plan_variants(a["id"], 1, ["instagram"])
        assert one("""SELECT status FROM media_variants WHERE asset_id = %s
                       AND platform='instagram' AND purpose='primary'""",
                   (a["id"],))["status"] == "planned"

    def test_replanning_leaves_a_finished_version_alone(self, editor):
        """Rebuilding a ready rendition would invalidate a post that already references it."""
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        q("""UPDATE media_variants SET status = 'ready', storage_key = 'k'
              WHERE asset_id = %s AND purpose = 'primary'""", (a["id"],))
        media.plan_variants(a["id"], 1, ["youtube"])
        assert one("""SELECT status, storage_key FROM media_variants
                       WHERE asset_id = %s AND purpose = 'primary'""",
                   (a["id"],))["status"] == "ready"

    def test_an_unprobed_asset_cannot_be_planned(self, editor):
        """Dimensions and duration decide what is possible. Planning without them would produce
        decisions the build stage then contradicts."""
        a = insert_asset(probed=False)
        with pytest.raises(HTTPException) as exc:
            media.plan_variants(a["id"], 1, ["youtube"])
        assert exc.value.status_code == 409
        assert "inspected" in exc.value.detail

    def test_no_destination_is_refused(self, editor):
        a = insert_asset()
        with pytest.raises(HTTPException) as exc:
            media.plan_variants(a["id"], 1, [])
        assert exc.value.status_code == 400

    def test_planning_is_audited(self, editor):
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        row = one("SELECT detail FROM audit_log WHERE action = 'media_variants_planned'")
        assert row and "planned" in row["detail"]


class TestTenantIsolation:
    def test_an_asset_from_another_organisation_does_not_resolve(self, editor):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        theirs = insert_asset(other["id"], sha="theirs")
        assert media.get_asset(theirs["id"], 1) is None
        assert media.get_asset(theirs["id"], other["id"]) is not None

    def test_planning_cannot_reach_across_organisations(self, editor):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        theirs = insert_asset(other["id"], sha="theirs")
        with pytest.raises(HTTPException) as exc:
            media.plan_variants(theirs["id"], 1, ["youtube"])
        assert exc.value.status_code == 404

    def test_the_library_listing_stays_inside_one_organisation(self, editor):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        insert_asset(1, sha="mine", filename="mine.mp4")
        insert_asset(other["id"], sha="theirs", filename="theirs.mp4")
        assert {a["filename"] for a in media.list_assets(1)} == {"mine.mp4"}
        assert {a["filename"] for a in media.list_assets(other["id"])} == {"theirs.mp4"}

    def test_duplicate_detection_does_not_cross_organisations(self, editor):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        insert_asset(other["id"], sha="same", filename="theirs.mp4")
        mine = insert_asset(1, sha="same", filename="mine.mp4")
        assert media.duplicate_of(1, "same", mine["id"]) is None


class TestDuplicateDetection:
    def test_the_same_bytes_uploaded_twice_is_reported_not_blocked(self, editor):
        """The same file legitimately backs two campaigns, so this is a lookup, never a
        constraint."""
        first = insert_asset(sha="same", filename="a.mp4")
        second = insert_asset(sha="same", filename="b.mp4")
        found = media.duplicate_of(1, "same", second["id"])
        assert found["id"] == first["id"]

    def test_a_unique_file_reports_no_duplicate(self, editor):
        a = insert_asset(sha="unique")
        assert media.duplicate_of(1, "unique", a["id"]) is None


class TestJobHandlers:
    def test_the_handlers_are_registered(self):
        jobs.register_handlers()
        for kind in ("media_probe", "media_plan", "media_build_variant"):
            assert kind in jobs.HANDLERS, kind

    def test_probe_skips_an_asset_that_is_already_probed(self, editor):
        a = insert_asset(probed=True)
        assert media.probe_asset_job({"payload": {"asset_id": a["id"]}}) == \
            {"skipped": "already probed"}

    def test_probe_skips_an_asset_that_no_longer_exists(self, editor):
        assert media.probe_asset_job({"payload": {"asset_id": 99999}}) == \
            {"skipped": "asset no longer exists"}

    def test_probe_fails_loudly_when_ffmpeg_is_missing(self, editor, monkeypatch):
        """A guess here would poison every downstream planner decision, so an absent ffprobe is
        an error and not a default."""
        monkeypatch.setattr(media.video, "ffmpeg_available", lambda: (False, "no ffmpeg here"))
        a = insert_asset(probed=False)
        with pytest.raises(RuntimeError) as exc:
            media.probe_asset_job({"payload": {"asset_id": a["id"]}})
        assert "no ffmpeg here" in str(exc.value)

    def test_the_plan_job_waits_for_the_probe_by_failing(self, editor):
        """Raising means `jobs.fail` reschedules with backoff, so it looks again in a minute
        rather than planning against unknown dimensions."""
        a = insert_asset(probed=False)
        with pytest.raises(RuntimeError) as exc:
            media.plan_job({"payload": {"asset_id": a["id"], "platforms": ["youtube"]}})
        assert "not been inspected" in str(exc.value)

    def test_the_plan_job_runs_once_the_probe_has_landed(self, editor):
        a = insert_asset(probed=True)
        result = media.plan_job({"payload": {"asset_id": a["id"], "platforms": ["youtube"]}})
        assert result["planned"] == 3

    def test_the_build_job_refuses_a_skipped_variant(self, editor):
        """A planner refusal is not a transient failure, so building it must not be attempted
        however the job got queued."""
        a = insert_asset(duration=11 * 60)
        media.plan_variants(a["id"], 1, ["instagram"])
        skipped = one("""SELECT id FROM media_variants
                          WHERE asset_id = %s AND status = 'skipped'""", (a["id"],))
        assert media.build_variant_job({"payload": {"variant_id": skipped["id"]}}) == \
            {"skipped": "the planner ruled this destination out"}

    def test_the_build_job_skips_a_finished_variant(self, editor):
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        row = one("SELECT id FROM media_variants WHERE asset_id = %s LIMIT 1", (a["id"],))
        q("UPDATE media_variants SET status = 'ready' WHERE id = %s", (row["id"],))
        assert media.build_variant_job({"payload": {"variant_id": row["id"]}}) == \
            {"skipped": "already built"}

    def test_an_absent_ffmpeg_leaves_the_variant_planned_but_explains_itself(self, editor,
                                                                              monkeypatch):
        """An absent FFmpeg is a fact about the host, not about this rendition.

        The status must stay `planned` — nothing was attempted, and the job's own retry will
        succeed once it lands on the worker. Marking it `failed` would offer a retry button for
        a problem no retry on this host can fix. What would be wrong is silence, so the reason
        goes in `note`.
        """
        monkeypatch.setattr(media.video, "ffmpeg_available", lambda: (False, "worker only"))
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        row = one("""SELECT id FROM media_variants WHERE asset_id = %s AND status = 'planned'
                      LIMIT 1""", (a["id"],))
        with pytest.raises(RuntimeError):
            media.build_variant_job({"payload": {"variant_id": row["id"]}})
        after = one("SELECT status, note FROM media_variants WHERE id = %s", (row["id"],))
        assert after["status"] == "planned"
        assert "worker only" in after["note"]

    def test_a_conversion_failure_marks_the_variant_failed_with_the_reason(self, editor,
                                                                           monkeypatch):
        """A real conversion failure *is* about this rendition, so it becomes `failed` and the
        dashboard offers a retry that might work."""
        monkeypatch.setattr(media.video, "ffmpeg_available", lambda: (True, "ffmpeg"))
        monkeypatch.setattr(media.storage, "fetch_to",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("disk went away")))
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        row = one("""SELECT id FROM media_variants WHERE asset_id = %s AND status = 'planned'
                      LIMIT 1""", (a["id"],))
        with pytest.raises(OSError):
            media.build_variant_job({"payload": {"variant_id": row["id"]}})
        after = one("SELECT status, note FROM media_variants WHERE id = %s", (row["id"],))
        assert after["status"] == "failed"
        assert "disk went away" in after["note"]


class TestListing:
    def test_filters_compose(self, editor):
        insert_asset(kind="video", sha="v", filename="a.mp4")
        insert_asset(kind="image", sha="i", filename="b.png")
        assert len(media.list_assets(1, kind="video")) == 1
        assert len(media.list_assets(1, kind="image")) == 1
        assert len(media.list_assets(1)) == 2

    def test_search_escapes_like_syntax(self, editor):
        insert_asset(sha="a", filename="plain.mp4")
        assert media.list_assets(1, search="%") == []
        assert len(media.list_assets(1, search="plain")) == 1

    def test_the_listing_counts_ready_versions(self, editor):
        a = insert_asset()
        media.plan_variants(a["id"], 1, ["youtube"])
        q("""UPDATE media_variants SET status = 'ready'
              WHERE asset_id = %s AND purpose = 'primary'""", (a["id"],))
        row = media.list_assets(1)[0]
        assert row["variants"] == 3 and row["ready"] == 1

    def test_an_unprobed_asset_is_flagged(self, editor):
        insert_asset(probed=False)
        assert media.list_assets(1)[0]["probed"] is False
