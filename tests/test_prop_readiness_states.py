"""Property 6: readiness never reports connected without a successful authenticated probe.

Feature: unified-platform-integration
Property 6: Readiness never reports connected without a successful authenticated probe
Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10

Every outcome is scripted through the _build_opener seam, so no test here touches a network.
"""
import io
import os
import urllib.error
from contextlib import contextmanager

from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import integrations as I
from growth_api.app import readiness as R

STATES = R.STATES


class _Resp:
    def __init__(self, status):
        self.status = status

    def read(self, _n=None):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class _Opener:
    """Scripted transport. Mirrors the one method _probe calls."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        kind = self.outcome
        if isinstance(kind, int):
            if 200 <= kind < 300:
                return _Resp(kind)
            raise urllib.error.HTTPError(
                "https://x.example/probe", kind, "scripted", {}, io.BytesIO(b"body")
            )
        if kind == "timeout":
            raise TimeoutError("scripted")
        if kind == "urlerror":
            raise urllib.error.URLError("scripted")
        if kind == "oserror":
            raise OSError("scripted")
        raise RuntimeError("scripted unexpected")


@contextmanager
def _env(**pairs):
    previous = {k: os.environ.get(k) for k in pairs}
    try:
        for k, v in pairs.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in previous.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def _opener(outcome):
    original = I._build_opener
    stub = _Opener(outcome)
    I._build_opener = lambda: stub
    try:
        yield stub
    finally:
        I._build_opener = original


#: A bearer connector is the simplest fully-authenticated shape.
CONNECTOR = next(c for c in I.CONNECTORS if c.auth_kind == "bearer")

#: Pinned (task 16.8). `CONNECTORS` follows the registry's case-folded label order, and the
#: Error_Bridge added `sentry` -- also a bearer connector. Mautic still sorts ahead of it, so the
#: selection is unchanged, but it was one label away from moving and nothing here would have said
#: so. Three bearer connectors now exist (mautic, sentry, twenty); this names which one the
#: assertions below are about.
assert CONNECTOR.key == "mautic", CONNECTOR.key

OUTCOMES = st.sampled_from([200, 201, 204, 400, 401, 403, 404, 418, 429, 500, 503,
                            "timeout", "urlerror", "oserror", "unexpected"])


def _probe_with(outcome, base="https://product.example", token="tok"):
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: token,
                 CONNECTOR.probe_path_env: "/probe"}):
        with _opener(outcome) as stub:
            result = I._probe(CONNECTOR)
    return result, stub


@settings(max_examples=120, deadline=None)
@given(outcome=OUTCOMES)
def test_the_reported_state_is_always_one_of_the_eight(outcome):
    """R4.1. Nothing outside the closed vocabulary may escape."""
    result, _ = _probe_with(outcome)
    assert R._normalise(result["status"]) in STATES


@settings(max_examples=120, deadline=None)
@given(outcome=OUTCOMES)
def test_connected_only_for_a_2xx(outcome):
    """R4.5 and the core of the property: connected iff the product returned 2xx."""
    result, _ = _probe_with(outcome)
    is_2xx = isinstance(outcome, int) and 200 <= outcome < 300
    assert (result["status"] == "connected") == is_2xx, (outcome, result["status"])


@settings(max_examples=60, deadline=None)
@given(code=st.sampled_from([401, 403]))
def test_a_rejected_credential_is_auth_error(code):
    """R4.6."""
    result, _ = _probe_with(code)
    assert result["status"] == "auth_error"


def test_a_404_is_endpoint_mismatch_and_names_the_path_variable():
    """R4.7: the operator needs to know which variable to check."""
    result, _ = _probe_with(404)
    assert result["status"] == "endpoint_mismatch"
    assert CONNECTOR.probe_path_env in result["detail"]


@settings(max_examples=60, deadline=None)
@given(code=st.sampled_from([400, 418, 429, 500, 503]))
def test_another_status_is_http_error_carrying_the_code(code):
    """R4.8."""
    result, _ = _probe_with(code)
    assert result["status"] == "http_error"
    assert result["http_status"] == code


@settings(max_examples=60, deadline=None)
@given(kind=st.sampled_from(["timeout", "urlerror", "oserror"]))
def test_a_transport_failure_is_unreachable(kind):
    """R4.9."""
    result, _ = _probe_with(kind)
    assert result["status"] == "unreachable"


def test_an_unexpected_exception_is_probe_error():
    """R4.10, and the rename task 7.2 landed: the catch-all no longer says error."""
    result, _ = _probe_with("unexpected")
    assert result["status"] == "probe_error"


@settings(max_examples=60, deadline=None)
@given(outcome=OUTCOMES)
def test_an_unset_base_url_never_probes(outcome):
    """R4.2: configuration is checked before a socket is opened."""
    with _env(**{CONNECTOR.base_env: None, CONNECTOR.token_env: "tok"}):
        with _opener(outcome) as stub:
            result = I._probe(CONNECTOR)
    assert result["status"] == "not_configured"
    assert stub.calls == 0


@settings(max_examples=60, deadline=None)
@given(outcome=OUTCOMES)
def test_a_missing_credential_never_probes(outcome):
    """R4.4: an absent credential is a configuration fact, not a network question."""
    with _env(**{CONNECTOR.base_env: "https://product.example", CONNECTOR.token_env: None}):
        with _opener(outcome) as stub:
            result = I._probe(CONNECTOR)
    assert result["status"] == "not_configured"
    assert stub.calls == 0


@settings(max_examples=60, deadline=None)
@given(bad=st.sampled_from(["probe", "//evil.example/x", "", "C:\\\\x"]))
def test_a_probe_path_that_is_not_a_single_rooted_path_never_probes(bad):
    """R4.3: a bad path would resolve somewhere the operator did not configure."""
    with _env(**{CONNECTOR.base_env: "https://product.example", CONNECTOR.token_env: "tok",
                 CONNECTOR.probe_path_env: bad}):
        with _opener(200) as stub:
            result = I._probe(CONNECTOR)
    if bad == "":
        assert result["status"] == "connected"
    else:
        assert result["status"] == "configuration_error"
        assert stub.calls == 0


@settings(max_examples=60, deadline=None)
@given(base=st.sampled_from(["ftp://x.example", "not-a-url", "https://u:p@x.example",
                             "https://x.example/path", "https://x.example?q=1"]))
def test_a_base_url_that_is_not_a_clean_origin_is_not_configured(base):
    """R4.2 and R8.9: embedded credentials, paths and queries are all refused."""
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: "tok"}):
        with _opener(200) as stub:
            result = I._probe(CONNECTOR)
    assert result["status"] == "not_configured"
    assert stub.calls == 0
