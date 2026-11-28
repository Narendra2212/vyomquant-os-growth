"""Sentry initialisation in Growth_OS, with the system tag (task 16.5).

Feature: saas-data-integration
Validates: Requirement 20.1

R20.1 says both systems report errors to Shared_Sentry_Project. This is the Growth_OS half: the
official `sentry-sdk` initialised when `SENTRY_DSN` is set, tagged `system=growth-os` so the
Error_Bridge can tell the two systems apart, and a no-op when the variable is absent.

TWO LEVELS, BECAUSE THE CONTRACT AND THE EFFECT ARE DIFFERENT CLAIMS.

The contract tests record what `init_sentry` asks the SDK to do -- the DSN it passes, PII off, the
tag it sets. The effect test lets the *real* SDK initialise against a capturing transport, raises
an error through `capture_exception`, and reads the tag off the event that would have been sent.
Only the second shows the tag actually reaches an event; only the first shows the options are
passed deliberately rather than inherited. A mutation that set the tag on a throwaway scope would
pass the contract tests and fail the effect test.

THE TAG VALUE IS CHECKED AGAINST `errors.SYSTEMS` RATHER THAN IMPORTED FROM IT. The Error_Bridge
looks the tag up in that mapping to label an issue's origin, and anything absent from it renders
as `errors.UNKNOWN`. Importing the constant would make the two agree by construction and assert
nothing; asserting membership is what catches the two halves drifting apart.

No network: every test either stubs `sentry_sdk` or initialises it with a transport that keeps
envelopes in a list.
"""
import os
import pathlib
import re

import pytest
import sentry_sdk

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import errors, main  # noqa: E402

#: A syntactically valid DSN pointing nowhere. Shaped so the SDK accepts it; the transport is
#: replaced in the one test that initialises for real, so nothing is ever sent.
FAKE_DSN = "https://publickey@o0.ingest.sentry.io/0"

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset_sdk():
    """Leave no live client behind.

    `sentry_sdk.init` is process-global. A test that initialised for real and did not tear down
    would leave every later test in the suite reporting its exceptions to a dead transport, which
    is the kind of cross-test coupling that shows up as an unrelated flake hours later.
    """
    yield
    try:
        sentry_sdk.get_client().close()
    except Exception:  # pragma: no cover - closing an uninitialised client is fine
        pass
    sentry_sdk.init(dsn="")


# ---------------- the no-op branch ----------------

def test_no_dsn_disables_reporting_without_failing(monkeypatch):
    """A laptop has no DSN, and a missing one must not stop the application starting."""
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert main.init_sentry() is False


def test_a_blank_dsn_is_treated_as_absent(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "   ")
    assert main.init_sentry() is False


def test_an_unimportable_sdk_disables_reporting_rather_than_breaking_the_boot(monkeypatch):
    """`sentry-sdk` is a runtime dependency, but an import failure in it is a deployment
    problem the logs should name, not a reason for every route to be unreachable."""
    import builtins

    real_import = builtins.__import__

    def refuse(name, *args, **kwargs):
        if name == "sentry_sdk":
            raise ImportError("simulated missing wheel")
        return real_import(name, *args, **kwargs)

    monkeypatch.setenv("SENTRY_DSN", FAKE_DSN)
    monkeypatch.setattr(builtins, "__import__", refuse)
    assert main.init_sentry() is False


def test_a_malformed_dsn_disables_reporting_rather_than_raising(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "not-a-dsn-at-all")
    assert main.init_sentry() is False


# ---------------- the contract ----------------

class _Recorder:
    def __init__(self):
        self.init_kwargs = None
        self.tags = {}

    def init(self, **kwargs):
        self.init_kwargs = kwargs

    def set_tag(self, key, value):
        self.tags[key] = value


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(sentry_sdk, "init", rec.init)
    monkeypatch.setattr(sentry_sdk, "set_tag", rec.set_tag)
    return rec


def test_the_dsn_is_passed_and_pii_is_explicitly_off(recorder, monkeypatch):
    """`send_default_pii` is already False by default, and is passed anyway.

    This application holds creator email addresses and payout amounts. The cost of that default
    changing in a later SDK release is subject data leaving the host, so it is stated rather
    than inherited.
    """
    monkeypatch.setenv("SENTRY_DSN", FAKE_DSN)
    assert main.init_sentry() is True
    assert recorder.init_kwargs["dsn"] == FAKE_DSN
    assert recorder.init_kwargs["send_default_pii"] is False


