"""Importing registry.py is pure, and an invalid registry aborts startup.

Feature: unified-platform-integration
Validates: Requirements 1.10, 9.8, 13.8

Two separate claims. The purity claim runs in a subprocess, because the only honest way to
show that an import opens no socket and no database connection is to make both impossible
before the import happens, and this test process has already imported the module.

The startup claim is checked at validate_registry, with a structural assertion that the call
really is at module scope. That pairing is deliberate: the behaviour lives in the function,
and what makes a violation fatal at import is where it is called from.
"""
import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import pytest

from growth_api.app import registry
from growth_api.app.registry import RegistryError, validate_registry

ROOT = Path(__file__).resolve().parents[1]

PURITY_GUARD = """
import socket
import sys


def _forbidden(*args, **kwargs):
    raise AssertionError("importing registry attempted a network operation")


socket.socket.connect = _forbidden
socket.socket.connect_ex = _forbidden
socket.create_connection = _forbidden

import growth_api.app.registry as reg

assert len(reg.REGISTRY) == 19, len(reg.REGISTRY)
print("entries", len(reg.REGISTRY))
"""

def test_importing_the_registry_opens_no_socket_and_needs_no_database():
    """R1.10, R9.8. The registry is static data, so it must be importable by a tool that has
    no database and no network: the version-capture script and the env generators rely on it."""
    env = {k: v for k, v in os.environ.items() if k != "GROWTH_DB_URL"}
    env["PYTHONPATH"] = str(ROOT)

    done = subprocess.run(
        [sys.executable, "-c", PURITY_GUARD],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "entries 19" in done.stdout, done.stdout

def _native_template():
    """A real Tier_Native entry, used as the base for each deliberately broken variant."""
    return next(entry for entry in registry.REGISTRY if entry.tier == "native")


def _validate(items):
    return validate_registry(items, strict_census=False)


def test_a_duplicate_key_aborts_with_the_offending_key_named():
    """R1.9, R13.3. Two entries claiming one key would make the route ambiguous, so this is
    fatal rather than last-write-wins."""
    original = _native_template()
    with pytest.raises(RegistryError) as raised:
        _validate((original, dataclasses.replace(original, label="Second claim")))
    assert raised.value.key == original.key
    assert original.key in str(raised.value)

@pytest.mark.parametrize("field", registry._NATIVE_REQUIRED)
def test_a_missing_tier_field_aborts_with_the_field_named(field):
    """R1.3, R1.9. One case per field a Tier_Native entry must populate. The message has to
    name the field, because the person reading it at startup is holding a stack trace and
    nothing else."""
    broken = dataclasses.replace(_native_template(), **{field: ""})
    with pytest.raises(RegistryError) as raised:
        _validate((broken,))
    assert raised.value.key == broken.key
    assert raised.value.field == field, (raised.value.field, field)


def test_the_shipped_registry_is_the_validated_output_not_the_raw_list():
    """Guard. If REGISTRY were assigned from _ENTRIES directly, every rule above would still
    pass its own test while protecting nothing."""
    assert registry.REGISTRY == validate_registry(registry._ENTRIES)
    assert len(registry.REGISTRY) == 19

def test_the_validation_call_is_at_module_scope():
    """R1.8, R13.8. Structural, and that is all it claims: it shows the call is reached by the
    import itself rather than by a function somebody has to remember to call. The behaviour
    that makes a violation fatal is covered by the tests above."""
    source = (ROOT / "growth_api" / "app" / "registry.py").read_text(encoding="utf-8")
    call = "REGISTRY: tuple[RegistryEntry, ...] = validate_registry("
    assert call in source
    for line in source.splitlines():
        if line.startswith("REGISTRY"):
            assert "validate_registry(" in line, line
            break
    else:
        pytest.fail("no module-scope REGISTRY assignment found")