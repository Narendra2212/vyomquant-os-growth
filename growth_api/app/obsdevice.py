"""OBS Studio integration, server side: device enrolment, the command queue, resumable upload.

WHY THE SERVER NEVER TOUCHES OBS, AND WHAT THAT BUYS.

OBS is a desktop application. It listens on `127.0.0.1:4455`, and what it has access to is a
capture of the operator's screen and microphone. The production API host is a 2 GB instance in
`ap-south-1`. There is no sense in which it can "connect to OBS": that would need an inbound
route to someone's workstation, which means exposing port 4455 to the internet or running a
tunnel -- and either one converts a local recording tool into a remotely operable screen
recorder. That is the threat model, and it is why every connection in this design points the
other way.

So a separately installable agent runs on the workstation, and it is the only thing that ever
speaks obs-websocket. It reaches this module through authenticated **outbound** HTTPS, pulls
commands, and pushes results and recordings. Four properties fall out of that and are therefore
not separately defended anywhere else:

- Port 4455 is never exposed, because nothing but a process on the same host needs it.
- The OBS WebSocket password never leaves the workstation. It has no column in this schema and
  no parameter in any function here; Windows Credential Manager holds it.
- Growth OS cannot record an operator's screen on demand. Commands are *pulled* by an agent the
  operator installed, and stopping the agent stops everything.
- The agent is not a dependency. No route, job or startup path requires a device to exist;
  `capabilities()` reports "no device enrolled" and the dashboard renders that.

THE ALLOW-LIST IS ENFORCED THREE TIMES, ON PURPOSE.

Growth OS never sends an obs-websocket request name. It sends an *operation* from a closed
vocabulary, and the agent maps that to the protocol. The vocabulary is a CHECK constraint in
`019_creative_production.sql`, a tuple in this module, and an independent tuple in the agent.
Three copies of one nine-member list is not redundancy for its own sake: the third is the one
that holds when this server is compromised, because an attacker who can write
`obs_commands.operation` still cannot make the agent issue `SetInputSettings`,
`TriggerHotkeyByName`, or any of the two hundred other requests obs-websocket exposes.

Scene switching is narrowed further, to `obs_devices.authorised_scenes`, which an admin sets and
which defaults to empty -- meaning no scene switching at all until someone authorises specific
scenes by name.

WHY THE COMMAND QUEUE IS NOT `jobs`.

`jobs` is claimed by workers inside PostgreSQL with `FOR UPDATE SKIP LOCKED`, retried with
exponential backoff, and recovered by a lease reaper. None of that fits here. The consumer is
off-host and polls over HTTP; a command whose agent went offline should expire quickly and
visibly rather than be retried by a second worker that also cannot reach that operator's OBS;
and "start recording" retried twenty minutes later by a backoff schedule is not a recovery, it
is a surprise. So commands get their own small table with an expiry, and `jobs` keeps the work
that genuinely belongs to a worker: finalising an upload, and the sweep.

WHY UPLOADS GET A SESSION.

A screen recording is routinely larger than `MEDIA_MAX_UPLOAD_BYTES` (512 MB), and a single POST
of several gigabytes over a domestic uplink fails. The existing `storage.save_stream` cannot help
directly -- its S3 path buffers the whole body in memory for a single-part put.

So an upload is assembled on the server's disk in ordered chunks and *then* handed to
`storage.save_path`. That is an extension rather than a bypass, and the distinction is exact:
every existing check still runs, in the existing code, over the finished file -- the extension
allow-list, the magic-byte signature, the SHA-256 and a size ceiling, in one pass. What changes
is only which ceiling is passed (`OBS_MAX_UPLOAD_BYTES`, so accommodating a 4 GB recording does
not raise the limit on every upload form in the application) and that an interruption resumes
from a byte watermark instead of starting again.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import jobs, media, storage
from .auth import audit, current_user
from .common import require_admin, require_editor
from .db import one, q
from .orgs import require_org

log = logging.getLogger(__name__)
router = APIRouter(tags=["obs"])


# ---------------------------------------------------------------------------------------------
# the operation allow-list
# ---------------------------------------------------------------------------------------------

#: Operations Growth OS may ask an agent to perform. Must match the CHECK constraint on
#: `obs_commands.operation` in 019 and the agent's own independent copy; a value added in one
#: place and not the others is an insert that fails or a command the agent refuses, which is the
#: correct failure in both directions.
#:
#: Note what is absent: nothing that changes an input, a filter, a profile, a hotkey, a stream
#: key or an output setting. The only mutation of OBS state this vocabulary can express is
#: starting and stopping a recording and moving between scenes an admin named.
ALLOWED_OPERATIONS: tuple[str, ...] = (
    "status", "start", "stop", "pause", "resume",
    "list_scenes", "switch_scene", "connect", "disconnect",
    # `apply_template` is the one operation that changes an OBS *setting* rather than what OBS
    # is doing, and it is the exception requirement 2.9 allows rather than a hole in the rule.
    # Three things make it one:
    #
    #   * It carries no values. The argument is a preset *key*, and the resolution and frame
    #     rate are read from `RECORDING_TEMPLATES` on the server. There is no request shape
    #     that can set an arbitrary geometry, so a compromised server cannot reconfigure a
    #     workstation to something nobody chose.
    #   * It is confirmation-gated at the route and `admin`-only, so it cannot happen as a side
    #     effect of starting a recording.
    #   * It returns the previous settings in its result, so the change is reversible from the
    #     audit trail rather than only from memory.
    #
    # Still absent, and deliberately: anything touching an input, a filter, a hotkey, a stream
    # key, an output path or a profile. Container and audio-device choices stay advisory for the
    # reason `apply_template`'s docstring gives -- they depend on the operator's own profile and
    # device names, which this application does not know and must not guess.
    "apply_template",
)

#: Operations that change what OBS is doing, as opposed to reading it. Used to require `editor`
#: and to write an audit row, so a read of recording status does not fill the audit log.
MUTATING_OPERATIONS: frozenset[str] = frozenset(
    {"start", "stop", "pause", "resume", "switch_scene", "connect", "disconnect",
     "apply_template"})

#: One sentence per operation, for the dashboard. Fixed text.
OPERATION_HELP: dict[str, str] = {
    "status": "Read OBS version, connection state, current scene and recording status.",
    "start": "Start recording.",
    "stop": "Stop recording and report the file OBS wrote.",
    "pause": "Pause recording, where the OBS output supports it.",
    "resume": "Resume a paused recording.",
    "list_scenes": "Read the scene names this OBS profile has.",
    "switch_scene": "Switch to a scene an admin has authorised for this device.",
    "connect": "Connect the agent to the local OBS WebSocket.",
    "disconnect": "Disconnect the agent from OBS without stopping the agent.",
    "apply_template": ("Set the capture resolution and frame rate to a recording preset. "
                       "Changes this workstation's OBS video settings, so it needs explicit "
                       "confirmation and reports the previous values."),
}


# ---------------------------------------------------------------------------------------------
# recording templates
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class RecordingTemplate:
    """An operator-selectable preset.

    Suggestions rendered in the UI and stored on the recording row, **not** a configuration the
    agent applies on its own. Requirement 2.9 forbids changing someone's OBS without explicit
    confirmation, and a preset that silently rewrote an operator's scene collection would be
    exactly that. `scene_hint` is a name to look for; when OBS does not have it, the dashboard
    reports a mismatch rather than creating anything.
    """

    key: str
    label: str
    purpose: str
    scene_hint: str
    width: int
    height: int
    fps: int
    container: str
    capture: str
    microphone: bool
    desktop_audio: bool


#: The eight presets requirement 2.10 names. Resolutions and frame rates are conventional
#: choices for screen capture of a trading interface: 1080p30 for anything where legibility of
#: on-screen text matters more than motion, 1080p60 only where a chart is actually moving, and
#: 720p for a webinar where upload bandwidth is the constraint.
RECORDING_TEMPLATES: tuple[RecordingTemplate, ...] = (
    RecordingTemplate(
        "dashboard_walkthrough", "VyomQuant dashboard walkthrough",
        "A guided tour of the live dashboard for a product explainer.",
        "VyomQuant Dashboard", 1920, 1080, 30, "mkv", "display", True, False),
    RecordingTemplate(
        "strategy_builder", "Strategy Builder demonstration",
        "Building a strategy end to end, narrated.",
        "Strategy Builder", 1920, 1080, 30, "mkv", "window", True, False),
    RecordingTemplate(
        "backtesting_tutorial", "Backtesting tutorial",
        "Running and reading a backtest. Charts move, so a higher frame rate is worth the "
        "bitrate.",
        "Backtesting", 1920, 1080, 60, "mkv", "window", True, True),
    RecordingTemplate(
        "paper_trading", "Paper Trading demonstration",
        "A paper-trading session shown in real time.",
        "Paper Trading", 1920, 1080, 30, "mkv", "window", True, True),
    RecordingTemplate(
        "exchange_integration", "Exchange integration tutorial",
        "Connecting an exchange account, with credentials off screen.",
        "Exchange Setup", 1920, 1080, 30, "mkv", "window", True, False),
    RecordingTemplate(
        "founder_presentation", "Founder presentation",
        "Camera-led presentation with slides.",
        "Founder Camera", 1920, 1080, 30, "mkv", "camera", True, False),
    RecordingTemplate(
        "webinar", "Webinar recording",
        "A long session where upload size matters more than pixel density.",
        "Webinar", 1280, 720, 30, "mkv", "display", True, True),
    RecordingTemplate(
        "product_announcement", "Product announcement",
        "A short, tightly scripted announcement for social cut-downs.",
        "Announcement", 1920, 1080, 30, "mkv", "display", True, False),
)

TEMPLATES_BY_KEY: dict[str, RecordingTemplate] = {t.key: t for t in RECORDING_TEMPLATES}


# ---------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _int_env(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(_env(name, str(default))))
    except ValueError:
        return default


def enabled() -> bool:
    """Whether device enrolment is open. Unlike the paid providers this defaults to **true**:
    nothing here costs money, and the dashboard is useless without it. Set
    `OBS_AGENT_ENABLED=false` to stop accepting new enrolments."""
    raw = _env("OBS_AGENT_ENABLED").lower()
    return raw in ("", "1", "true", "yes", "on")


def enrolment_ttl_minutes() -> int:
    return _int_env("OBS_ENROLMENT_TTL_MINUTES", 30, 1)


def device_token_days() -> int:
    return _int_env("OBS_DEVICE_TOKEN_DAYS", 30, 1)


def command_ttl_seconds() -> int:
    """How long a command waits for an agent before it expires.

    Short by default. A "start recording" that an agent collects ten minutes late is not a
    delayed success, it is a recording nobody is watching for.
    """
    return _int_env("OBS_COMMAND_TTL_SECONDS", 180, 15)


def device_offline_seconds() -> int:
    """Heartbeat age after which a device is shown as offline."""
    return _int_env("OBS_DEVICE_OFFLINE_SECONDS", 180, 30)


def heartbeat_min_seconds() -> int:
    """Floor on how often one device may poll. The rate limit, and it is per device rather than
    per IP because an operator behind a shared address is the normal case."""
    return _int_env("OBS_HEARTBEAT_MIN_SECONDS", 2, 1)


def max_upload_bytes() -> int:
    """Ceiling on one recording. Separate from `MEDIA_MAX_UPLOAD_BYTES` so that accommodating a
    multi-gigabyte recording does not raise the limit on every browser upload form."""
    return _int_env("OBS_MAX_UPLOAD_BYTES", 4 * 1024 * 1024 * 1024, 1024 * 1024)


def chunk_bytes() -> int:
    """Default chunk size offered to an agent. 8 MB: large enough that per-request overhead is
    negligible on a long upload, small enough that one failed chunk is a cheap retry and that
    the request body never approaches the memory a web host can spare."""
    return _int_env("OBS_UPLOAD_CHUNK_BYTES", 8 * 1024 * 1024, 64 * 1024)


def max_chunk_bytes() -> int:
    """Hard ceiling on a single chunk request body, independent of what a client asks for.

    An agent that declared a 2 GB chunk size would otherwise be able to make the server buffer
    it. The server offers `chunk_bytes()` and refuses anything above this.
    """
    return _int_env("OBS_UPLOAD_MAX_CHUNK_BYTES", 32 * 1024 * 1024, 64 * 1024)


def upload_session_ttl_hours() -> int:
    return _int_env("OBS_UPLOAD_SESSION_TTL_HOURS", 24, 1)


def staging_dir() -> Path:
    """Where partial uploads are assembled.

    Not `MEDIA_ROOT`: a partial file is not media, and leaving half an upload inside the media
    tree would put an unvalidated file where the local backend serves from. A dedicated
    directory under the system temp path by default, so an abandoned session costs temp space
    and nothing else.
    """
    configured = _env("OBS_UPLOAD_STAGING_DIR")
    base = Path(configured) if configured else Path(tempfile.gettempdir()) / "vq-creative-uploads"
    return base


def capabilities() -> dict[str, tuple[bool, str]]:
    """What the OBS integration needs and whether this deployment has it, for the dashboard.

    Same contract as `video.capabilities()`. Note that a missing device is reported rather than
    treated as a fault: a deployment with no workstation enrolled is a correct deployment.
    """
    try:
        counts = one("""SELECT count(*) FILTER (WHERE device_status = 'approved') AS approved,
                               count(*) FILTER (WHERE device_status = 'pending')  AS pending,
                               count(*) FILTER (WHERE device_status = 'offline')  AS offline
                          FROM obs_devices WHERE revoked_at IS NULL""") or {}
    except Exception:  # noqa: BLE001 - the dashboard must render before the migration has run
        counts = {}
    approved = int(counts.get("approved") or 0)
    pending = int(counts.get("pending") or 0)

    staging_ok, staging_why = True, f"Staging under {staging_dir()}"
    try:
        staging_dir().mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        staging_ok = False
        staging_why = (f"OBS_UPLOAD_STAGING_DIR is not writable ({type(exc).__name__}). "
                       f"Recording uploads will fail until it is.")

    return {
        "enrolment": (enabled(), "Open for new device enrolment." if enabled()
                      else "OBS_AGENT_ENABLED is false; no new device may enrol."),
        "devices": (approved > 0,
                    f"{approved} approved device(s)." if approved else
                    (f"{pending} device(s) awaiting approval." if pending else
                     "No workstation has enrolled yet. Install the agent from "
                     "desktop_agent/obs_agent and mint an enrolment code.")),
        "staging": (staging_ok, staging_why),
        "upload_ceiling": (True, f"{max_upload_bytes() // (1024 * 1024)} MB per recording "
                                 f"(OBS_MAX_UPLOAD_BYTES), separate from the browser upload "
                                 f"limit."),
    }


# ---------------------------------------------------------------------------------------------
# secrets at rest
# ---------------------------------------------------------------------------------------------

def _digest(value: str) -> str:
    """SHA-256 of a token or code. The same shape `auth._h` has used for sessions since 004.

    A digest rather than a signed token, so revocation is a row update with no blocklist to
    maintain and no cached signature to outlive it.
    """
    return hashlib.sha256((value or "").encode()).hexdigest()


def _mint_secret() -> str:
    return secrets.token_urlsafe(32)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------------------------
# device authentication
# ---------------------------------------------------------------------------------------------

def _device_from_token(token: str) -> dict | None:
    """The live, approved device a bearer token identifies, or None.

    Every clause here is load-bearing. `revoked_at IS NULL` is what makes revocation immediate.
    `device_status <> 'revoked'` is belt and braces for a row whose stamp and status disagree.
    `token_expires_at > now()` bounds a stolen token. And `pending` is excluded here rather than
    at the call site, so a device awaiting approval cannot reach a command or an upload by
    calling an endpoint that forgot to check.
    """
    if not token:
        return None
    return one("""SELECT * FROM obs_devices
                   WHERE token_hash = %s
                     AND revoked_at IS NULL
                     AND device_status IN ('approved', 'offline')
                     AND token_expires_at IS NOT NULL
                     AND token_expires_at > now()""", (_digest(token),))


def _bearer(authorization: str) -> str:
    parts = (authorization or "").split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def require_device(authorization: str = Header(default="")) -> dict:
    """Authenticate an agent request and return its device row.

    401 with a fixed sentence for every failure, and deliberately the *same* sentence: an
    unapproved device, a revoked device, an expired token and an unknown token are four
    different situations, and distinguishing them here would tell an unauthenticated caller
    which of its guesses was closest. The operator sees the real state on the dashboard, where
    they are authenticated.
    """
    device = _device_from_token(_bearer(authorization))
    if device is None:
        raise HTTPException(401, "This device is not authorised. Ask an administrator to "
                                 "approve it, or enrol it again.")
    return device


def _touch(device: dict, *, obs_connected: bool | None = None, obs_version: str = "") -> None:
    """Record that a device just spoke, and bring it out of `offline` if it was there.

    `offline` is a display state written by the sweep, so any authenticated call is evidence it
    is wrong. `approved` is restored rather than guessed at: a revoked device never reaches
    here.
    """
    q("""UPDATE obs_devices
            SET last_seen_at = now(),
                device_status = CASE WHEN device_status = 'offline' THEN 'approved'
                                     ELSE device_status END,
                obs_connected = coalesce(%s, obs_connected),
                obs_version = CASE WHEN %s <> '' THEN %s ELSE obs_version END
          WHERE id = %s""",
      (obs_connected, obs_version[:60], obs_version[:60], device["id"]))


def _maybe_rotate(device: dict) -> str | None:
    """A fresh token when the current one is in its last quarter, else None.

    So a long-lived agent re-credentials itself without an operator, and a token's useful life
    to a thief is bounded even if nobody notices. Rotation replaces the digest, which
    immediately invalidates the old value.
    """
    expires = device.get("token_expires_at")
    if expires is None:
        return None
    total = timedelta(days=device_token_days())
    remaining = expires - _now()
    if remaining > total / 4:
        return None
    token = _mint_secret()
    q("""UPDATE obs_devices
            SET token_hash = %s, token_expires_at = now() + make_interval(days => %s)
          WHERE id = %s""", (_digest(token), device_token_days(), device["id"]))
    return token


# ---------------------------------------------------------------------------------------------
# enrolment, approval, revocation -- the admin side
# ---------------------------------------------------------------------------------------------

def mint_enrolment_code(org_id: int, label: str, actor_id: int) -> str:
    """Create a one-time enrolment code and return it. Shown to the admin exactly once.

    The only secret in this design that crosses from a browser to a workstation by hand, which
    is why it expires in minutes and is burned on first use. Only the digest is stored.
    """
    code = _mint_secret()
    one("""INSERT INTO obs_enrolment_codes (org_id, code_hash, created_by, label, expires_at)
           VALUES (%s, %s, %s, %s, now() + make_interval(mins => %s))
           RETURNING id""",
        (org_id, _digest(code), actor_id, (label or "")[:120], enrolment_ttl_minutes()))
    audit("obs_enrolment_code_minted", f"org #{org_id}",
          f"valid for {enrolment_ttl_minutes()} minutes")
    return code


def approve_device(device_id: int, org_id: int, actor_id: int) -> dict:
    """Move a pending device to approved. The point at which it may receive commands."""
    row = one("""UPDATE obs_devices
                    SET device_status = 'approved', approved_at = now(), approved_by = %s
                  WHERE id = %s AND org_id = %s AND revoked_at IS NULL
                    AND device_status = 'pending'
                  RETURNING *""", (actor_id, device_id, org_id))
    if row is None:
        raise HTTPException(400, "That device is not awaiting approval.")
    audit("obs_device_approved", f"device #{device_id}", row["device_name"])
    return row


def revoke_device(device_id: int, org_id: int, actor_id: int) -> dict:
    """Revoke a device. Immediate: the token digest is cleared as well as the status set.

    Clearing `token_hash` is not redundant with `revoked_at`. It means the secret the agent
    holds no longer matches any row at all, so even a lookup that forgot the `revoked_at`
    predicate cannot authenticate it.
    """
    row = one("""UPDATE obs_devices
                    SET device_status = 'revoked', revoked_at = now(), revoked_by = %s,
                        token_hash = NULL, token_expires_at = NULL, obs_connected = false
                  WHERE id = %s AND org_id = %s AND revoked_at IS NULL
                  RETURNING *""", (actor_id, device_id, org_id))
    if row is None:
        raise HTTPException(404, "No such active device.")
    # Queued work for a revoked device is dead work; cancelling it keeps the dashboard honest.
    q("""UPDATE obs_commands SET status = 'expired', error = 'The device was revoked.',
                                 completed_at = now()
          WHERE device_id = %s AND status IN ('queued', 'dispatched')""", (device_id,))
    audit("obs_device_revoked", f"device #{device_id}", row["device_name"])
    return row


def set_authorised_scenes(device_id: int, org_id: int, scenes: list[str], actor_id: int) -> None:
    """Replace the scenes this device may be switched to.

    An empty list means scene switching is refused entirely, which is the default. Names are
    trimmed and bounded but otherwise taken as given: they have to match what OBS calls the
    scene, and normalising them would make an authorised scene unmatchable.
    """
    cleaned = [s.strip()[:120] for s in scenes if s and s.strip()][:40]
    row = one("""UPDATE obs_devices SET authorised_scenes = %s
                  WHERE id = %s AND org_id = %s AND revoked_at IS NULL RETURNING device_name""",
              (cleaned, device_id, org_id))
    if row is None:
        raise HTTPException(404, "No such active device.")
    audit("obs_device_scenes_set", f"device #{device_id}", f"{len(cleaned)} scene(s)")


# ---------------------------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------------------------

def enqueue_command(device_id: int, org_id: int, operation: str, *,
                    arguments: dict | None = None, recording_id: int | None = None,
                    actor_id: int | None = None) -> dict:
    """Queue one allow-listed command for a device.

    The three refusals here are the server-side half of the allow-list. The schema's CHECK is
    the second half, and the agent's own list is the third -- see the module docstring for why
    that is not over-engineering.
    """
    if operation not in ALLOWED_OPERATIONS:
        raise HTTPException(400, f"{operation!r} is not an operation this system may ask OBS "
                                 f"to perform.")
    device = one("""SELECT * FROM obs_devices
                     WHERE id = %s AND org_id = %s AND revoked_at IS NULL""",
                 (device_id, org_id))
    if device is None:
        raise HTTPException(404, "No such active device.")
    if device["device_status"] == "pending":
        raise HTTPException(400, "This device has not been approved yet.")

    args = dict(arguments or {})
    if operation == "switch_scene":
        scene = str(args.get("scene_name") or "").strip()
        authorised = list(device["authorised_scenes"] or [])
        if not authorised:
            raise HTTPException(400, "No scene is authorised for this device. An administrator "
                                     "must name the scenes it may switch to first.")
        if scene not in authorised:
            # The refusal names the authorised scenes rather than the rejected one: the
            # operator needs to know what they may pick, and echoing arbitrary input back into
            # a message is how a reflected-content bug starts.
            raise HTTPException(400, "That scene is not authorised for this device. Authorised: "
                                     + ", ".join(authorised))
        args = {"scene_name": scene}
    elif operation == "apply_template":
        key = str(args.get("template") or "").strip()
        template = TEMPLATES_BY_KEY.get(key)
        if template is None:
            raise HTTPException(400, "That is not a recording preset. Available: "
                                     + ", ".join(TEMPLATES_BY_KEY))
        # The geometry is read from the preset here, server-side, and sent as values the agent
        # will apply. The *key* alone would be simpler, but it would mean the agent carrying its
        # own copy of the preset table and the two drifting; sending the resolved numbers keeps
        # one definition. What matters for 2.9 is that an operator cannot submit a geometry --
        # only choose a preset -- and that is true either way.
        args = {"template": key, "width": template.width, "height": template.height,
                "fps": template.fps}
    else:
        # Only `switch_scene` reads arguments. Dropping everything else means a stored argument
        # bag cannot be used to smuggle a payload to the agent for an operation that is
        # documented as taking none.
        args = {}

    row = one("""INSERT INTO obs_commands
                   (org_id, device_id, recording_id, requested_by, operation, arguments,
                    expires_at)
                 VALUES (%s,%s,%s,%s,%s,%s, now() + make_interval(secs => %s))
                 RETURNING *""",
              (org_id, device_id, recording_id, actor_id, operation, json.dumps(args),
               command_ttl_seconds()))
    if operation in MUTATING_OPERATIONS:
        audit("obs_command_queued", f"device #{device_id}", operation)
    return row


def _claim_commands(device_id: int, limit: int = 4) -> list[dict]:
    """Hand this device its queued commands, atomically.

    One statement with `FOR UPDATE SKIP LOCKED`, for the same reason `jobs.claim` is one
    statement: `db.q` commits per statement, so a select-then-update claim has no transaction to
    live in, and two agent instances for one device would otherwise both execute a command.
    """
    return q("""UPDATE obs_commands AS c
                   SET status = 'dispatched', dispatched_at = now()
                  FROM (SELECT id FROM obs_commands
                         WHERE device_id = %s AND status = 'queued' AND expires_at > now()
                         ORDER BY created_at, id
                         LIMIT %s
                         FOR UPDATE SKIP LOCKED) AS due
                 WHERE c.id = due.id
             RETURNING c.*""", (device_id, max(1, min(int(limit), 10))))


# ---------------------------------------------------------------------------------------------
# agent-facing routes
# ---------------------------------------------------------------------------------------------
#
# These are the only routes in the application authenticated by a device token rather than a
# session. They carry no `require_role` dependency, which also means they are not subject to the
# same-origin check -- correctly, because the caller is not a browser. Every one of them derives
# its organisation from the device row and never from the request.

@router.post("/obs/v1/enrol")
async def enrol(request: Request):
    """Redeem a one-time code for a device token.

    Unauthenticated by necessity -- the code *is* the authentication -- so the work it can do is
    bounded to exactly this: burn a valid, unexpired, unredeemed code and create a **pending**
    device. A successful enrolment grants nothing until an admin approves it.
    """
    if not enabled():
        raise HTTPException(403, "Device enrolment is closed on this deployment.")
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Expected a JSON body.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Expected a JSON object.")

    code = str(payload.get("code") or "").strip()
    if not code:
        raise HTTPException(400, "An enrolment code is required.")

    # Burn and read in one statement. A second agent redeeming the same code concurrently finds
    # no row, rather than both of them getting a device.
    claimed = one("""UPDATE obs_enrolment_codes SET redeemed_at = now()
                      WHERE code_hash = %s AND redeemed_at IS NULL AND expires_at > now()
                      RETURNING *""", (_digest(code),))
    if claimed is None:
        raise HTTPException(401, "That enrolment code is not valid, has expired, or has "
                                 "already been used.")

    token = _mint_secret()
    device = one("""INSERT INTO obs_devices
                      (org_id, registered_by, device_name, operating_system, agent_version,
                       device_status, token_hash, token_expires_at)
                    VALUES (%s,%s,%s,%s,%s,'pending',%s, now() + make_interval(days => %s))
                    RETURNING *""",
                 (claimed["org_id"], claimed["created_by"],
                  str(payload.get("device_name") or "Unnamed workstation")[:120],
                  str(payload.get("operating_system") or "")[:120],
                  str(payload.get("agent_version") or "")[:40],
                  _digest(token), device_token_days()))
    q("UPDATE obs_enrolment_codes SET redeemed_by_device = %s WHERE id = %s",
      (device["id"], claimed["id"]))
    audit("obs_device_enrolled", f"device #{device['id']}", device["device_name"],
          user={"id": claimed["created_by"]})
    return {
        "device_id": device["id"],
        "device_token": token,
        "token_expires_at": device["token_expires_at"].isoformat(),
        "device_status": "pending",
        "message": "Enrolled. An administrator must approve this device before it will "
                   "receive any command.",
        "allowed_operations": list(ALLOWED_OPERATIONS),
        "heartbeat_seconds": max(heartbeat_min_seconds(), 5),
    }


@router.post("/obs/v1/heartbeat")
async def heartbeat(request: Request, device=Depends(require_device)):
    """Report liveness and OBS state; receive a rotated token when one is due.

    The agent's OBS state is accepted as a report and stored as a cache for the dashboard. It is
    not trusted for any decision: nothing authorises a command because an agent claimed OBS was
    connected.
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    payload = payload if isinstance(payload, dict) else {}

    _touch(device,
           obs_connected=bool(payload.get("obs_connected")),
           obs_version=str(payload.get("obs_version") or ""))
    rotated = _maybe_rotate(device)
    return {
        "ok": True,
        "device_status": device["device_status"],
        "authorised_scenes": list(device["authorised_scenes"] or []),
        "allowed_operations": list(ALLOWED_OPERATIONS),
        "poll_seconds": max(heartbeat_min_seconds(), 5),
        "chunk_bytes": chunk_bytes(),
        # Present only when rotation happened, so an agent that ignores the field keeps working
        # until its token actually expires.
        **({"device_token": rotated,
            "token_expires_at": (_now() + timedelta(days=device_token_days())).isoformat()}
           if rotated else {}),
    }


