"""Property 7: secrets and configured base URLs never reach rendered output.

Feature: unified-platform-integration
Property 7: Secrets and configured base URLs never reach rendered output
Validates: Requirements 8.2, 8.3, 8.4, 3.8

High-entropy values are bound to the real connector variables, then every operator-facing
surface is rendered and every log record captured. The values are generated so a leak cannot
hide behind a hardcoded fixture that happens to look innocuous.
"""
import logging
import os
import urllib.error
from contextlib import contextmanager

from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import integrations as I
from growth_api.app import nav
from growth_api.app import readiness as R
from growth_api.app import registry, safe, ui
from growth_api.app.auth import CURRENT_USER, REQUEST_CTX, RequestCtx

#: Opaque, credential-shaped, and long enough that an accidental substring match is unlikely.
SECRETS = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    min_size=24,
    max_size=40,
)
#: Every generated host carries a prefix that no Registry_Key, label, group or purpose
#: contains, so a match in rendered output can only mean the configured origin leaked.
#: Without it the generator reaches real keys such as "postmill", which the sidebar renders
#: as a route and a label for reasons that have nothing to do with disclosure.
HOST_PREFIX = "zq7-"
HOSTS = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=18
).map(lambda tail: HOST_PREFIX + tail)

CONNECTOR = next(c for c in I.CONNECTORS if c.auth_kind == "bearer")

#: Pinned (task 16.8), for the reason the same line in `test_prop_readiness_states.py` carries:
#: `CONNECTORS` follows the registry's case-folded label order, the Error_Bridge added `sentry` as
#: a second bearer connector, and Mautic keeps the selection only by sorting ahead of it. The
#: leakage property is about *a* bearer credential, so which one it is must not change silently.
assert CONNECTOR.key == "mautic", CONNECTOR.key
ENTRY = registry.get(CONNECTOR.key)


@contextmanager
def _env(**pairs):
    previous = {k: os.environ.get(k) for k in pairs}
    try:
        for k, v in pairs.items():
            os.environ[k] = v
        yield
    finally:
        for k, v in previous.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def _capture_logs():
    records = []

    class Sink(logging.Handler):
        def emit(self, record):
            try:
                records.append(record.getMessage())
            except Exception:
                records.append(str(record.msg))

    sink = Sink()
    sink.addFilter(safe.RedactingFilter())
    root = logging.getLogger()
    root.addHandler(sink)
    previous = root.level
    root.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        root.removeHandler(sink)
        root.setLevel(previous)


@settings(max_examples=100, deadline=None)
@given(token=SECRETS, host=HOSTS)
def test_safe_detail_cannot_carry_a_credential_or_an_origin(token, host):
    """R8.2, R8.3. safe_detail takes no free-form string, so there is no channel for either."""
    base = "https://" + host + ".example"
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: token}):
        for reason in safe.Reason:
            text = safe.safe_detail(
                reason, http_status=502, check_vars=list(ENTRY.probe_secret_envs)
            )
            assert token not in text
            assert host not in text
            assert base not in text


@settings(max_examples=75, deadline=None)
@given(token=SECRETS, host=HOSTS)
def test_a_probe_detail_never_carries_the_credential_or_the_origin(token, host):
    """R8.3: a failure yields a variable name and an exception type, nothing more."""
    base = "https://" + host + ".example"
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: token,
                 CONNECTOR.probe_path_env: "/probe"}):
        with _leaky_transport(token, host):
            result = I._probe(CONNECTOR)
    blob = repr(result)
    assert token not in blob
    assert host not in blob


@settings(max_examples=75, deadline=None)
@given(token=SECRETS, host=HOSTS)
def test_a_readiness_record_never_carries_them(token, host):
    """The record is what the readiness page and the sidebar marker render."""
    base = "https://" + host + ".example"
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: token}):
        R.clear()
        with _leaky_transport(token, host):
            record = R.refresh_one(CONNECTOR.key)
    blob = record.detail + " " + record.state + " " + str(record.http_status)
    assert token not in blob
    assert host not in blob
    R.clear()


@settings(max_examples=75, deadline=None)
@given(token=SECRETS, host=HOSTS)
def test_the_rendered_sidebar_never_carries_them(token, host):
    """R8.2 and R3.8: the sidebar shows readiness, and must show no origin."""
    base = "https://" + host + ".example"
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: token}):
        R.clear()
        with _leaky_transport(token, host):
            R.refresh_one(CONNECTOR.key)
        CURRENT_USER.set({"id": 1, "email": "a@b.c", "name": "Tester", "role": "owner"})
        REQUEST_CTX.set(RequestCtx("/admin", frozenset()))
        page = ui.admin_page("T", "<p>b</p>", active="dashboard", pending=0)
    assert token not in page
    assert host not in page
    assert base not in page
    R.clear()


@settings(max_examples=75, deadline=None)
@given(token=SECRETS)
def test_the_log_filter_scrubs_a_declared_credential_value(token):
    """R8.4: a value logged by any caller is removed, whichever handler emits it."""
    with _env(**{CONNECTOR.token_env: token}):
        with _capture_logs() as records:
            logging.getLogger("growth.test").warning("probe used %s as the token", token)
            logging.getLogger("growth.test").warning("Authorization: Bearer " + token)
    joined = " ".join(records)
    assert token not in joined, joined[:200]
    assert safe.REDACTED in joined


@settings(max_examples=50, deadline=None)
@given(token=SECRETS, host=HOSTS)
def test_probe_logging_does_not_leak(token, host):
    """readiness logs one record per probe; it must carry the key, not the credential."""
    base = "https://" + host + ".example"
    with _env(**{CONNECTOR.base_env: base, CONNECTOR.token_env: token}):
        with _capture_logs() as records:
            R.clear()
            R.refresh_one(CONNECTOR.key)
    joined = " ".join(records)
    assert token not in joined
    assert host not in joined
    R.clear()


@settings(max_examples=50, deadline=None)
@given(token=SECRETS)
def test_a_declared_variable_name_is_renderable_but_its_value_is_not(token):
    """The distinction the whole layer rests on: names are public, values never are."""
    name = ENTRY.probe_secret_envs[0]
    with _env(**{name: token}):
        text = safe.safe_detail(safe.Reason.NOT_CONFIGURED, check_vars=[name])
    assert name in text
    assert token not in text


class _LeakyOpener:
    """A transport whose own error text carries the secret.

    This is the leak channel R8.3 exists to close, not a contrivance: a resolver failure
    names the host it could not resolve, and an upstream client can put a credential into an
    exception message. Binding it here also keeps the promise that no property test touches a
    network, which the earlier version of this module broke by probing a real origin.
    """

    def __init__(self, message):
        self.message = message

    def open(self, request, timeout=None):
        raise urllib.error.URLError(self.message)


@contextmanager
def _leaky_transport(*secrets):
    original = I._build_opener
    stub = _LeakyOpener("could not reach " + " with ".join(secrets))
    I._build_opener = lambda: stub
    try:
        yield stub
    finally:
        I._build_opener = original

def test_the_host_prefix_cannot_occur_in_registry_text():
    """Generator guard. The host properties assume a match in rendered output can only come
    from the configured origin. That holds only while no registry string contains the prefix,
    so assert it here rather than discovering it as a confusing property failure."""
    for entry in registry.REGISTRY:
        for text in (entry.key, entry.label, entry.group, entry.purpose, entry.tier_text,
                     entry.backlog_reason, entry.vendored_dir, entry.version):
            assert HOST_PREFIX not in text, (entry.key, text)