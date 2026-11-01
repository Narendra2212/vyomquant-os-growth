"""Unit tests for growth_api/app/safe.py (spec task 6.2).

Requirements 8.2, 8.3 and 8.4. The point of safe_detail is that it cannot be handed a value,
so most of these assert a rejection rather than an output.
"""
import logging

import pytest

from growth_api.app import safe


def _record(msg, args=None):
    return logging.LogRecord("t", logging.INFO, "p", 1, msg, args, None)


class TestSafeDetailRejects:
    """safe_detail accepts three input kinds and nothing else (R8.2, R8.3)."""

    @pytest.mark.parametrize("value", [
        "https://posthog.example.com",
        "http://10.0.0.4:8000/api",
        "postgresql://growth:growth@host/db",
    ])
    def test_rejects_a_url(self, value):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail(safe.Reason.NOT_CONFIGURED, check_vars=[value])

    @pytest.mark.parametrize("value", [
        "{\"error\": \"invalid token\"}",
        "<html>403 Forbidden</html>",
    ])
    def test_rejects_a_response_body(self, value):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail(safe.Reason.HTTP_ERROR, check_vars=[value])

    @pytest.mark.parametrize("value", [
        "sk-live-abcdef123456",
        "Bearer abc123",
        "lowercase_name",
    ])
    def test_rejects_an_environment_value(self, value):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail(safe.Reason.AUTH_REJECTED, check_vars=[value])

    def test_rejects_a_free_form_reason(self):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail("anything could go here")

    def test_rejects_a_non_integer_status(self):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail(safe.Reason.HTTP_ERROR, http_status="401")

    def test_rejects_a_non_exception(self):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail(safe.Reason.PROBE_ERROR, exception="boom")


class TestSafeDetailAccepts:
    def test_accepts_a_variable_name(self):
        out = safe.safe_detail(safe.Reason.NOT_CONFIGURED, check_vars=["POSTHOG_PROJECT_KEY"])
        assert "POSTHOG_PROJECT_KEY" in out

    def test_renders_only_the_exception_type_name(self):
        out = safe.safe_detail(safe.Reason.UNREACHABLE, exception=TimeoutError("connect to 10.0.0.4 failed"))
        assert "TimeoutError" in out
        assert "10.0.0.4" not in out

    def test_renders_the_status_code(self):
        assert "429" in safe.safe_detail(safe.Reason.RATE_LIMITED, http_status=429)

    def test_every_reason_has_a_template(self):
        for reason in safe.Reason:
            assert safe.safe_detail(reason)

    def test_names_are_sorted_and_deduplicated(self):
        """Uses real registry names: once the registry is populated, membership is enforced."""
        out = safe.safe_detail(
            safe.Reason.NOT_CONFIGURED,
            check_vars=["TWENTY_API_KEY", "CHATWOOT_API_TOKEN", "TWENTY_API_KEY"],
        )
        assert out.count("TWENTY_API_KEY") == 1
        assert out.index("CHATWOOT_API_TOKEN") < out.index("TWENTY_API_KEY")

    def test_membership_is_enforced_once_the_registry_is_populated(self):
        """A well-shaped name that no entry declares is still refused (R8.3).

        This is the tightening the design promised: while the registry was empty the check fell
        back to the name pattern, and it narrows automatically once entries exist.
        """
        from growth_api.app import registry

        assert registry.declared_env_names(), "registry should be populated by now"
        assert "MADE_UP_KEY" not in registry.declared_env_names()
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_detail(safe.Reason.NOT_CONFIGURED, check_vars=["MADE_UP_KEY"])


class TestSafeHttpException:
    def test_detail_comes_from_safe_detail(self):
        ex = safe.safe_http_exception(502, safe.Reason.AUTH_REJECTED, http_status=403)
        assert ex.status_code == 502
        assert ex.detail == safe.safe_detail(safe.Reason.AUTH_REJECTED, http_status=403)

    def test_rejects_a_free_form_detail(self):
        with pytest.raises(safe.UnsafeDetail):
            safe.safe_http_exception(502, "something went wrong")


class TestRedactingFilter:
    """R8.4: no header value and no credential value survives in a record."""

    @pytest.mark.parametrize("header,secret", [
        ("Authorization", "abc123xyz"),
        ("api_access_token", "tok_9f8e7d6c"),
        ("X-N8N-API-KEY", "n8nkey000111"),
    ])
    def test_removes_each_header_value(self, header, secret):
        r = _record("sending " + header + ": " + secret + " to product")
        assert safe.RedactingFilter().filter(r) is True
        out = r.getMessage()
        assert secret not in out
        assert safe.REDACTED in out

    def test_keeps_the_scheme_but_redacts_the_token(self):
        r = _record("Authorization: Bearer abc123xyz tail")
        safe.RedactingFilter().filter(r)
        out = r.getMessage()
        assert "abc123xyz" not in out
        assert "Bearer" in out

    def test_leaves_the_rest_of_the_message_intact(self):
        r = _record("probe listmonk Authorization: Bearer zzz99999 status=200 took=14ms")
        safe.RedactingFilter().filter(r)
        out = r.getMessage()
        assert "probe listmonk" in out
        assert "status=200" in out
        assert "took=14ms" in out
        assert "zzz99999" not in out

    def test_redacts_a_value_passed_as_an_argument(self):
        r = _record("api_access_token=%s tail", ("abcdef123456",))
        safe.RedactingFilter().filter(r)
        assert "abcdef123456" not in r.getMessage()

    def test_does_not_corrupt_placeholder_formatting(self):
        r = _record("plain %s and %d", ("x", 7))
        safe.RedactingFilter().filter(r)
        assert r.getMessage() == "plain x and 7"

    def test_never_raises_on_an_odd_record(self):
        r = _record(object())
        assert safe.RedactingFilter().filter(r) is True
        r2 = _record("too many %s %s", ("only-one",))
        assert safe.RedactingFilter().filter(r2) is True
