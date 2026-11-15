"""`call_action`: the single outbound entry point.

Feature: saas-data-integration
Validates: Requirements 19.1, 19.2, 22.3

`run_integration_action` had no tests over its request building or its error mapping -- the
existing integration tests cover `_configured`, `_probe` and `_validated_payload` only. So the
claim that extracting `call_action` preserved behaviour needed a check that did not exist yet,
and these are it: the status mapping, the body handling, the percent-encoding and the three
things an error message may never carry.

No socket is opened. `_build_opener` is replaced by a recorder that captures the prepared
request and returns a canned response, which is what makes the URL and the body assertable.
"""
import io
import os
import urllib.error

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402

from growth_api.app import integrations  # noqa: E402
from growth_api.app.integrations import call_action  # noqa: E402

#: The origin and credential every test configures. Both are asserted absent from error
#: messages, so they are distinctive strings rather than realistic ones.
BASE = "https://twenty.example"
SECRET = "twenty-secret-token-value"
ENV = {"TWENTY_BASE_URL": BASE, "TWENTY_API_KEY": SECRET}

#: A marker for a response body, so a leak of one into a message is unmistakable.
BODY_MARKER = "response-body-marker"


class _Response:
    """Just enough of an http.client.HTTPResponse for the context manager in call_action."""

    def __init__(self, status: int, raw: bytes):
        self.status = status
        self._raw = raw

    def read(self, _limit=None) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _Recorder:
    """An opener that records the request instead of sending it."""

    def __init__(self, status=200, raw=b'{"ok": true}', error=None):
        self.status = status
        self.raw = raw
        self.error = error
        self.request = None
        self.timeout = None

    def open(self, request, timeout=None):
        self.request = request
        self.timeout = timeout
        if self.error is not None:
            raise self.error
        return _Response(self.status, self.raw)


@pytest.fixture
def recorder(monkeypatch):
    """A configured Twenty connector and an opener that never reaches the network."""
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    rec = _Recorder()
    monkeypatch.setattr(integrations, "_build_opener", lambda: rec)
    return rec


def _http_error(code: int) -> urllib.error.HTTPError:
    """An HTTPError whose URL carries the credential and whose body carries the marker, so a
    message built from either is caught rather than assumed absent."""
    return urllib.error.HTTPError(
        BASE + "/rest/people?token=" + SECRET, code, "status line",
        {"X-Request-Id": "header-value"}, io.BytesIO(BODY_MARKER.encode()))


def test_an_unknown_pair_is_refused_before_any_request(recorder):
    """R19.1. The catalog is the allow-list, so a pair absent from it never reaches a socket."""
    with pytest.raises(HTTPException) as exc:
        call_action("twenty", "delete_everything")
    assert exc.value.status_code == 404
    assert recorder.request is None


def test_a_missing_path_parameter_is_refused_and_named(recorder):
    """Fails closed. The old code sent the literal brace and the remote end answered 404,
    which reads like a missing record rather than a missing argument."""
    with pytest.raises(HTTPException) as exc:
        call_action("twenty", "update_person", payload={"name": "A"})
    assert exc.value.status_code == 422
    assert "person_id" in exc.value.detail
    assert recorder.request is None


def test_an_unused_path_parameter_is_refused_and_named(recorder):
    """A caller passing a parameter the template does not use has misread the template."""
    with pytest.raises(HTTPException) as exc:
        call_action("twenty", "list_people", path_params={"person_id": "p1"})
    assert exc.value.status_code == 422
    assert "unused" in exc.value.detail and "person_id" in exc.value.detail
    assert recorder.request is None


@pytest.mark.parametrize("raw,encoded", [
    ("a/b", "a%2Fb"),
    ("a?b", "a%3Fb"),
    ("a#b", "a%23b"),
    ("a b@x.com", "a%20b%40x.com"),
    ("../../etc/passwd", "..%2F..%2Fetc%2Fpasswd"),
])
def test_a_path_parameter_cannot_introduce_structure(recorder, raw, encoded):
    """R19.2. Percent-encoded with an empty safe set, so a parameter is data and never a new
    path segment, query parameter or fragment. The traversal case is the one that matters."""
    call_action("twenty", "update_person", path_params={"person_id": raw}, payload={"name": "A"})
    url = recorder.request.full_url
    assert encoded in url, url
    assert url.startswith(BASE + "/rest/people/")
    assert raw not in url.replace(encoded, ""), url