def test_the_system_tag_is_set(recorder, monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", FAKE_DSN)
    main.init_sentry()
    assert recorder.tags == {"system": main.SENTRY_SYSTEM_TAG}


def test_the_environment_is_configurable_and_defaults_to_production(recorder, monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", FAKE_DSN)
    monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
    main.init_sentry()
    assert recorder.init_kwargs["environment"] == "production"

    monkeypatch.setenv("SENTRY_ENVIRONMENT", "staging")
    main.init_sentry()
    assert recorder.init_kwargs["environment"] == "staging"


# ---------------- the effect, through the real SDK ----------------

def test_the_tag_reaches_a_captured_event(monkeypatch):
    """The claim the contract tests cannot make: the tag is on the event, not just set somewhere.

    The real SDK initialises against a transport that appends envelopes to a list, so an
    exception is captured and inspected without a socket.
    """
    captured = []

    class _Capturing(sentry_sdk.transport.Transport):
        def capture_envelope(self, envelope):
            captured.append(envelope)

        def capture_event(self, event):  # pragma: no cover - 2.x uses envelopes
            captured.append(event)

    monkeypatch.setenv("SENTRY_DSN", FAKE_DSN)
    real_init = sentry_sdk.init

    def init_with_transport(**kwargs):
        # `Transport.__init__` takes the options *mapping*, not a DSN string. Passing the string
        # raises `TypeError: string indices must be integers`, which `init_sentry` then catches
        # and reports as a failed initialisation -- so the first version of this test looked
        # like the application refusing a good DSN.
        kwargs["transport"] = _Capturing({"dsn": kwargs.get("dsn")})
        return real_init(**kwargs)

    monkeypatch.setattr(sentry_sdk, "init", init_with_transport)

    assert main.init_sentry() is True
    try:
        raise ValueError("a growth-os failure")
    except ValueError as exc:
        sentry_sdk.capture_exception(exc)
    sentry_sdk.flush(timeout=5)

    tags = {}
    for envelope in captured:
        for item in getattr(envelope, "items", []):
            payload = getattr(item, "payload", None)
            event = getattr(payload, "json", None)
            if isinstance(event, dict) and event.get("tags"):
                tags.update(event["tags"])
    assert tags.get("system") == main.SENTRY_SYSTEM_TAG, (tags, len(captured))


# ---------------- the vocabulary and the dependency ----------------

def test_the_tag_is_a_system_the_error_bridge_recognises():
    """R20.4. A tag absent from `errors.SYSTEMS` renders as `errors.UNKNOWN`, so an issue from
    this application would show no origin at all."""
    assert main.SENTRY_SYSTEM_TAG in errors.SYSTEMS
    assert main.SENTRY_SYSTEM_TAG != errors.UNKNOWN


def test_sentry_sdk_is_a_runtime_dependency_not_a_test_only_one():
    """Task 16.5 is explicit: unlike `pytest`, `httpx` and `hypothesis`, this one goes into the
    file the Dockerfile installs into the runtime image."""
    text = (ROOT / "growth_api" / "requirements.txt").read_text(encoding="utf-8")
    # Comments and blanks dropped before matching. The first version of this test asked whether
    # the string "sentry-sdk" appeared anywhere in the file, and mutation testing showed that
    # passes against a commented-out `# sentry-sdk removed` line -- which installs nothing. A
    # requirement the Dockerfile will act on is a non-comment line naming the distribution.
    requirements = [
        line.strip() for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    names = {re.split(r"[=<>!\[;]", line, 1)[0].strip().lower() for line in requirements}
    assert "sentry-sdk" in names, requirements
    for test_only in ("pytest", "hypothesis", "httpx"):
        assert test_only not in names, (test_only, requirements)


def test_the_lifespan_initialises_sentry():
    """Declaring the function is not wiring it up. Asserted against the source, because the
    lifespan also runs migrations and bootstraps the owner, which a test cannot cheaply repeat."""
    source = (ROOT / "growth_api" / "app" / "main.py").read_text(encoding="utf-8")
    body = source.split("async def lifespan(", 1)[1].split("\n\n\n", 1)[0]
    assert "init_sentry()" in body
    # Before migrations, and after the redacting filter: a credential must not be able to reach
    # a Sentry breadcrumb, and reporting should be live before anything that can fail runs.
    assert body.index("RedactingFilter()") < body.index("init_sentry()")
    assert body.index("init_sentry()") < body.index("migrate.run()")
