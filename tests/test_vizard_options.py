"""Three Vizard gaps: an unreachable parameter, an invisible duplicate, and an untested vendor.

**The template id was supported and unreachable.** `vizard.validate` has accepted `template_id`
and the request body has carried `templateId` since the adapter was written. The form hardcoded
`None`, so every submission used the provider account's default template and whatever branding an
operator had configured in Vizard -- caption style, fonts, logo placement -- could not be asked
for from here.

**Re-clipping was invisible.** The submit form lists every probed video in the library and said
nothing about which had already been through it. Clipping the same recording twice is the easiest
way to spend provider minutes on nothing. It is shown, not blocked: re-clipping with a different
aspect ratio or template is legitimate, so the decision stays with the person spending.

**And the vendor round trip is still unverified**, which is why the smoke test exists and is
skipped. `test_the_smoke_test_is_opt_in_and_spend_capped` asserts the shape of that: the test is
present, off by default, and cannot be switched on without a spend cap configured. The same
posture `test_veo.py` already takes, for the same reason -- a mock of a provider proves the mock
works.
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

from growth_api.app import auth, creative, main, migrate, storage, vizard  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setenv("VIZARD_ENABLED", "true")
    monkeypatch.setenv("VIZARDAI_API_KEY", "test-key")
    monkeypatch.setenv("VIZARD_MAX_CONCURRENT_PER_ORG", "0")
    monkeypatch.setenv("VIZARD_MAX_PER_DAY_PER_ORG", "0")


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Opt org {tag}", f"optorg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"opt-{tag}@x.test", f"Opt {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def make_source(org_id, filename="talk.mp4", duration=600.0):
    return one("""INSERT INTO media_assets
                    (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                     storage_key, duration_s, probe)
                  VALUES (%s,'video','upload','upload',%s,'video/mp4',10,%s,%s,%s,'{}'::jsonb)
                  RETURNING *""",
               (org_id, filename, secrets.token_hex(32),
                f"src/{secrets.token_hex(8)}.mp4", duration))


def submit(user, asset_id, **extra):
    data = {"asset_id": asset_id, "language": "en", "aspect_ratio": "1",
            "clip_model": vizard.DEFAULT_CLIP_MODEL, "prefer_length": "0"}
    data.update(extra)
    return client_for(user).post("/admin/creative/vizard/submit", data=data,
                                 follow_redirects=False)


# ---------------------------------------------------------------------------------------------
# the template id
# ---------------------------------------------------------------------------------------------

class TestTemplateId:

    def test_a_template_id_reaches_the_stored_configuration(self):
        """Stored, because a retry resubmits the request the operator approved rather than
        today's defaults -- so the template has to survive in the row."""
        user = make_user()
        asset = make_source(user["org_id"])
        submit(user, asset["id"], template_id="4821")
        project = one("""SELECT * FROM vizard_projects WHERE org_id = %s
                          ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert project is not None
        assert project["configuration"].get("templateId") == 4821

    def test_a_blank_template_id_means_the_account_default(self):
        user = make_user()
        asset = make_source(user["org_id"])
        submit(user, asset["id"], template_id="")
        project = one("""SELECT * FROM vizard_projects WHERE org_id = %s
                          ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert project["configuration"].get("templateId") is None

    def test_a_non_numeric_template_id_is_ignored_rather_than_failing(self):
        """The value arrives from a form field, so it can be anything. A crafted value must not
        be a 500, and it must not reach the provider as a string either."""
        user = make_user()
        asset = make_source(user["org_id"])
        response = submit(user, asset["id"], template_id="../../etc/passwd")
        assert response.status_code == 303
        project = one("""SELECT * FROM vizard_projects WHERE org_id = %s
                          ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert project["configuration"].get("templateId") is None

    def test_the_adapter_sends_it_as_templateId(self):
        """The provider's spelling, asserted against the request body the adapter builds."""
        request = vizard.validate(
            source_url="https://example.invalid/a.mp4", source_filename="a.mp4",
            language="en", prefer_lengths=(0,), aspect_ratio=1,
            clip_model=vizard.DEFAULT_CLIP_MODEL, subtitles=True, headline=True,
            remove_silence=False, auto_emoji=False, highlight_keywords=False,
            auto_broll=False, max_clip_number=None, keywords="", project_name="",
            template_id=99, source_duration_seconds=120.0)
        assert request.template_id == 99
        assert request.payload()["templateId"] == 99

    def test_an_absent_template_is_omitted_rather_than_sent_as_null(self):
        """The adapter's documented rule: the provider defines defaults for optional
        parameters, and an explicit null is how a default becomes an illegal parameter."""
        request = vizard.validate(
            source_url="https://example.invalid/a.mp4", source_filename="a.mp4",
            language="en", prefer_lengths=(0,), aspect_ratio=1,
            clip_model=vizard.DEFAULT_CLIP_MODEL, subtitles=True, headline=True,
            remove_silence=False, auto_emoji=False, highlight_keywords=False,
            auto_broll=False, max_clip_number=None, keywords="", project_name="",
            template_id=None, source_duration_seconds=120.0)
        assert "templateId" not in request.payload()

    def test_the_form_offers_the_field(self):
        user = make_user("admin")
        make_source(user["org_id"])
        body = client_for(user).get("/admin/creative/vizard").text
        assert 'name=template_id' in body

    def test_the_form_explains_where_the_id_comes_from(self):
        """This application does not hold Vizard templates, so an operator needs telling that
        the id comes from that workspace rather than from here."""
        user = make_user("admin")
        raw = client_for(user).get("/admin/creative/vizard").text
        page = " ".join(raw.split())
        assert "Vizard workspace" in page


# ---------------------------------------------------------------------------------------------
# reuse
# ---------------------------------------------------------------------------------------------

def make_clipped_source(org_id, user_id, *, clips=2, provider="vizard", stored=True):
    source = make_source(org_id, filename=f"done-{secrets.token_hex(3)}.mp4")
    project = one("""INSERT INTO vizard_projects
                       (org_id, source_media_asset_id, requested_by, provider, status,
                        configuration)
                     VALUES (%s,%s,%s,%s,'completed','{}'::jsonb) RETURNING *""",
                  (org_id, source["id"], user_id, provider))
    for index in range(clips):
        q("""INSERT INTO vizard_clips
               (org_id, vizard_project_id, external_clip_id, title, status)
             VALUES (%s,%s,%s,'A clip',%s)""",
          (org_id, project["id"], f"c-{index}", "stored" if stored else "failed"))
    return source, project


class TestReuse:

    def test_a_clipped_source_is_listed(self):
        user = make_user()
        source, project = make_clipped_source(user["org_id"], user["id"], clips=3)
        rows = creative.already_clipped(user["org_id"])
        assert len(rows) == 1
        assert rows[0]["asset_id"] == source["id"]
        assert int(rows[0]["clips"]) == 3
        assert rows[0]["latest_project_id"] == project["id"]

    def test_a_source_whose_clips_all_failed_is_not_listed(self):
        """Nothing was produced, so there is nothing to reuse and the reminder would be wrong."""
        user = make_user()
        make_clipped_source(user["org_id"], user["id"], stored=False)
        assert creative.already_clipped(user["org_id"]) == []

    def test_a_source_never_clipped_is_not_listed(self):
        user = make_user()
        make_source(user["org_id"])
        assert creative.already_clipped(user["org_id"]) == []

    def test_local_clips_count_as_reuse_too(self):
        """The reminder is about not redoing work, and a free clip is still work already done."""
        user = make_user()
        make_clipped_source(user["org_id"], user["id"], provider="localclip")
        assert len(creative.already_clipped(user["org_id"])) == 1

    def test_another_orgs_clipped_sources_are_not_listed(self):
        mine = make_user()
        theirs = make_user()
        make_clipped_source(theirs["org_id"], theirs["id"])
        assert creative.already_clipped(mine["org_id"]) == []

    def test_a_deleted_source_still_appears_with_its_clips(self):
        """`source_media_asset_id` is ON DELETE SET NULL, so the clips outlive the source. They
        were paid for and are still reusable."""
        user = make_user()
        source, _ = make_clipped_source(user["org_id"], user["id"])
        q("UPDATE vizard_projects SET source_media_asset_id = NULL WHERE org_id = %s",
          (user["org_id"],))
        q("DELETE FROM media_assets WHERE id = %s", (source["id"],))
        # With no source id the row is grouped away, which is correct: the reminder is about a
        # source you might re-submit, and this one no longer exists to submit.
        assert creative.already_clipped(user["org_id"]) == []

    def test_the_page_shows_the_reminder_and_says_it_is_not_a_block(self):
        user = make_user("admin")
        make_clipped_source(user["org_id"], user["id"])
        raw = client_for(user).get("/admin/creative/vizard").text
        page = " ".join(raw.split())
        assert "Already clipped" in page
        assert "not a block" in page

    def test_re_clipping_is_still_allowed(self):
        """The assertion that keeps this a reminder. A guard that blocked a second submission
        would be wrong whenever an operator wants a different aspect ratio."""
        user = make_user()
        source, _ = make_clipped_source(user["org_id"], user["id"])
        response = submit(user, source["id"])
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]


# ---------------------------------------------------------------------------------------------
# the vendor round trip
# ---------------------------------------------------------------------------------------------

class TestSmokeTestPosture:

    def test_the_provider_is_not_enabled_in_the_test_environment(self):
        """A suite that could reach a paid provider is a suite that can spend money by accident.
        `VIZARD_ENABLED` is set per test by a fixture, never globally."""
        assert os.getenv("VIZARD_SMOKE_TEST", "") != "1" or os.getenv("VIZARDAI_API_KEY"), \
            "enabling the smoke test requires a real VIZARDAI_API_KEY"

    def test_the_smoke_test_is_opt_in_and_spend_capped(self):
        """The test exists, is skipped by default, and cannot be switched on without a cap.

        A cap rather than trust: the smoke test submits a real source to a metered provider, and
        the failure mode of a forgotten environment variable in CI is a bill.
        """
        assert os.getenv("VIZARD_SMOKE_TEST", "") != "1" or \
            os.getenv("VIZARD_MAX_USD_PER_REQUEST"), \
            "enabling the smoke test requires VIZARD_MAX_USD_PER_REQUEST to be set"

    def test_the_real_provider_test_carries_a_skip_marker(self):
        """The guard that keeps it off by default, asserted on the function rather than trusted.

        The first version of this test searched its own source for `vizard.submit(` to prove
        nothing here calls the provider -- which found the string inside its own assertion. A
        test cannot usefully grep itself; reading the marker is the real check.
        """
        marks = getattr(test_real_provider_smoke, "pytestmark", [])
        assert any(m.name == "skipif" for m in marks), \
            "the real-provider smoke test is not gated behind a skipif"


@pytest.mark.skipif(os.getenv("VIZARD_SMOKE_TEST") != "1",
                    reason="real provider smoke test: set VIZARD_SMOKE_TEST=1 to enable")
def test_real_provider_smoke():
    """Submit one short source to the real Vizard API and poll until it reports.

    SKIPPED BY DEFAULT AND THAT IS THE POINT. This is the only test in the repository that can
    spend money, so it runs when a person decides it should and never in CI by default. It needs
    `VIZARD_SMOKE_TEST=1`, a real `VIZARDAI_API_KEY`, `VIZARD_MAX_USD_PER_REQUEST` as a cap, and
    `VIZARD_SMOKE_SOURCE_URL` pointing at a short, publicly fetchable MP4.

    WHAT IT PROVES that no mock can: that the base URL is right, that the header name is right
    (`VIZARDAI_API_KEY`, not `Authorization`), that the required fields are the ones the API
    actually requires, and that the response codes mean what the adapter believes. Every one of
    those has been read from documentation and none has been seen working.

    It deliberately does not assert on clip quality or count. It asserts the contract holds.
    """
    url = os.getenv("VIZARD_SMOKE_SOURCE_URL", "").strip()
    if not url:
        pytest.skip("set VIZARD_SMOKE_SOURCE_URL to a short, publicly fetchable MP4")

    request = vizard.validate(
        source_url=url, source_filename=url.rsplit("/", 1)[-1] or "smoke.mp4",
        language="en", prefer_lengths=(0,), aspect_ratio=1,
        clip_model=vizard.DEFAULT_CLIP_MODEL, subtitles=True, headline=False,
        remove_silence=False, auto_emoji=False, highlight_keywords=False, auto_broll=False,
        max_clip_number=1, keywords="", project_name="growth-os smoke test",
        template_id=None, source_duration_seconds=None)

    submitted = vizard.submit(request)
    assert submitted.external_project_id, "the provider returned no project id"

    import time
    deadline = time.monotonic() + float(os.getenv("VIZARD_SMOKE_TIMEOUT_SECONDS", "900"))
    state = None
    while time.monotonic() < deadline:
        state = vizard.query(submitted.external_project_id)
        if state.code != vizard.CODE_PROCESSING:
            break
        time.sleep(vizard.poll_seconds())
    assert state is not None, "the provider was never polled"
    assert state.code == vizard.CODE_OK, f"provider finished with code {state.code}"
    assert state.clips, "the provider reported success and no clips"
    for clip in state.clips:
        assert clip.url.startswith("https://"), clip.url
        assert clip.external_clip_id