@pytest.mark.parametrize("code,expected,fragment", [
    (401, 502, "rejected credentials or permissions"),
    (403, 502, "rejected credentials or permissions"),
    (429, 503, "rate-limited"),
    (404, 502, "returned HTTP 404"),
    (500, 502, "returned HTTP 500"),
])
def test_the_status_mapping_is_unchanged(recorder, monkeypatch, code, expected, fragment):
    """The mapping the admin route has always used, now asserted for the first time."""
    recorder.error = _http_error(code)
    with pytest.raises(HTTPException) as exc:
        call_action("twenty", "list_people")
    assert exc.value.status_code == expected
    assert fragment in exc.value.detail


def test_an_unreachable_host_names_only_the_exception_type(recorder):
    """A transport failure names the exception type and nothing about the destination."""
    recorder.error = urllib.error.URLError(OSError(111, "Connection refused"))
    with pytest.raises(HTTPException) as exc:
        call_action("twenty", "list_people")
    assert exc.value.status_code == 502
    assert "URLError" in exc.value.detail
    assert "111" not in exc.value.detail and "refused" not in exc.value.detail.lower()


@pytest.mark.parametrize("error", [
    401, 403, 429, 500,
])
def test_no_message_carries_a_credential_an_origin_or_a_response_body(recorder, error):
    """R22.3. The three things an outbound failure must never echo. Asserted against a URL
    that holds the credential and a body that holds a marker, so absence is evidence."""
    recorder.error = _http_error(error)
    with pytest.raises(HTTPException) as exc:
        call_action("twenty", "list_people")
    detail = str(exc.value.detail)
    assert SECRET not in detail
    assert "twenty.example" not in detail
    assert BODY_MARKER not in detail
    assert "header-value" not in detail


def test_a_read_sends_no_body_and_returns_the_parsed_response(recorder):
    recorder.raw = b'{"data": [1, 2]}'
    status, body = call_action("twenty", "list_people")
    assert (status, body) == (200, {"data": [1, 2]})
    assert recorder.request.data is None
    assert recorder.request.get_method() == "GET"


def test_a_write_sends_the_prepared_body_verbatim(recorder):
    """`call_action` serialises what it is given. The allow-list runs in
    `run_integration_action`, which is the surface taking untrusted input."""
    status, _body = call_action("twenty", "update_person",
                               path_params={"person_id": "p1"},
                               payload={"name": "Asha"})
    assert status == 200
    assert recorder.request.data == b'{"name":"Asha"}'
    assert recorder.request.get_method() == "PATCH"


def test_a_non_json_response_is_wrapped_rather_than_raised(recorder):
    recorder.raw = b"<html>not json</html>"
    _status, body = call_action("twenty", "list_people")
    assert body["text_response"] == "<html>not json</html>"


def test_the_timeout_is_passed_through(recorder):
    call_action("twenty", "list_people", timeout=3)
    assert recorder.timeout == 3


def test_the_route_still_returns_its_envelope(recorder):
    """The delegation preserved what the admin route answers."""
    recorder.raw = b'{"id": "p1"}'
    answer = integrations.run_integration_action("twenty", "list_people")
    assert answer == {"provider": "twenty", "action": "list_people", "ok": True,
                      "http_status": 200, "data": {"id": "p1"}}


def test_the_route_cannot_reach_an_action_whose_path_needs_a_parameter(recorder):
    """Deliberate: this route takes a body, not path parameters, so a caller-controlled path
    segment cannot arrive over HTTP. CRM_Sync and Error_Bridge supply theirs directly."""
    with pytest.raises(HTTPException) as exc:
        integrations.run_integration_action("twenty", "update_person", {"name": "A"})
    assert exc.value.status_code == 422
    assert "person_id" in exc.value.detail
