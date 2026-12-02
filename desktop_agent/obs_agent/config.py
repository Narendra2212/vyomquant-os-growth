"""Agent configuration and credential storage.

TWO SECRETS LIVE ON THIS MACHINE, AND NEITHER MAY SIT IN A FILE IF IT CAN BE HELPED.

The OBS WebSocket password is the more sensitive of the two: it authorises control of a process
that can see the operator's screen, and -- by design -- Growth OS never learns it. The device
token is a bearer credential for this workstation's identity in Growth OS; it is revocable and
expires, so a leak is bounded, but it is still a credential.

Both go to Windows Credential Manager through `keyring`, which on Windows is backed by the
Credential Manager's own encrypted store. The fallback, used only when `keyring` is unavailable
(a bare Python install, or a non-Windows host someone is testing on), is a file in the user's
profile with the most restrictive permissions the platform offers -- and it **warns every time**,
because a silent downgrade from an OS keystore to a text file is exactly the kind of thing that
goes unnoticed for a year.

Non-secret settings -- the server URL, the OBS host and port, poll intervals -- go in a plain
JSON file, because they are not secrets and an operator should be able to read and edit them.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("obs_agent.config")

#: Service name under which both secrets are filed in Credential Manager.
KEYRING_SERVICE = "VyomQuant Growth OS - OBS agent"
KEY_OBS_PASSWORD = "obs_websocket_password"
KEY_DEVICE_TOKEN = "device_token"

#: Where non-secret settings live. Under the user's profile rather than next to the code, so an
#: agent updated by replacing the directory keeps its configuration.
def config_dir() -> Path:
    base = os.getenv("OBS_AGENT_HOME")
    if base:
        return Path(base)
    if sys.platform == "win32":
        return Path(os.getenv("APPDATA", str(Path.home()))) / "VyomQuantGrowthOS"
    return Path.home() / ".vyomquant-growth-os"


def config_path() -> Path:
    return config_dir() / "obs_agent.json"


def _fallback_secrets_path() -> Path:
    return config_dir() / "obs_agent_secrets.json"


@dataclass
class Settings:
    """Everything the agent needs that is not a secret."""

    #: Growth OS base URL. Must be HTTPS unless it is loopback -- see `validate`.
    server_url: str = ""
    obs_host: str = "127.0.0.1"
    obs_port: int = 4455
    device_name: str = ""
    #: Seconds between command polls. The server tells the agent what it wants on each
    #: heartbeat; this is the starting value and the floor.
    poll_seconds: int = 5
    #: Upload chunk size. Overridden by whatever the server offers, which is authoritative
    #: because the server enforces a ceiling on it.
    chunk_bytes: int = 8 * 1024 * 1024
    #: TLS verification. True, and the only reason it is a setting at all is that a staging host
    #: behind a private certificate authority is a real situation; turning it off logs a warning
    #: on every request.
    verify_tls: bool = True
    #: Opt-in for an OBS with authentication disabled. Off, and `obs_client` refuses that case
    #: unless this is set.
    allow_unauthenticated_obs: bool = False
    #: Directory OBS writes recordings to, when it differs from what the stop event reports.
    recording_dir: str = ""
    extra: dict = field(default_factory=dict)

    def validate(self) -> list[str]:
        """Every reason this configuration cannot be used. Empty means usable."""
        problems: list[str] = []
        if not self.server_url:
            problems.append("No server URL is configured. Run `python -m obs_agent enrol`.")
        else:
            parts = urlsplit(self.server_url)
            if parts.scheme not in ("http", "https"):
                problems.append("The server URL must start with https://.")
            elif parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost"):
                # A device token is a bearer credential. Sending it over plaintext to anything
                # but this machine would expose it to anyone on the path, so it is refused here
                # rather than left to the operator to notice.
                problems.append(
                    "The server URL uses plain HTTP to a remote host. A device token is a "
                    "bearer credential and must not travel unencrypted; use https://.")
        if not self.verify_tls:
            problems.append(
                "Certificate verification is disabled (verify_tls=false). The agent will run, "
                "but the connection is not authenticated.")
        if self.obs_port <= 0 or self.obs_port > 65535:
            problems.append(f"{self.obs_port} is not a port number.")
        return problems


def load() -> Settings:
    path = config_path()
    if not path.is_file():
        return Settings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        log.warning("could not read %s (%s); using defaults", path, type(exc).__name__)
        return Settings()
    if not isinstance(raw, dict):
        return Settings()
    known = {f for f in Settings.__dataclass_fields__ if f != "extra"}
    settings = Settings(**{k: v for k, v in raw.items() if k in known})
    settings.extra = {k: v for k, v in raw.items() if k not in known}
    return settings


def save(settings: Settings) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {f: getattr(settings, f) for f in Settings.__dataclass_fields__ if f != "extra"}
    payload.update(settings.extra)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------------------------
# secrets
# ---------------------------------------------------------------------------------------------

def _keyring():
    try:
        import keyring

        return keyring
    except Exception:  # noqa: BLE001 - any import or backend failure means the fallback
        return None


def _fallback_read(key: str) -> str:
    path = _fallback_secrets_path()
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return ""
    return str(data.get(key) or "") if isinstance(data, dict) else ""


def _fallback_write(key: str, value: str) -> None:
    path = _fallback_secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if path.is_file():
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            data = parsed if isinstance(parsed, dict) else {}
        except (ValueError, OSError):
            data = {}
    if value:
        data[key] = value
    else:
        data.pop(key, None)
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        # Owner read/write only. On Windows this is advisory rather than enforced, which is
        # part of why the warning below exists and is not suppressible.
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    log.warning(
        "keyring is unavailable, so %s was written to %s instead of Windows Credential "
        "Manager. Install the `keyring` package to store it in the OS credential store.",
        key, path)


def get_secret(key: str) -> str:
    """Read a secret from Credential Manager, or from the warned-about fallback file."""
    keyring = _keyring()
    if keyring is not None:
        try:
            return keyring.get_password(KEYRING_SERVICE, key) or ""
        except Exception:  # noqa: BLE001 - a locked or broken backend falls through
            log.warning("could not read %s from the credential store; trying the fallback", key)
    return _fallback_read(key)


def set_secret(key: str, value: str) -> str:
    """Store a secret. Returns where it went, for the operator's benefit."""
    keyring = _keyring()
    if keyring is not None:
        try:
            if value:
                keyring.set_password(KEYRING_SERVICE, key, value)
            else:
                try:
                    keyring.delete_password(KEYRING_SERVICE, key)
                except Exception:  # noqa: BLE001 - absent is success
                    pass
            return "Windows Credential Manager" if sys.platform == "win32" \
                else "the system credential store"
        except Exception:  # noqa: BLE001
            log.warning("could not write %s to the credential store; using the fallback", key)
    _fallback_write(key, value)
    return str(_fallback_secrets_path())


def obs_password() -> str:
    """The OBS WebSocket password. Never sent to Growth OS -- it has no field for it."""
    return get_secret(KEY_OBS_PASSWORD)


def device_token() -> str:
    return get_secret(KEY_DEVICE_TOKEN)


def store_device_token(token: str) -> str:
    return set_secret(KEY_DEVICE_TOKEN, token)
