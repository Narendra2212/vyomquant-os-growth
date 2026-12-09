"""Adobe Express: the integration state machine, what reaches a browser, and the manual path.

The adapter is mostly a state machine, and that is the honest shape: the Embed SDK needs
credentials from the Adobe Developer Console *and* Adobe's business approval, neither of which
this repository can grant itself and neither of which has been granted for this deployment. So
the tests that matter are the ones that prove the system does not claim otherwise.

Three properties are asserted hardest, because getting any of them wrong is a specific kind of
dishonesty:

- The SDK is not loaded, and `public_config()` is empty, in every state short of approval.
- No secret reaches browser-visible configuration, in any state.
- The manual export-and-import workflow is fully functional regardless, and writes the same rows
  an approved SDK would -- so approval landing is a configuration change, not a migration.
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

from growth_api.app import (adobe_express, auth, creative, main, migrate,  # noqa: E402
                            storage)
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)

#: A one-pixel PNG. `storage.check_type` verifies the PNG signature, so arbitrary bytes would be
#: refused by storage and the test would be asserting the wrong thing.
FAKE_PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 200)
FAKE_PDF = b"%PDF-1.7\n" + b"\x00" * 200
FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512

#: Every environment variable this adapter reads, so a test can clear the lot and know it is
#: starting from "nothing configured" rather than from whatever the shell happened to hold.
ADOBE_VARS = (
    "ADOBE_EXPRESS_ENABLED", "ADOBE_EXPRESS_SDK_ENABLED", "ADOBE_EXPRESS_CLIENT_ID",
    "ADOBE_EXPRESS_CLIENT_SECRET", "ADOBE_EXPRESS_APPROVAL_STATE",
    "ADOBE_EXPRESS_REDIRECT_ORIGIN", "ADOBE_EXPRESS_LAST_ERROR",
    "ADOBE_EXPRESS_API_ENABLED", "ADOBE_EXPRESS_SDK_SCRIPT_URL",
)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in ADOBE_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.test")
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")


def configure(monkeypatch, **values):
    """Set exactly the variables named, leaving every other Adobe variable unset."""
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def make_org(name="Adobe test org"):
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"{name} {tag}", f"adobeorg-{tag}"))["id"]


def make_user(role="editor", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"adobe-{tag}@x.test", f"Adobe {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


# =============================================================================================
# the state machine
# =============================================================================================

class TestIntegrationState:
    def test_nothing_configured_reads_as_not_configured(self):
        state = adobe_express.integration_state()
        assert state.state == "not_configured"
        assert state.sdk_may_load is False
        # The module stays visible; an operator has to be able to find out what access involves.
        assert any("manual" in step.lower() for step in state.next_steps)

    def test_enabled_without_approval_reads_as_approval_required(self, monkeypatch):
        """A new Embed SDK integration needs Adobe's business approval, and saying "approval
        required" is the difference between an honest gap and an implied one-click feature."""
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true")
        state = adobe_express.integration_state()
        assert state.state == "approval_required"
        assert state.sdk_may_load is False
        assert any("Developer Console" in step for step in state.next_steps)

    def test_a_requested_approval_reads_as_awaiting_access(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="requested")
        state = adobe_express.integration_state()
        assert state.state == "awaiting_access"
        assert state.sdk_may_load is False

    def test_approval_without_a_client_id_asks_for_credentials(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production")
        state = adobe_express.integration_state()
        assert state.sdk_may_load is False
        assert any("ADOBE_EXPRESS_CLIENT_ID" in step for step in state.next_steps)

    def test_credentials_without_the_sdk_flag_is_a_steady_state_not_an_error(self,
                                                                            monkeypatch):
        """A deployment may approve the integration before it wants operators using it."""
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        state = adobe_express.integration_state()
        assert state.state == "credentials_configured"
        assert state.sdk_may_load is False
        assert any("ADOBE_EXPRESS_SDK_ENABLED" in step for step in state.next_steps)

    def test_development_approval_loads_the_sdk_and_says_it_is_not_production(self,
                                                                             monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="development",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        state = adobe_express.integration_state()
        assert state.state == "development"
        assert state.sdk_may_load is True
        assert any("not approved for production" in step or "production" in step
                   for step in state.next_steps)

    def test_production_approval_is_the_only_fully_clear_state(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        state = adobe_express.integration_state()
        assert state.state == "production_approved"
        assert state.sdk_may_load is True
        assert state.next_steps == ()

    def test_a_recorded_handshake_failure_reads_as_disconnected(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test",
                  ADOBE_EXPRESS_LAST_ERROR="IMS rejected the redirect URI")
        state = adobe_express.integration_state()
        assert state.state == "disconnected"
        assert state.sdk_may_load is False
        # The manual path keeps working while the cause is found.
        assert adobe_express.manual_workflow_status()[0] is True

    def test_a_secret_without_its_client_id_is_a_named_configuration_error(self, monkeypatch):
        """The one genuinely contradictory configuration: someone pasted half a credential
        pair. Reporting "approval required" would send them to Adobe for what they already
        have."""
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_CLIENT_SECRET="server-side-secret")
        state = adobe_express.integration_state()
        assert state.state == "error"
        assert state.problem_var == "ADOBE_EXPRESS_CLIENT_ID"

    def test_a_missing_redirect_origin_is_a_named_configuration_error(self, monkeypatch):
        """Adobe's identity service refuses a handshake to an unregistered origin, so this is
        reported rather than discovered as a failure."""
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id")
        monkeypatch.delenv("GROWTH_PUBLIC_URL", raising=False)
        state = adobe_express.integration_state()
        assert state.state == "error"
        assert state.problem_var == "ADOBE_EXPRESS_REDIRECT_ORIGIN"

    def test_every_returnable_state_is_in_the_documented_table(self, monkeypatch):
        """The table is the specification, so a state outside it cannot be returned."""
        combinations = [
            {}, {"ADOBE_EXPRESS_ENABLED": "true"},
            {"ADOBE_EXPRESS_ENABLED": "true", "ADOBE_EXPRESS_APPROVAL_STATE": "requested"},
            {"ADOBE_EXPRESS_ENABLED": "true", "ADOBE_EXPRESS_APPROVAL_STATE": "development"},
            {"ADOBE_EXPRESS_ENABLED": "true",
             "ADOBE_EXPRESS_APPROVAL_STATE": "approved_production"},
            {"ADOBE_EXPRESS_ENABLED": "true", "ADOBE_EXPRESS_CLIENT_SECRET": "x"},
            {"ADOBE_EXPRESS_ENABLED": "true", "ADOBE_EXPRESS_SDK_ENABLED": "true",
             "ADOBE_EXPRESS_APPROVAL_STATE": "development",
             "ADOBE_EXPRESS_CLIENT_ID": "id"},
            {"ADOBE_EXPRESS_ENABLED": "true", "ADOBE_EXPRESS_SDK_ENABLED": "true",
             "ADOBE_EXPRESS_APPROVAL_STATE": "approved_production",
             "ADOBE_EXPRESS_CLIENT_ID": "id", "ADOBE_EXPRESS_LAST_ERROR": "boom"},
        ]
        for values in combinations:
            for name in ADOBE_VARS:
                monkeypatch.delenv(name, raising=False)
            configure(monkeypatch, **values)
            state = adobe_express.integration_state()
            assert state.state in adobe_express.STATES, (values, state.state)
            assert state.summary == adobe_express.STATES[state.state][0]
            assert state.sdk_may_load == adobe_express.STATES[state.state][1]

    def test_an_unrecognised_approval_value_falls_back_to_none(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_APPROVAL_STATE="definitely-approved-trust-me")
        assert adobe_express.approval_state() == "none"


class TestBrowserVisibleConfiguration:
    def test_no_configuration_reaches_a_browser_before_approval(self, monkeypatch):
        """Empty rather than partial, so a template cannot render an unapproved integration as
        a working one."""
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id")
        assert adobe_express.public_config() == {}

    def test_only_the_public_client_id_reaches_a_browser_once_approved(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_CLIENT_SECRET="server-side-secret-value",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        public = adobe_express.public_config()
        assert public["clientId"] == "public-client-id"
        assert "server-side-secret-value" not in str(public)
        # A closed dict with no passthrough: a secret cannot arrive by forgetting to filter.
        assert set(public) == {"clientId", "sdkVersion", "scriptUrl", "redirectOrigin",
                               "environment"}

    def test_the_rendered_page_never_contains_the_client_secret(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_CLIENT_SECRET="super-secret-adobe-value-9f1",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        user = make_user()
        response = client_for(user).get("/admin/creative/adobe")
        assert response.status_code == 200
        assert "super-secret-adobe-value-9f1" not in response.text
        assert "public-client-id" in response.text

    def test_the_sdk_version_targeted_is_the_current_one(self):
        """v1 and v2 are obsolete and are not built against."""
        assert adobe_express.SUPPORTED_SDK_VERSION == "v4"
        assert "/v4/" in adobe_express.DEFAULT_SDK_SCRIPT_URL

    def test_the_express_api_is_assessed_separately_from_the_sdk(self, monkeypatch):
        """Different product, different entitlement. Approval for one is not approval for the
        other, and no operation is implemented against the API."""
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="id",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        assert adobe_express.embed_sdk_status()[0] is True
        api_ok, api_why = adobe_express.express_api_status()
        assert api_ok is False
        assert "separate product" in api_why

    def test_enabling_the_api_flag_does_not_claim_an_implementation(self, monkeypatch):
        """Shipping an unverified client for a billable API would be worse than an honest
        gap, so the flag reports the gap rather than opening a code path."""
        configure(monkeypatch, ADOBE_EXPRESS_API_ENABLED="true")
        ok, why = adobe_express.express_api_status()
        assert ok is False
        assert "no Express API operation is implemented" in why


class TestBrandKit:
    def test_the_default_kit_invents_nothing(self):
        """Requirement 4.8 forbids inventing or overwriting brand assets, so the skeleton holds
        no colour values and no logo names."""
        kit = adobe_express.DEFAULT_BRAND_KIT
        assert kit["logo_variations"] == []
        assert kit["brand_colors"] == []
        assert all(not v for v in kit["typography"].values())

    def test_the_nine_documented_sections_are_present(self):
        assert set(adobe_express.DEFAULT_BRAND_KIT) == {
            "logo_variations", "brand_colors", "typography", "background_patterns",
            "button_styles", "cta_templates", "thumbnail_layouts", "social_post_templates",
            "disclaimer_placement"}

    def test_the_disclaimer_text_is_sourced_from_the_compliance_gate_not_stored(self):
        """A kit that carried its own copy of the required wording could drift from the
        disclaimer the gate actually enforces."""
        placement = adobe_express.DEFAULT_BRAND_KIT["disclaimer_placement"]
        assert "compliance.py" in placement["text_source"]
        assert "crypto" not in str(placement).lower()

    def test_unset_required_sections_are_reported_as_gaps(self):
        gaps = adobe_express.brand_kit_gaps({})
        assert set(gaps) == set(adobe_express.REQUIRED_KIT_SECTIONS)

    def test_a_filled_section_is_not_a_gap(self):
        gaps = adobe_express.brand_kit_gaps({
            "logo_variations": [{"asset_id": 1, "label": "primary"}],
            "brand_colors": ["#123456"],
            "typography": {"heading": "Inter", "body": "Inter", "mono": ""}})
        assert gaps == []

    def test_normalising_preserves_sections_an_operator_added(self):
        """Silently dropping a section someone added would lose their work."""
        kit = adobe_express.normalise_kit({"our_own_section": {"a": 1}})
        assert kit["our_own_section"] == {"a": 1}
        assert kit["brand_colors"] == []

    def test_a_section_stored_as_the_wrong_shape_does_not_break_a_renderer(self):
        kit = adobe_express.normalise_kit({"brand_colors": "not a list"})
        assert kit["brand_colors"] == []

    def test_the_kit_is_created_lazily_per_organisation(self):
        user = make_user()
        first = creative.brand_kit(user["org_id"])
        second = creative.brand_kit(user["org_id"])
        assert first["row"]["id"] == second["row"]["id"]
        assert len(q("SELECT id FROM adobe_brand_kits WHERE org_id = %s",
                     (user["org_id"],))) == 1

    def test_saving_a_kit_requires_a_signed_in_editor(self):
        user = make_user("viewer")
        response = client_for(user).post("/admin/creative/adobe/kit",
                                         data={"kit": "{}"})
        assert response.status_code == 403

    def test_an_editor_can_save_a_kit(self):
        user = make_user("editor")
        response = client_for(user).post(
            "/admin/creative/adobe/kit",
            data={"kit": '{"brand_colors": ["#0b0f17"]}'})
        assert response.status_code in (200, 303)
        kit = creative.brand_kit(user["org_id"])
        assert kit["kit"]["brand_colors"] == ["#0b0f17"]

    def test_invalid_json_is_refused_without_changing_the_kit(self):
        user = make_user("editor")
        creative.brand_kit(user["org_id"])
        response = client_for(user).post("/admin/creative/adobe/kit",
                                         data={"kit": "{not json"}, follow_redirects=False)
        assert response.status_code == 303
        assert "error" in response.headers["location"]


class TestImportValidation:
    def test_an_exported_design_is_accepted(self):
        kind, reference = adobe_express.validate_import(
            filename="thumbnail.png", design_kind="youtube_thumbnail")
        assert kind == "youtube_thumbnail"
        assert reference == ""

    def test_a_video_is_refused_with_a_pointer_to_the_right_form(self):
        """Express exports images and documents; an `.mp4` under this route would be a video
        mislabelled as a design."""
        with pytest.raises(adobe_express.AdobeImportInvalid, match="media library upload"):
            adobe_express.validate_import(filename="clip.mp4", design_kind="social_post")

    def test_an_unknown_design_kind_is_refused(self):
        with pytest.raises(adobe_express.AdobeImportInvalid, match="design kind"):
            adobe_express.validate_import(filename="a.png", design_kind="billboard")

    def test_the_design_kind_vocabulary_matches_the_schema(self):
        """The CHECK constraint in 019 carries the same values, so a kind added in one place and
        not the other is an insert that fails."""
        constraint = one("""SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint
                             WHERE conname = 'adobe_express_sessions_design_kind_check'""")
        assert constraint is not None
        for kind in adobe_express.DESIGN_KINDS:
            assert f"'{kind}'" in constraint["d"], kind

    def test_a_non_url_design_reference_is_refused(self):
        with pytest.raises(adobe_express.AdobeImportInvalid, match="https link"):
            adobe_express.validate_import(filename="a.png", design_kind="social_post",
                                          external_reference="my design, third tab")

    def test_a_valid_design_link_is_kept(self):
        _kind, reference = adobe_express.validate_import(
            filename="a.png", design_kind="social_post",
            external_reference="https://express.adobe.com/design/abc")
        assert reference == "https://express.adobe.com/design/abc"


# =============================================================================================
# the manual workflow, which has to be useful
# =============================================================================================

class TestManualImport:
    def test_the_manual_path_is_available_in_every_integration_state(self, monkeypatch):
        for values in ({}, {"ADOBE_EXPRESS_ENABLED": "true"},
                       {"ADOBE_EXPRESS_ENABLED": "true",
                        "ADOBE_EXPRESS_APPROVAL_STATE": "requested"}):
            for name in ADOBE_VARS:
                monkeypatch.delenv(name, raising=False)
            configure(monkeypatch, **values)
            assert adobe_express.manual_workflow_status()[0] is True

    def test_an_imported_design_becomes_a_media_asset_with_adobe_provenance(self):
        """The same rows an approved SDK would write, which is what makes approval a
        configuration change rather than a migration."""
        user = make_user("editor")
        client = client_for(user)
        response = client.post(
            "/admin/creative/adobe/import",
            files={"file": ("poster.png", FAKE_PNG, "image/png")},
            data={"design_kind": "poster", "brief": "Launch poster"},
            follow_redirects=False)
        assert response.status_code == 303, response.text
        assert "error" not in response.headers["location"]

        design = one("""SELECT * FROM adobe_express_sessions WHERE org_id = %s
                         ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert design["origin_path"] == "manual"
        assert design["session_status"] == "imported"
        assert design["design_kind"] == "poster"
        asset = one("SELECT * FROM media_assets WHERE id = %s", (design["media_asset_id"],))
        assert asset["provider"] == "adobe_express"
        assert asset["kind"] == "image"
        # The asset is in the one library, so /admin/media lists it like anything else.
        assert asset["storage_key"].startswith(f"org/{user['org_id']}/media/")

    def test_an_import_records_a_creative_session_and_usage(self):
        user = make_user("editor")
        client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("a.png", FAKE_PNG, "image/png")},
            data={"design_kind": "social_post"}, follow_redirects=False)
        session = one("""SELECT * FROM creative_sessions WHERE org_id = %s
                          AND provider = 'adobe_express' ORDER BY id DESC LIMIT 1""",
                      (user["org_id"],))
        assert session["source_type"] == "adobe_design"
        assert session["status"] == "completed"
        usage = one("""SELECT * FROM creative_provider_usage WHERE org_id = %s
                        AND provider = 'adobe_express' ORDER BY id DESC LIMIT 1""",
                    (user["org_id"],))
        assert usage["unit"] == "designs"
        assert float(usage["units_consumed"]) == 1
        # Adobe Express is not billed per design here, so no cost is invented.
        assert usage["estimated_cost"] is None

    def test_an_import_preserves_the_campaign_reference(self):
        user = make_user("editor")
        campaign = one("""INSERT INTO video_projects (org_id, title, topic, created_by)
                          VALUES (%s,'Launch','topic',%s) RETURNING *""",
                       (user["org_id"], user["id"]))
        client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("a.png", FAKE_PNG, "image/png")},
            data={"design_kind": "banner", "campaign_id": str(campaign["id"])},
            follow_redirects=False)
        design = one("""SELECT * FROM adobe_express_sessions WHERE org_id = %s
                         ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert design["campaign_id"] == campaign["id"]

    def test_a_pdf_export_is_importable(self):
        user = make_user("editor")
        response = client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("brochure.pdf", FAKE_PDF, "application/pdf")},
            data={"design_kind": "other"}, follow_redirects=False)
        assert response.status_code == 303
        assert "error" not in response.headers["location"]

    def test_a_video_import_is_refused_at_the_route(self):
        user = make_user("editor")
        response = client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("clip.mp4", FAKE_MP4, "video/mp4")},
            data={"design_kind": "social_post"}, follow_redirects=False)
        assert response.status_code == 303
        assert "error" in response.headers["location"]
        assert q("SELECT id FROM adobe_express_sessions WHERE org_id = %s",
                 (user["org_id"],)) == []

    def test_a_file_whose_bytes_do_not_match_its_extension_is_refused(self):
        """Storage's magic-byte check still runs; this route adds only what storage has no
        opinion about."""
        user = make_user("editor")
        response = client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("fake.png", b"not a png at all" + b"\x00" * 100, "image/png")},
            data={"design_kind": "social_post"}, follow_redirects=False)
        assert response.status_code == 303
        assert "error" in response.headers["location"]

    def test_importing_requires_editor(self):
        user = make_user("viewer")
        response = client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("a.png", FAKE_PNG, "image/png")},
            data={"design_kind": "social_post"})
        assert response.status_code == 403

    def test_an_unauthenticated_request_is_redirected_to_sign_in(self):
        response = TestClient(main.app).get("/admin/creative/adobe", follow_redirects=False)
        assert response.status_code == 303
        assert "/login" in response.headers["location"]

    def test_an_import_queues_the_metadata_job(self):
        """Reading an image's dimensions needs ffprobe, which the API host deliberately lacks."""
        user = make_user("editor")
        client_for(user).post(
            "/admin/creative/adobe/import",
            files={"file": ("a.png", FAKE_PNG, "image/png")},
            data={"design_kind": "social_post"}, follow_redirects=False)
        design = one("""SELECT * FROM adobe_express_sessions WHERE org_id = %s
                         ORDER BY id DESC LIMIT 1""", (user["org_id"],))
        assert q("SELECT 1 FROM jobs WHERE idempotency_key = %s",
                 (f"adobe:design:{design['id']}:import",))