@router.get("/obs/v1/commands")
def take_commands(device=Depends(require_device)):
    """Claim this device's queued commands.

    A pending device cannot reach here: `require_device` excludes it. A revoked one cannot
    either, and its queued commands were expired at revocation.
    """
    _touch(device)
    claimed = _claim_commands(device["id"])
    return {"commands": [
        {"id": c["id"], "operation": c["operation"], "arguments": c["arguments"],
         "recording_id": c["recording_id"], "expires_at": c["expires_at"].isoformat()}
        for c in claimed]}


@router.post("/obs/v1/commands/{command_id}/result")
async def command_result(command_id: int, request: Request, device=Depends(require_device)):
    """Record the outcome of one dispatched command.

    Scoped to the calling device, so one workstation cannot write another's results. The
    conditional UPDATE on `status='dispatched'` makes a duplicate report a no-op rather than a
    second state change.
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Expected a JSON body.") from None
    payload = payload if isinstance(payload, dict) else {}

    ok = bool(payload.get("ok"))
    result = payload.get("result")
    result = result if isinstance(result, dict) else {}
    error = str(payload.get("error") or "")[:1000]

    row = one("""UPDATE obs_commands
                    SET status = %s, result = %s, error = %s, completed_at = now()
                  WHERE id = %s AND device_id = %s AND status = 'dispatched'
                  RETURNING *""",
              ("completed" if ok else "failed", json.dumps(result), error or None,
               command_id, device["id"]))
    if row is None:
        raise HTTPException(404, "No dispatched command with that id for this device.")

    _apply_command_result(device, row, result, ok)
    _touch(device, obs_connected=bool(result.get("obs_connected", device["obs_connected"])))
    return {"ok": True}


def _apply_command_result(device: dict, command: dict, result: dict, ok: bool) -> None:
    """Fold a command's result into the recording row it belongs to.

    Kept separate from the route so the state transitions are testable without HTTP, and narrow
    on purpose: a result may move a recording's status and record its timing, and nothing else.
    An agent cannot, for instance, set `media_asset_id` -- that is written by the upload path
    after the bytes have been validated.
    """
    recording_id = command.get("recording_id")
    if not recording_id or not ok:
        if recording_id and not ok:
            q("""UPDATE obs_recordings
                    SET recording_status = 'failed', last_error = %s, updated_at = now()
                  WHERE id = %s AND org_id = %s
                    AND recording_status IN ('pending', 'recording', 'paused')""",
              (str(command.get("error") or "The agent could not complete the command.")[:500],
               recording_id, device["org_id"]))
        return

    operation = command["operation"]
    if operation == "start":
        q("""UPDATE obs_recordings
                SET recording_status = 'recording',
                    recording_started_at = coalesce(recording_started_at, now()),
                    scene_name = CASE WHEN %s <> '' THEN %s ELSE scene_name END,
                    updated_at = now()
              WHERE id = %s AND org_id = %s""",
          (str(result.get("scene_name") or "")[:120], str(result.get("scene_name") or "")[:120],
           recording_id, device["org_id"]))
    elif operation == "pause":
        q("""UPDATE obs_recordings SET recording_status = 'paused', updated_at = now()
              WHERE id = %s AND org_id = %s AND recording_status = 'recording'""",
          (recording_id, device["org_id"]))
    elif operation == "resume":
        q("""UPDATE obs_recordings SET recording_status = 'recording', updated_at = now()
              WHERE id = %s AND org_id = %s AND recording_status = 'paused'""",
          (recording_id, device["org_id"]))
    elif operation == "stop":
        # `outputPath` is what obs-websocket returns from StopRecord: a path on the operator's
        # machine. Stored for reconciliation and never opened by this process.
        duration = result.get("duration_seconds")
        try:
            duration = float(duration) if duration is not None else None
        except (TypeError, ValueError):
            duration = None
        q("""UPDATE obs_recordings
                SET recording_status = 'stopped', recording_ended_at = now(),
                    duration_seconds = coalesce(%s, duration_seconds),
                    source_path = CASE WHEN %s <> '' THEN %s ELSE source_path END,
                    updated_at = now()
              WHERE id = %s AND org_id = %s""",
          (duration, str(result.get("output_path") or "")[:500],
           str(result.get("output_path") or "")[:500], recording_id, device["org_id"]))


@router.post("/obs/v1/recordings")
async def declare_recording(request: Request, device=Depends(require_device)):
    """Let an agent declare a recording it made outside a server-issued command.

    An operator who pressed record in OBS directly still wants the file in the library, and
    refusing that would make the integration useless the first time someone used the keyboard
    shortcut. The row is created in `stopped`, with no campaign and no template, and an operator
    attaches it afterwards.
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Expected a JSON body.") from None
    payload = payload if isinstance(payload, dict) else {}

    duration = payload.get("duration_seconds")
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None

    row = one("""INSERT INTO obs_recordings
                   (org_id, device_id, user_id, title, scene_name, source_path,
                    recording_started_at, recording_ended_at, duration_seconds,
                    recording_status, metadata)
                 VALUES (%s,%s,%s,%s,%s,%s,
                         coalesce(%s::timestamptz, now()), now(), %s, 'stopped', %s)
                 RETURNING *""",
              (device["org_id"], device["id"], device["registered_by"],
               str(payload.get("title") or "")[:200],
               str(payload.get("scene_name") or "")[:120],
               str(payload.get("output_path") or "")[:500],
               payload.get("started_at"), duration,
               json.dumps({"declared_by_agent": True})))
    return {"recording_id": row["id"], "recording_status": row["recording_status"]}


