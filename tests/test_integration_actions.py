import os
import unittest
from unittest.mock import patch

from growth_api.app.integrations import CONNECTORS, _configured, _probe, _safe_base


class IntegrationConfigTests(unittest.TestCase):
    def test_the_registered_connectors_are_exactly_the_expected_roster(self):
        """R20.8, R22.8. The expected keys stay a written-out set, and the name stops counting
        them. A literal is what catches a connector silently vanishing from the registry:
        deriving the expectation from `registry.FIRST_BATCH` would restate the very derivation
        under test, and a `len(CONNECTORS)` check would pass whatever the keys were. So a
        connector joining or leaving is meant to require a deliberate edit of this line. That is
        the opposite of the choice in `integrations_page`, which derives its counts from
        `len(CONNECTORS)` precisely because a stale literal there rendered `8/7` to an operator
        with nothing failing, while a stale literal here fails loudly."""
        self.assertEqual(
            {c.key for c in CONNECTORS},
            {"postmill", "twenty", "chatwoot", "posthog", "listmonk", "mautic", "n8n", "sentry"},
        )

    def test_rejects_unsafe_base_urls(self):
        for value in (
            "https://user:pass@example.com", "https://example.com?token=x",
            "file:///tmp/test", "http://example.com/path", "http://example.com:bad",
            "http://example.com#fragment", "//example.com",
        ):
            self.assertEqual(_safe_base(value), "", value)

    def test_accepts_local_http_origin(self):
        self.assertEqual(_safe_base("http://localhost:3000/"), "http://localhost:3000")

    def test_missing_credentials_is_not_configured(self):
        with patch.dict(os.environ, {}, clear=True):
            for connector in CONNECTORS:
                _, _, configured, _ = _configured(connector)
                self.assertFalse(configured, connector.key)

    def test_postmill_uses_raw_authorization_value(self):
        with patch.dict(os.environ, {"POSTMILL_BASE_URL": "http://localhost:4200", "POSTMILL_API_KEY": "pm_live_test"}, clear=True):
            _, headers, configured, _ = _configured(next(c for c in CONNECTORS if c.key == "postmill"))
            self.assertTrue(configured)
            self.assertEqual(headers["Authorization"], "pm_live_test")

    def test_n8n_uses_api_key_header(self):
        with patch.dict(os.environ, {"N8N_BASE_URL": "http://localhost:5678", "N8N_API_KEY": "test"}, clear=True):
            _, headers, configured, _ = _configured(next(c for c in CONNECTORS if c.key == "n8n"))
            self.assertTrue(configured)
            self.assertEqual(headers["X-N8N-API-KEY"], "test")

    def test_listmonk_basic_auth_requires_both_fields(self):
        c = next(c for c in CONNECTORS if c.key == "listmonk")
        with patch.dict(os.environ, {"LISTMONK_BASE_URL": "http://localhost:9000", "LISTMONK_USERNAME": "admin"}, clear=True):
            self.assertFalse(_configured(c)[2])
        with patch.dict(os.environ, {"LISTMONK_BASE_URL": "http://localhost:9000", "LISTMONK_USERNAME": "admin", "LISTMONK_PASSWORD": "test"}, clear=True):
            self.assertTrue(_configured(c)[2])
            self.assertTrue(_configured(c)[1]["Authorization"].startswith("Basic "))

    def test_posthog_health_probe_does_not_require_api_token(self):
        c = next(c for c in CONNECTORS if c.key == "posthog")
        with patch.dict(os.environ, {"POSTHOG_BASE_URL": "http://localhost:8000"}, clear=True):
            self.assertTrue(_configured(c)[2])

    def test_probe_does_not_leak_secret_or_url(self):
        c = next(c for c in CONNECTORS if c.key == "postmill")
        with patch.dict(os.environ, {"POSTMILL_BASE_URL": "http://127.0.0.1:1", "POSTMILL_API_KEY": "secret-value"}, clear=True):
            result = _probe(c)
        rendered = repr(result)
        self.assertNotIn("secret-value", rendered)
        self.assertNotIn("127.0.0.1", rendered)


if __name__ == "__main__":
    unittest.main()


class IntegrationActionTests(unittest.TestCase):
    def test_action_catalog_is_allowlisted(self):
        from growth_api.app.integrations import _ACTIONS
        self.assertIn(("postmill", "create_post_draft"), _ACTIONS)
        self.assertIn(("n8n", "list_workflows"), _ACTIONS)
        self.assertNotIn(("postmill", "arbitrary_url"), _ACTIONS)

    def test_postmill_action_forces_draft(self):
        from fastapi import HTTPException
        from growth_api.app.integrations import _validated_payload
        result = _validated_payload("postmill", "create_post_draft", {"content": "hello", "status": "published"})
        self.assertEqual(result["status"], "draft")

    def test_posthog_requires_event_and_distinct_id(self):
        from fastapi import HTTPException
        from growth_api.app.integrations import _validated_payload
        with self.assertRaises(HTTPException):
            _validated_payload("posthog", "capture_event", {"event": "signup"})

    def test_listmonk_rejects_invalid_email(self):
        from fastapi import HTTPException
        from growth_api.app.integrations import _validated_payload
        with self.assertRaises(HTTPException):
            _validated_payload("listmonk", "create_subscriber", {"email": "not-an-email"})

    def test_unknown_payload_fields_rejected(self):
        from fastapi import HTTPException
        from growth_api.app.integrations import _validated_payload
        with self.assertRaises(HTTPException):
            _validated_payload("twenty", "create_person", {"name": "Test", "password": "bad"})



class ProviderAuthRegressionTests(unittest.TestCase):
    def test_mautic_supports_oauth_bearer_default(self):
        c = next(c for c in CONNECTORS if c.key == "mautic")
        env = {"MAUTIC_BASE_URL": "https://mautic.example", "MAUTIC_API_TOKEN": "oauth-access-token"}
        with patch.dict(os.environ, env, clear=True):
            _, headers, configured, _ = _configured(c)
        self.assertTrue(configured)
        self.assertEqual(headers["Authorization"], "Bearer oauth-access-token")

    def test_mautic_supports_basic_auth_when_explicitly_selected(self):
        c = next(c for c in CONNECTORS if c.key == "mautic")
        env = {
            "MAUTIC_BASE_URL": "https://mautic.example",
            "MAUTIC_AUTH_MODE": "basic",
            "MAUTIC_USERNAME": "api-user",
            "MAUTIC_PASSWORD": "api-password",
        }
        with patch.dict(os.environ, env, clear=True):
            _, headers, configured, _ = _configured(c)
        self.assertTrue(configured)
        self.assertTrue(headers["Authorization"].startswith("Basic "))

    def test_mautic_basic_auth_requires_both_credentials(self):
        c = next(c for c in CONNECTORS if c.key == "mautic")
        env = {
            "MAUTIC_BASE_URL": "https://mautic.example",
            "MAUTIC_AUTH_MODE": "basic",
            "MAUTIC_USERNAME": "api-user",
        }
        with patch.dict(os.environ, env, clear=True):
            _, headers, configured, note = _configured(c)
        self.assertFalse(configured)
        self.assertNotIn("Authorization", headers)
        self.assertIn("MAUTIC_PASSWORD", note)