class TestDashboard:
    def test_the_page_renders_with_nothing_configured(self):
        """The application must start and every page must render when no provider is
        configured; that is the whole point of reporting state rather than assuming it."""
        user = make_user()
        response = client_for(user).get("/admin/creative/adobe")
        assert response.status_code == 200
        assert "Adobe Express" in response.text
        # The manual path is offered even here.
        assert "Import a design" in response.text

    def test_the_page_does_not_offer_the_embedded_editor_before_approval(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true")
        user = make_user()
        response = client_for(user).get("/admin/creative/adobe")
        assert "adobe-express-host" not in response.text

    def test_the_page_offers_the_embedded_editor_once_approved(self, monkeypatch):
        configure(monkeypatch, ADOBE_EXPRESS_ENABLED="true",
                  ADOBE_EXPRESS_SDK_ENABLED="true",
                  ADOBE_EXPRESS_APPROVAL_STATE="approved_production",
                  ADOBE_EXPRESS_CLIENT_ID="public-client-id",
                  ADOBE_EXPRESS_REDIRECT_ORIGIN="https://growth.test")
        user = make_user()
        response = client_for(user).get("/admin/creative/adobe")
        assert "adobe-express-host" in response.text

    def test_the_creative_overview_renders_with_no_provider_configured(self, monkeypatch):
        for name in ADOBE_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv("VIZARD_ENABLED", raising=False)
        monkeypatch.delenv("VEO_ENABLED", raising=False)
        user = make_user()
        response = client_for(user).get("/admin/creative")
        assert response.status_code == 200
        # The page is now Recordings only: paid providers are not offered anywhere.
        assert "Recordings" in response.text
        for gone in ("Vizard AI clipping", "Adobe Express design", "Vizard clipping projects",
                     "Adobe Express designs"):
            assert gone not in response.text