# ---------------------------------------------------------------------------------------------
# resumable upload
# ---------------------------------------------------------------------------------------------

def _staging_path(session_id: int) -> Path:
    """Where one session assembles its file.

    Named from the session id alone. A client-supplied filename never reaches a path here, which
    is the same rule `storage.build_key` enforces for permanent keys and for the same reason:
    there is then no traversal to defend against, rather than a defence to get right.
    """
    base = staging_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / f"obs-upload-{int(session_id)}.part"


@router.post("/obs/v1/uploads")
async def open_upload(request: Request, device=Depends(require_device)):
    """Open a resumable upload session, or short-circuit a file the library already has.

    The digest is declared here, before a byte moves, which is what makes duplicate detection
    free: `media.duplicate_of` is the existing organisation-scoped lookup on `sha256`, so a
    recording that is already stored costs one request and returns the asset it already is.
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Expected a JSON body.") from None
    payload = payload if isinstance(payload, dict) else {}

    filename = storage.safe_filename(str(payload.get("filename") or "recording.mkv"))
    sha256 = str(payload.get("sha256") or "").strip().lower()
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise HTTPException(400, "A lowercase hex SHA-256 of the whole file is required.")
    try:
        declared = int(payload.get("bytes") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared <= 0:
        raise HTTPException(400, "The file size in bytes is required.")
    if declared > max_upload_bytes():
        raise HTTPException(413, f"That recording is {declared // (1024 * 1024)} MB and the "
                                 f"ceiling is {max_upload_bytes() // (1024 * 1024)} MB. Split "
                                 f"the recording, or raise OBS_MAX_UPLOAD_BYTES deliberately.")
    # Refuse a container storage will reject, now rather than after a multi-gigabyte transfer.
    # `check_type` cannot run yet -- there are no bytes to sniff -- so this is the extension
    # half of the same check, and the signature half still runs at completion.
    extension = Path(filename).suffix.lower()
    if extension not in storage.ALLOWED_TYPES:
        raise HTTPException(400, f"{extension or 'That file type'} is not a storable recording. "
                                 f"Accepted: " + ", ".join(sorted(storage.ALLOWED_TYPES)) + ".")

    recording_id = payload.get("recording_id")
    recording = None
    if recording_id is not None:
        recording = one("""SELECT * FROM obs_recordings
                            WHERE id = %s AND org_id = %s AND device_id = %s""",
                        (recording_id, device["org_id"], device["id"]))
        if recording is None:
            raise HTTPException(404, "No such recording for this device.")

    existing = media.duplicate_of(device["org_id"], sha256)
    if existing is not None:
        if recording is not None:
            q("""UPDATE obs_recordings
                    SET media_asset_id = %s, recording_status = 'stored', updated_at = now()
                  WHERE id = %s AND org_id = %s""",
              (existing["id"], recording["id"], device["org_id"]))
        return {"duplicate": True, "media_asset_id": existing["id"],
                "message": "This recording is already in the media library."}

    # Resume an open session for the same recording rather than opening a second one. The
    # partial unique index would refuse the insert anyway; answering with the live session is
    # what makes an interrupted agent able to continue.
    if recording is not None:
        live = one("""SELECT * FROM obs_upload_sessions
                       WHERE recording_id = %s AND status IN ('open', 'completing')""",
                   (recording["id"],))
        if live is not None and live["sha256"] == sha256:
            return _session_view(live, resumed=True)
        if live is not None:
            # Same recording, different file. The old session is dead; fail it and stage afresh.
            _fail_session(live, "A different file was uploaded for this recording.")

    requested_chunk = payload.get("chunk_bytes")
    try:
        requested_chunk = int(requested_chunk) if requested_chunk else chunk_bytes()
    except (TypeError, ValueError):
        requested_chunk = chunk_bytes()
    chunk = max(64 * 1024, min(requested_chunk, max_chunk_bytes()))

    session = one("""INSERT INTO obs_upload_sessions
                       (org_id, device_id, recording_id, filename, declared_bytes, sha256,
                        chunk_bytes, expires_at)
                     VALUES (%s,%s,%s,%s,%s,%s,%s, now() + make_interval(hours => %s))
                     RETURNING *""",
                  (device["org_id"], device["id"], recording["id"] if recording else None,
                   filename, declared, sha256, chunk, upload_session_ttl_hours()))
    path = _staging_path(session["id"])
    path.write_bytes(b"")
    q("UPDATE obs_upload_sessions SET staging_path = %s WHERE id = %s",
      (str(path), session["id"]))
    if recording is not None:
        q("""UPDATE obs_recordings SET recording_status = 'uploading', updated_at = now()
              WHERE id = %s AND org_id = %s""", (recording["id"], device["org_id"]))
    session["staging_path"] = str(path)
    return _session_view(session)


def _session_view(session: dict, *, resumed: bool = False) -> dict:
    return {
        "upload_id": session["id"],
        "chunk_bytes": session["chunk_bytes"],
        "received_bytes": session["received_bytes"],
        "next_index": session["next_index"],
        "declared_bytes": session["declared_bytes"],
        "resumed": resumed,
    }


def _fail_session(session: dict, reason: str) -> None:
    """Fail a session and discard its staged bytes.

    The staging file is removed rather than kept for inspection: it is unvalidated content of
    unknown provenance, and a directory of those is a liability rather than a diagnostic.
    """
    q("""UPDATE obs_upload_sessions SET status = 'failed', last_error = %s, updated_at = now()
          WHERE id = %s""", (reason[:500], session["id"]))
    try:
        Path(session.get("staging_path") or _staging_path(session["id"])).unlink(missing_ok=True)
    except OSError:
        pass
    if session.get("recording_id"):
        q("""UPDATE obs_recordings SET recording_status = 'failed', last_error = %s,
                                       updated_at = now()
              WHERE id = %s""", (reason[:500], session["recording_id"]))


@router.put("/obs/v1/uploads/{upload_id}/chunk")
async def upload_chunk(upload_id: int, request: Request, index: int = 0,
                       device=Depends(require_device)):
    """Append one ordered chunk.

    Three properties worth stating because they are what make this resumable rather than merely
    chunked:

    **Ordered, so there is no reassembly step.** Chunks append to one file in sequence, so the
    staged file is always a valid prefix of the upload and `received_bytes` is always its real
    length. Out-of-order chunks are refused with the index the server wants next, which is the
    whole resume protocol.

    **Idempotent below the watermark.** A chunk the server already has is acknowledged without
    being written, so an agent that lost a response and retried does not corrupt the file.

    **Bounded.** The body is read in pieces against `max_chunk_bytes()` and against the declared
    total, so neither a lying `Content-Length` nor an endless stream can exhaust memory or disk.
    """
    session = one("""SELECT * FROM obs_upload_sessions
                      WHERE id = %s AND device_id = %s""", (upload_id, device["id"]))
    if session is None:
        raise HTTPException(404, "No such upload session for this device.")
    if session["status"] != "open":
        raise HTTPException(409, f"This upload session is {session['status']}.")
    if session["expires_at"] <= _now():
        _fail_session(session, "The upload session expired before it completed.")
        raise HTTPException(409, "This upload session has expired. Start a new one.")

    index = int(index)
    if index < session["next_index"]:
        # Already have it. Acknowledge rather than rewrite.
        return _session_view(session)
    if index > session["next_index"]:
        raise HTTPException(409, f"Chunks must arrive in order; this session needs index "
                                 f"{session['next_index']} next.")

    path = Path(session["staging_path"] or _staging_path(session["id"]))
    ceiling = min(max_chunk_bytes(), session["chunk_bytes"] * 2)
    written = 0
    try:
        with path.open("ab") as out:
            async for piece in request.stream():
                if not piece:
                    continue
                written += len(piece)
                if written > ceiling:
                    raise HTTPException(413, f"A chunk may not exceed {ceiling} bytes.")
                if session["received_bytes"] + written > session["declared_bytes"]:
                    raise HTTPException(
                        400, "This upload has sent more bytes than it declared.")
                out.write(piece)
    except HTTPException:
        # The staged file now holds a partial chunk, so the watermark in the database is no
        # longer its length. Truncate back to the last known-good boundary rather than failing
        # the whole session: the agent can retry this one chunk.
        try:
            with path.open("r+b") as fh:
                fh.truncate(session["received_bytes"])
        except OSError:
            _fail_session(session, "The staged upload could not be truncated after a bad chunk.")
        raise
    except OSError as exc:
        _fail_session(session, f"The staged upload could not be written ({type(exc).__name__}).")
        raise HTTPException(500, "This upload could not be staged on the server.") from None

    if written == 0:
        raise HTTPException(400, "An empty chunk is not a chunk.")

    updated = one("""UPDATE obs_upload_sessions
                        SET received_bytes = received_bytes + %s, next_index = next_index + 1,
                            updated_at = now()
                      WHERE id = %s AND next_index = %s
                      RETURNING *""", (written, session["id"], index))
    if updated is None:
        # Another request advanced the watermark between our read and our write. The bytes we
        # appended are therefore at an unknown offset, so the session cannot be trusted.
        _fail_session(session, "Two concurrent uploads advanced the same session.")
        raise HTTPException(409, "This upload session was advanced concurrently and has been "
                                 "failed. Start a new one.")
    return _session_view(updated)


@router.post("/obs/v1/uploads/{upload_id}/complete")
def complete_upload(upload_id: int, device=Depends(require_device)):
    """Verify the digest, store the file through the existing validator, register the asset.

    `storage.save_path` is what makes this safe, and it is called with no exceptions carved out:
    the extension allow-list, the magic-byte signature, a fresh SHA-256 and the size ceiling all
    run over the reassembled file in the existing code. The only parameter this path chooses is
    which ceiling, and it chooses the OBS-specific one so that a 4 GB recording does not imply a
    4 GB browser upload form.
    """
    session = one("""SELECT * FROM obs_upload_sessions
                      WHERE id = %s AND device_id = %s""", (upload_id, device["id"]))
    if session is None:
        raise HTTPException(404, "No such upload session for this device.")
    if session["status"] == "completed":
        return {"media_asset_id": session["media_asset_id"], "already_completed": True}
    if session["status"] != "open":
        raise HTTPException(409, f"This upload session is {session['status']}.")

    claimed = one("""UPDATE obs_upload_sessions SET status = 'completing', updated_at = now()
                      WHERE id = %s AND status = 'open' RETURNING *""", (session["id"],))
    if claimed is None:
        raise HTTPException(409, "This upload session is already being completed.")

    path = Path(claimed["staging_path"] or _staging_path(claimed["id"]))
    if not path.is_file():
        _fail_session(claimed, "The staged upload is no longer on the server.")
        raise HTTPException(409, "The staged upload is gone. Start a new session.")

    actual = path.stat().st_size
    if actual != claimed["declared_bytes"]:
        _fail_session(claimed, f"The upload is {actual} bytes and declared "
                               f"{claimed['declared_bytes']}.")
        raise HTTPException(400, "This upload is incomplete. Start a new session.")

    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != claimed["sha256"]:
        # The file is not what the agent said it was. It never reaches storage.
        _fail_session(claimed, "The uploaded bytes do not match the declared SHA-256.")
        raise HTTPException(400, "The uploaded file does not match its declared digest. "
                                 "Nothing was stored.")

    try:
        stored = storage.save_path(path, org_id=claimed["org_id"], kind="recording",
                                   filename=claimed["filename"])
    except storage.StorageError as exc:
        _fail_session(claimed, str(exc))
        raise HTTPException(400, str(exc)) from None
    finally:
        path.unlink(missing_ok=True)

    asset = one("""INSERT INTO media_assets
                     (org_id, kind, origin, provider, filename, mime, bytes, sha256,
                      storage_key, uploaded_by)
                   VALUES (%s, 'video', 'upload', 'obs', %s, %s, %s, %s, %s, %s)
                   RETURNING *""",
                (claimed["org_id"], stored.filename, stored.mime, stored.bytes, stored.sha256,
                 stored.key, device["registered_by"]))

    q("""UPDATE obs_upload_sessions
            SET status = 'completed', media_asset_id = %s, completed_at = now(),
                updated_at = now()
          WHERE id = %s""", (asset["id"], claimed["id"]))
    if claimed.get("recording_id"):
        q("""UPDATE obs_recordings
                SET media_asset_id = %s, recording_status = 'stored', updated_at = now()
              WHERE id = %s AND org_id = %s""",
          (asset["id"], claimed["recording_id"], claimed["org_id"]))

    # Probing needs ffprobe, which the API host deliberately does not have, so dimensions and
    # duration are filled in by a worker rather than here. `media_probe` is the existing kind
    # that does exactly that, with the existing idempotency key.
    jobs.enqueue("media_probe", {"asset_id": asset["id"]}, org_id=claimed["org_id"],
                 idempotency_key=f"media_probe:{asset['id']}", max_attempts=3)
    jobs.enqueue("obs_upload_finalise", {"recording_id": claimed.get("recording_id"),
                                         "asset_id": asset["id"]},
                 org_id=claimed["org_id"],
                 idempotency_key=f"obs:upload:{claimed['id']}:finalise", max_attempts=3)
    audit("obs_recording_stored", f"asset #{asset['id']}",
          f"{stored.filename} ({stored.bytes} bytes) from device #{device['id']}")
    return {"media_asset_id": asset["id"], "bytes": stored.bytes,
            "filename": stored.filename}


# ---------------------------------------------------------------------------------------------
# job handlers
# ---------------------------------------------------------------------------------------------

@jobs.handler("obs_upload_finalise")
def finalise_recording_job(job: dict) -> dict:
    """Copy probed media facts onto the recording row once the probe has run.

    Separate from the upload route because probing needs ffprobe and the API host does not have
    it. Returns rather than raises when the probe has not happened yet: the row is re-queued by
    returning a short delay rather than by failing, because a missing probe is a timing fact and
    not an error.
    """
    payload = job["payload"] or {}
    asset_id = payload.get("asset_id")
    recording_id = payload.get("recording_id")
    if not asset_id:
        return {"skipped": "no asset"}

    asset = one("""SELECT id, org_id, duration_s, width, height, probe
                     FROM media_assets WHERE id = %s""", (asset_id,))
    if asset is None:
        return {"skipped": "asset is gone"}
    if asset["probe"] is None:
        # The probe job has not run yet. Ask to be looked at again rather than failing, and
        # bound the wait by the job's own attempt budget.
        jobs.enqueue("obs_upload_finalise", payload, org_id=asset["org_id"],
                     run_after_seconds=60,
                     idempotency_key=f"obs:asset:{asset_id}:finalise:{job['attempts']}",
                     max_attempts=3)
        return {"waiting_for_probe": asset_id}

    if recording_id:
        q("""UPDATE obs_recordings
                SET duration_seconds = coalesce(duration_seconds, %s),
                    metadata = metadata || %s::jsonb,
                    recording_status = 'stored', updated_at = now()
              WHERE id = %s AND org_id = %s""",
          (asset["duration_s"],
           json.dumps({"width": asset["width"], "height": asset["height"]}),
           recording_id, asset["org_id"]))
    return {"recording_id": recording_id, "asset_id": asset_id, "finalised": True}


@jobs.handler("obs_sweep")
def sweep_job(_job: dict) -> dict:
    """Expire stale commands, mark silent devices offline, discard abandoned uploads.

    One job rather than three, because all three are cheap indexed sweeps over partial indexes
    and a single periodic trigger is one fewer thing to schedule.
    """
    expired = q("""UPDATE obs_commands
                      SET status = 'expired', completed_at = now(),
                          error = 'No agent collected this command before it expired.'
                    WHERE status IN ('queued', 'dispatched') AND expires_at <= now()
                RETURNING id""")

    offline = q("""UPDATE obs_devices SET device_status = 'offline'
                    WHERE device_status = 'approved' AND revoked_at IS NULL
                      AND (last_seen_at IS NULL
                           OR last_seen_at < now() - make_interval(secs => %s))
                RETURNING id""", (device_offline_seconds(),))

    stale = q("""SELECT * FROM obs_upload_sessions
                  WHERE status IN ('open', 'completing') AND expires_at <= now()""")
    for session in stale:
        _fail_session(session, "The upload session expired before it completed.")

    # Orphaned staging files: anything left from a session that is no longer live. Bounded by
    # the directory listing rather than by a query, because a file whose row vanished is exactly
    # the case a database query cannot find.
    removed = 0
    try:
        live_ids = {int(r["id"]) for r in q(
            "SELECT id FROM obs_upload_sessions WHERE status IN ('open', 'completing')")}
        for leftover in staging_dir().glob("obs-upload-*.part"):
            try:
                session_id = int(leftover.stem.split("-")[-1])
            except ValueError:
                continue
            if session_id not in live_ids:
                leftover.unlink(missing_ok=True)
                removed += 1
    except OSError:
        pass

    return {"commands_expired": len(expired), "devices_offline": len(offline),
            "uploads_expired": len(stale), "staging_files_removed": removed}


# ---------------------------------------------------------------------------------------------
# operator-facing reads, all organisation-scoped
# ---------------------------------------------------------------------------------------------

def list_devices(org_id: int) -> list[dict]:
    return q("""SELECT d.*,
                       (SELECT count(*) FROM obs_recordings r WHERE r.device_id = d.id) AS
                         recordings,
                       extract(epoch FROM now() - d.last_seen_at) AS seen_seconds_ago
                  FROM obs_devices d
                 WHERE d.org_id = %s AND d.revoked_at IS NULL
                 ORDER BY d.created_at DESC""", (org_id,))


def list_recordings(org_id: int, limit: int = 40) -> list[dict]:
    """Recordings newest first, with the progress of an upload still in flight.

    The upload columns come from a lateral join rather than a plain one, because a recording can
    have several upload sessions over its life -- a resumed transfer is a new session -- and a
    plain join would return the recording once per session. The newest session is the one whose
    progress is worth showing.

    `received_bytes` and `declared_bytes` were being written on every chunk and read by nobody.
    A 2 GB screen recording over a domestic uplink is twenty minutes of apparent silence, and
    "stored" arriving twenty minutes later is indistinguishable from a stuck agent unless the
    page can say how far it has got.
    """
    return q("""SELECT r.*, d.device_name, a.filename, a.bytes, a.storage_key,
                       p.title AS campaign_title,
                       u.status AS upload_status, u.received_bytes, u.declared_bytes,
                       u.updated_at AS upload_at
                  FROM obs_recordings r
                  LEFT JOIN obs_devices d ON d.id = r.device_id
                  LEFT JOIN media_assets a ON a.id = r.media_asset_id
                  LEFT JOIN video_projects p ON p.id = r.campaign_id
                  LEFT JOIN LATERAL (
                       SELECT s.status, s.received_bytes, s.declared_bytes, s.updated_at
                         FROM obs_upload_sessions s
                        WHERE s.recording_id = r.id
                        -- `id` as the tiebreaker, because two sessions created inside one
                        -- transaction share a `created_at` to the microsecond and the ordering
                        -- would otherwise be whichever the planner happened to return.
                        ORDER BY s.created_at DESC, s.id DESC LIMIT 1) u ON true
                 WHERE r.org_id = %s
                 ORDER BY r.created_at DESC LIMIT %s""",
             (org_id, max(1, min(int(limit), 200))))


def upload_progress(recording: dict) -> str:
    """How far an upload has got, as text, or "" when there is nothing in flight.

    Returns a plain string rather than markup so the two pages that show recordings can present
    it however they like, and so this is testable without parsing HTML.
    """
    declared = int(recording.get("declared_bytes") or 0)
    received = int(recording.get("received_bytes") or 0)
    status = recording.get("upload_status") or ""
    if not declared or status in ("", "completed"):
        return ""
    if status in ("failed", "expired"):
        return f"upload {status}"
    percent = min(100, int(received * 100 / declared))
    return f"{percent}% ({received // 1048576} of {declared // 1048576} MB)"


def recent_commands(org_id: int, limit: int = 25) -> list[dict]:
    return q("""SELECT c.*, d.device_name FROM obs_commands c
                  LEFT JOIN obs_devices d ON d.id = c.device_id
                 WHERE c.org_id = %s ORDER BY c.created_at DESC LIMIT %s""",
             (org_id, max(1, min(int(limit), 200))))


# ---------------------------------------------------------------------------------------------
# operator-facing writes
# ---------------------------------------------------------------------------------------------
#
# The HTML for these lives in `creative.py`, which owns the studio pages. What is here is the
# form handling, next to the rules it enforces.

@router.post("/admin/creative/obs/code", dependencies=[Depends(require_admin)])
def mint_code_route():
    """Mint an enrolment code. `admin`, because this authorises a new workstation."""
    org_id = require_org()
    code = mint_enrolment_code(org_id, "", current_user()["id"])
    # Carried in the redirect so it is shown once and is not stored anywhere readable. A code is
    # a short-lived secret, so it reaches the operator and then exists only on their clipboard.
    return RedirectResponse(f"/admin/creative/obs?code={code}", status_code=303)


@router.post("/admin/creative/obs/{device_id}/approve", dependencies=[Depends(require_admin)])
def approve_route(device_id: int):
    approve_device(device_id, require_org(), current_user()["id"])
    return RedirectResponse("/admin/creative/obs?msg=Device+approved.", status_code=303)


@router.post("/admin/creative/obs/{device_id}/revoke", dependencies=[Depends(require_admin)])
def revoke_route(device_id: int):
    revoke_device(device_id, require_org(), current_user()["id"])
    return RedirectResponse("/admin/creative/obs?msg=Device+revoked.", status_code=303)


@router.post("/admin/creative/obs/{device_id}/scenes", dependencies=[Depends(require_admin)])
async def scenes_route(device_id: int, request: Request):
    form = await request.form()
    raw = str(form.get("scenes") or "")
    set_authorised_scenes(device_id, require_org(),
                          [line for line in raw.replace(",", "\n").split("\n")],
                          current_user()["id"])
    return RedirectResponse("/admin/creative/obs?msg=Authorised+scenes+updated.",
                            status_code=303)


@router.post("/admin/creative/obs/{device_id}/command", dependencies=[Depends(require_editor)])
async def command_route(device_id: int, request: Request):
    """Queue a command. `editor`, because this changes what a workstation is doing."""
    org_id = require_org()
    form = await request.form()
    operation = str(form.get("operation") or "")
    # `apply_template` is refused here even though it is in the allow-list, because this route
    # is `editor` and that operation changes a setting on somebody's workstation. It has its own
    # `admin` route with a typed confirmation. Refusing explicitly rather than relying on the
    # form not offering it: the operation arrives in a form field, and "the UI does not show it"
    # is not an authorisation control.
    if operation == "apply_template":
        raise HTTPException(
            400, "Applying a recording preset changes this workstation's OBS settings, so it "
                 "goes through its own confirmation step rather than the command form.")
    scene = str(form.get("scene_name") or "")
    recording_id = form.get("recording_id")

    created_recording = None
    if operation == "start":
        # A recording row is created at `start` rather than at upload, so the campaign and the
        # template the operator chose are attached to the thing being recorded rather than
        # inferred from a file afterwards.
        template = TEMPLATES_BY_KEY.get(str(form.get("template") or ""))
        campaign_id = form.get("campaign_id")
        created_recording = one(
            """INSERT INTO obs_recordings
                 (org_id, device_id, campaign_id, user_id, template_key, title, scene_name,
                  recording_status, metadata)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',%s) RETURNING *""",
            (org_id, device_id, int(campaign_id) if campaign_id else None,
             current_user()["id"], template.key if template else "",
             str(form.get("title") or "")[:200], scene[:120],
             json.dumps({"template": template.key if template else "",
                         "requested_width": template.width if template else None,
                         "requested_height": template.height if template else None,
                         "requested_fps": template.fps if template else None,
                         "container": template.container if template else ""})))
        recording_id = created_recording["id"]

    enqueue_command(device_id, org_id, operation,
                    arguments={"scene_name": scene} if operation == "switch_scene" else None,
                    recording_id=int(recording_id) if recording_id else None,
                    actor_id=current_user()["id"])
    return RedirectResponse("/admin/creative/obs?msg=Command+queued.", status_code=303)


#: What an administrator has to type to apply a preset. A phrase rather than a checkbox, because
#: a checkbox is one click away from an accident and this reconfigures someone else's computer.
APPLY_TEMPLATE_CONFIRMATION = "CHANGE OBS"


@router.post("/admin/creative/obs/{device_id}/apply-template",
             dependencies=[Depends(require_admin)])
async def apply_template_route(device_id: int, request: Request):
    """Apply a recording preset's resolution and frame rate to a workstation's OBS.

    `admin` AND A TYPED CONFIRMATION, which is the whole reason this is not part of the command
    form. Requirement 2.9 says Growth OS must not change somebody's OBS without explicit
    confirmation, and the honest reading of "explicit" is not a dropdown an operator has already
    moved past: it is naming what is about to happen and having a person type it back.

    The preset key is all that crosses the boundary. The resolution and frame rate are resolved
    from `RECORDING_TEMPLATES` inside `enqueue_command`, so there is no request that can set an
    arbitrary canvas size, and the agent bounds the numbers again on arrival.

    The container and audio choices in the preset are not applied, and the message says so. They
    live in the operator's own output profile under machine-specific device names; guessing an
    audio device wrong means silently recording no sound, which is worse than not trying.
    """
    org_id = require_org()
    form = await request.form()
    if str(form.get("confirm") or "").strip() != APPLY_TEMPLATE_CONFIRMATION:
        return RedirectResponse(
            "/admin/creative/obs?error=" + _quote(
                f"Type {APPLY_TEMPLATE_CONFIRMATION} to confirm changing this workstation's OBS "
                f"settings. Nothing was sent."),
            status_code=303)
    key = str(form.get("template") or "").strip()
    try:
        enqueue_command(device_id, org_id, "apply_template",
                        arguments={"template": key}, actor_id=current_user()["id"])
    except HTTPException as exc:
        return RedirectResponse("/admin/creative/obs?error=" + _quote(str(exc.detail)),
                                status_code=303)
    return RedirectResponse(
        "/admin/creative/obs?msg=" + _quote(
            f"Queued: set capture to the {key} preset. The container and audio choices in the "
            f"preset are suggestions and were not applied."),
        status_code=303)


def _quote(text: str) -> str:
    import urllib.parse
    return urllib.parse.quote(str(text)[:400])
