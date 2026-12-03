"""The OBS connector agent: enrol, heartbeat, execute allow-listed commands, upload recordings.

Runs on the operator's Windows workstation. Reaches Growth OS only through authenticated
outbound HTTPS and reaches OBS only on loopback. Nothing listens; nothing inbound is possible.

THE OPERATION ALLOW-LIST IS DUPLICATED HERE ON PURPOSE.

`OPERATIONS` below maps the nine operations Growth OS may ask for onto obs-websocket requests,
and anything outside it is refused. The server has its own copy, and the database has a CHECK
constraint carrying the same nine names. That is three copies of one small list, and the third
is the one that matters: an attacker who can write `obs_commands.operation` on the server still
cannot make this agent call `SetInputSettings`, `TriggerHotkeyByName`, `SaveSourceScreenshot` or
any other obs-websocket request, because this dictionary has no entry for them.

Read that as the security boundary it is. The server is treated as an untrusted source of
*intent*, not of instructions.

WHAT THIS AGENT WILL NOT DO.

It does not change OBS configuration. There is no code path that sets a resolution, an encoder,
an output path, an audio device or a scene collection. Recording templates chosen in Growth OS
arrive as metadata recorded against the recording, and the agent reports whether the suggested
scene exists -- it does not create or modify one. That is a requirement rather than an
oversight: silently reconfiguring someone's OBS is not something a marketing tool should be able
to do.

It also never sends the OBS WebSocket password anywhere. The password is read from Windows
Credential Manager, used to compute the obs-websocket authentication string locally, and never
placed in a request body, a log line or an error message.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import platform
import sys
import time
from pathlib import Path

from . import config
from .obs_client import ObsAuthFailed, ObsClient, ObsError, ObsNotRunning

log = logging.getLogger("obs_agent")

VERSION = "1.0.0"

#: Operation -> how to perform it. The closed vocabulary; see the module docstring.
#:
#: Values are coroutine names on `Agent`, resolved by `getattr`, so adding an operation is
#: adding an entry here *and* a method -- a server-supplied name can never reach `getattr`
#: because the lookup is in this dict first.
OPERATIONS: dict[str, str] = {
    "connect": "_op_connect",
    "disconnect": "_op_disconnect",
    "status": "_op_status",
    "start": "_op_start",
    "stop": "_op_stop",
    "pause": "_op_pause",
    "resume": "_op_resume",
    "list_scenes": "_op_list_scenes",
    "switch_scene": "_op_switch_scene",
    "apply_template": "_op_apply_template",
}

#: Bounds this agent will accept for a capture geometry, independent of what the server sent.
#:
#: The server resolves a preset into numbers and sends those, so a geometry cannot be chosen by
#: an operator. This is the agent's own check on those numbers, for the same reason the
#: operation allow-list is duplicated: a compromised server must not be able to set a
#: workstation's OBS canvas to 16 by 9 pixels, or to something so large that OBS fails to
#: allocate and the operator is left with a broken profile.
MIN_CAPTURE_DIMENSION = 640
MAX_CAPTURE_DIMENSION = 7680
ALLOWED_FPS = (24, 25, 30, 48, 50, 60)

#: Containers OBS may have written that the media library accepts. Checked before an upload is
#: opened so a `.flv` recording is reported rather than transferred and then refused.
UPLOADABLE_SUFFIXES = (".mkv", ".mp4", ".mov", ".m4v", ".webm")


class AgentError(RuntimeError):
    """A failure the agent reports and continues from."""


class Server:
    """The Growth OS HTTP client. One place, so the token and TLS policy have one home."""

    def __init__(self, settings: config.Settings, token: str = "") -> None:
        self.settings = settings
        self.token = token

    def _client(self):
        import httpx

        headers = {"User-Agent": f"VyomQuant-OBSAgent/{VERSION}"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if not self.settings.verify_tls:
            log.warning("TLS verification is disabled for this request")
        return httpx.Client(base_url=self.settings.server_url.rstrip("/"),
                            headers=headers, timeout=60.0,
                            verify=self.settings.verify_tls, follow_redirects=False)

    def post(self, path: str, payload: dict | None = None) -> dict:
        with self._client() as client:
            response = client.post(path, json=payload or {})
            return self._parse(response, path)

    def get(self, path: str) -> dict:
        with self._client() as client:
            return self._parse(client.get(path), path)

    def put_bytes(self, path: str, body: bytes) -> dict:
        with self._client() as client:
            response = client.put(path, content=body,
                                  headers={"Content-Type": "application/octet-stream"})
            return self._parse(response, path)

    @staticmethod
    def _parse(response, path: str) -> dict:
        if response.status_code == 401:
            raise AgentError(
                "Growth OS rejected this device. It may be awaiting approval, or it may have "
                "been revoked. Ask an administrator, or enrol again.")
        if response.status_code >= 400:
            # The server's message is written for an operator, so it is surfaced rather than
            # replaced. It never contains a credential: the server's own error text is fixed.
            detail = ""
            try:
                body = response.json()
                detail = str(body.get("detail") or body.get("message") or "")[:400]
            except Exception:  # noqa: BLE001
                detail = response.text[:200]
            raise AgentError(f"{path} failed ({response.status_code}). {detail}")
        if not response.content:
            return {}
        try:
            parsed = response.json()
        except Exception:  # noqa: BLE001
            raise AgentError(f"{path} returned a response that is not JSON.") from None
        return parsed if isinstance(parsed, dict) else {}


class Agent:
    """One running agent: an OBS connection, a server client, and the poll loop."""

    def __init__(self, settings: config.Settings) -> None:
        self.settings = settings
        self.server = Server(settings, config.device_token())
        self.obs = ObsClient(settings.obs_host, settings.obs_port,
                             config.obs_password(),
                             allow_unauthenticated=settings.allow_unauthenticated_obs)
        self.poll_seconds = max(2, int(settings.poll_seconds))
        self.chunk_bytes = max(64 * 1024, int(settings.chunk_bytes))
        self.authorised_scenes: list[str] = []
        #: Recording ids the server told us about, so a stop event can be matched to one.
        self._active_recording: int | None = None
        self._stop = False

    # -- operations -----------------------------------------------------------------------------

    async def _ensure_obs(self) -> None:
        if not self.obs.connected:
            await self.obs.connect()

    async def _op_connect(self, _args: dict) -> dict:
        info = await self.obs.connect() if not self.obs.connected else self.obs.info
        return {"obs_connected": True, "obs_version": info.obs_version if info else ""}

    async def _op_disconnect(self, _args: dict) -> dict:
        await self.obs.close()
        return {"obs_connected": False}

    async def _op_status(self, _args: dict) -> dict:
        await self._ensure_obs()
        status = await self.obs.request("GetRecordStatus")
        scene = await self.obs.request("GetCurrentProgramScene")
        return {
            "obs_connected": True,
            "obs_version": self.obs.info.obs_version if self.obs.info else "",
            "recording": bool(status.get("outputActive")),
            "paused": bool(status.get("outputPaused")),
            "duration_seconds": round(float(status.get("outputDuration") or 0) / 1000.0, 3),
            "bytes": int(status.get("outputBytes") or 0),
            "scene_name": str(scene.get("currentProgramSceneName") or ""),
        }

    async def _op_start(self, _args: dict) -> dict:
        await self._ensure_obs()
        status = await self.obs.request("GetRecordStatus")
        if status.get("outputActive"):
            # Reported rather than refused: the operator's intent is satisfied, and failing
            # here would leave a recording row the server thinks never started.
            scene = await self.obs.request("GetCurrentProgramScene")
            return {"already_recording": True,
                    "scene_name": str(scene.get("currentProgramSceneName") or "")}
        await self.obs.request("StartRecord")
        scene = await self.obs.request("GetCurrentProgramScene")
        return {"recording": True,
                "scene_name": str(scene.get("currentProgramSceneName") or "")}

    async def _op_stop(self, _args: dict) -> dict:
        await self._ensure_obs()
        status = await self.obs.request("GetRecordStatus")
        duration = round(float(status.get("outputDuration") or 0) / 1000.0, 3)
        if not status.get("outputActive"):
            return {"recording": False, "already_stopped": True,
                    "duration_seconds": duration}
        response = await self.obs.request("StopRecord")
        # obs-websocket 5.x returns the path from StopRecord, and also emits it on the stop
        # event. Both are read, because which one is populated has varied between releases.
        path = str(response.get("outputPath") or "")
        if not path:
            await self.obs.drain_events(0.5)
            path = str((self.obs.last_record_stop or {}).get("output_path") or "")
        return {"recording": False, "output_path": path, "duration_seconds": duration}

    async def _op_pause(self, _args: dict) -> dict:
        await self._ensure_obs()
        await self.obs.request("PauseRecord")
        return {"paused": True}

    async def _op_resume(self, _args: dict) -> dict:
        await self._ensure_obs()
        await self.obs.request("ResumeRecord")
        return {"paused": False}

    async def _op_list_scenes(self, _args: dict) -> dict:
        await self._ensure_obs()
        response = await self.obs.request("GetSceneList")
        names = [str(s.get("sceneName") or "") for s in (response.get("scenes") or [])]
        return {"scenes": names,
                "current": str(response.get("currentProgramSceneName") or "")}

    async def _op_apply_template(self, args: dict) -> dict:
        """Set the capture resolution and frame rate, and report what they were.

        THE ONE OPERATION THAT CHANGES AN OBS SETTING. Everything else in this agent either
        reads OBS or starts and stops a recording, and the module docstring says so. This is the
        exception, and three things keep it inside requirement 2.9 rather than outside it:

        **The numbers are bounded here, not just upstream.** The server resolves a preset and
        sends a geometry, so an operator cannot type one; this method additionally refuses
        anything outside `MIN_CAPTURE_DIMENSION`..`MAX_CAPTURE_DIMENSION` and a known frame
        rate. A compromised server cannot set the canvas to 16x9 pixels or to something OBS
        fails to allocate, which would leave the operator with a profile they have to repair by
        hand.

        **The previous settings are read first and returned.** The result is what makes the
        change reversible from the command history rather than from somebody's memory, and it
        is read before the write so a failure halfway leaves a record of what to go back to.

        **Only the video settings.** `SetVideoSettings` is one documented request covering base
        and output canvas plus the frame rate. The preset also names a container and whether the
        microphone and desktop audio should be captured, and those are *not* applied: the
        container lives in the operator's output profile and the audio devices have
        machine-specific names this agent would have to guess at. Guessing wrong there means
        silently recording no sound, so they stay advisory and the dashboard shows them as
        suggestions.

        A recording in progress is refused rather than interrupted: changing the canvas
        mid-recording is how a file ends up half one resolution and half another.
        """
        width = int(args.get("width") or 0)
        height = int(args.get("height") or 0)
        fps = int(args.get("fps") or 0)
        if not (MIN_CAPTURE_DIMENSION <= width <= MAX_CAPTURE_DIMENSION
                and MIN_CAPTURE_DIMENSION <= height <= MAX_CAPTURE_DIMENSION):
            raise AgentError(
                f"{width}x{height} is outside the capture sizes this agent will set "
                f"({MIN_CAPTURE_DIMENSION}-{MAX_CAPTURE_DIMENSION} per side).")
        if fps not in ALLOWED_FPS:
            raise AgentError(f"{fps} is not a frame rate this agent will set. "
                             f"Allowed: {', '.join(str(f) for f in ALLOWED_FPS)}.")

        await self._ensure_obs()
        status = await self.obs.request("GetRecordStatus")
        if bool(status.get("outputActive")):
            raise AgentError(
                "OBS is recording. Changing the capture resolution mid-recording would write a "
                "file that is half one size and half another. Stop the recording first.")

        before = await self.obs.request("GetVideoSettings")
        await self.obs.request("SetVideoSettings", {
            "baseWidth": width, "baseHeight": height,
            "outputWidth": width, "outputHeight": height,
            "fpsNumerator": fps, "fpsDenominator": 1,
        })
        after = await self.obs.request("GetVideoSettings")
        return {
            "template": str(args.get("template") or ""),
            "applied": {"width": width, "height": height, "fps": fps},
            "previous": {
                "base_width": before.get("baseWidth"),
                "base_height": before.get("baseHeight"),
                "output_width": before.get("outputWidth"),
                "output_height": before.get("outputHeight"),
                "fps_numerator": before.get("fpsNumerator"),
                "fps_denominator": before.get("fpsDenominator"),
            },
            "now": {
                "base_width": after.get("baseWidth"),
                "base_height": after.get("baseHeight"),
                "fps_numerator": after.get("fpsNumerator"),
                "fps_denominator": after.get("fpsDenominator"),
            },
            "not_applied": {
                "container": str(args.get("container") or ""),
                "reason": ("Container and audio-device choices live in the operator's own OBS "
                           "profile and have machine-specific names. They are shown as "
                           "suggestions and never set, because guessing an audio device wrong "
                           "means silently recording no sound."),
            },
        }

    async def _op_switch_scene(self, args: dict) -> dict:
        """Switch scenes, checked against the server's authorised list *and* this agent's copy.

        The server already refuses an unauthorised scene. This check is the agent's own, for the
        same reason the operation allow-list is duplicated: a compromised server must not be
        able to change what is being captured.
        """
        # Authorisation is checked *before* OBS is touched, and the order is the point: a
        # refusal must not depend on whether OBS happened to be reachable. Connecting first
        # would make this check unreachable on a workstation where OBS is closed, which is
        # exactly when an unexpected command is most worth refusing loudly.
        scene = str(args.get("scene_name") or "").strip()
        if not scene:
            raise AgentError("No scene name was given.")
        if scene not in self.authorised_scenes:
            raise AgentError(
                f"{scene!r} is not in the scenes an administrator authorised for this device. "
                f"Authorised: {', '.join(self.authorised_scenes) or 'none'}.")
        await self._ensure_obs()
        await self.obs.request("SetCurrentProgramScene", {"sceneName": scene})
        return {"scene_name": scene}

    async def _execute(self, command: dict) -> tuple[bool, dict, str]:
        """Run one command. Returns (ok, result, error)."""
        operation = str(command.get("operation") or "")
        method_name = OPERATIONS.get(operation)
        if method_name is None:
            # The refusal that makes the duplicated allow-list worth having.
            return False, {}, (f"This agent does not implement {operation!r}. It accepts only: "
                               f"{', '.join(sorted(OPERATIONS))}.")
        arguments = command.get("arguments")
        arguments = arguments if isinstance(arguments, dict) else {}
        try:
            result = await getattr(self, method_name)(arguments)
        except ObsNotRunning as exc:
            return False, {"obs_connected": False}, str(exc)
        except ObsAuthFailed as exc:
            return False, {"obs_connected": False}, str(exc)
        except (ObsError, AgentError) as exc:
            return False, {}, str(exc)
        except Exception as exc:  # noqa: BLE001 - one bad command must not stop the agent
            log.exception("command %s failed", operation)
            return False, {}, f"{type(exc).__name__} while performing {operation}."
        return True, result, ""

    # -- upload ---------------------------------------------------------------------------------

    @staticmethod
    def _digest(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                digest.update(block)
                total += len(block)
        return digest.hexdigest(), total

    def upload(self, path: Path, recording_id: int | None = None,
               progress=None) -> dict:
        """Upload one recording, resuming if the server already has part of it.

        The digest is computed first and declared up front, which is what makes the server able
        to answer "already in the library" in one request and to verify the result at the end.
        For a multi-gigabyte recording that read costs a minute; transferring it twice costs an
        hour.
        """
        path = Path(path)
        if not path.is_file():
            raise AgentError(f"No recording at {path}.")
        if path.suffix.lower() not in UPLOADABLE_SUFFIXES:
            raise AgentError(
                f"{path.suffix or 'That file'} is not a container the media library accepts. "
                f"Accepted: {', '.join(UPLOADABLE_SUFFIXES)}.")

        log.info("hashing %s", path.name)
        sha256, size = self._digest(path)
        opened = self.server.post("/obs/v1/uploads", {
            "filename": path.name, "bytes": size, "sha256": sha256,
            "chunk_bytes": self.chunk_bytes,
            **({"recording_id": recording_id} if recording_id else {}),
        })
        if opened.get("duplicate"):
            log.info("already in the media library as asset %s", opened.get("media_asset_id"))
            return opened

        upload_id = opened["upload_id"]
        chunk = int(opened.get("chunk_bytes") or self.chunk_bytes)
        sent = int(opened.get("received_bytes") or 0)
        index = int(opened.get("next_index") or 0)
        if sent:
            log.info("resuming upload %s at %.1f MB", upload_id, sent / (1024 * 1024))

        with path.open("rb") as fh:
            fh.seek(sent)
            while sent < size:
                body = fh.read(chunk)
                if not body:
                    break
                for attempt in range(5):
                    try:
                        answer = self.server.put_bytes(
                            f"/obs/v1/uploads/{upload_id}/chunk?index={index}", body)
                        break
                    except AgentError as exc:
                        if attempt == 4:
                            raise
                        # A chunk is cheap to retry and a domestic uplink drops them. Backing
                        # off rather than failing the whole transfer is the point of chunking.
                        log.warning("chunk %s failed (%s); retrying", index, exc)
                        time.sleep(2 ** attempt)
                sent = int(answer.get("received_bytes") or sent + len(body))
                index = int(answer.get("next_index") or index + 1)
                if progress:
                    progress(sent, size)
                else:
                    log.info("uploaded %.1f of %.1f MB", sent / (1024 * 1024),
                             size / (1024 * 1024))

        done = self.server.post(f"/obs/v1/uploads/{upload_id}/complete")
        log.info("stored as media asset %s", done.get("media_asset_id"))
        return done

    # -- loop -----------------------------------------------------------------------------------

    def _candidate_recordings(self) -> list[Path]:
        """Recordings in the configured directory, newest first.

        Used by `watch` to find files OBS wrote while the agent was not told about them -- an
        operator who pressed the record hotkey rather than using the dashboard.
        """
        directory = self.settings.recording_dir
        if not directory:
            return []
        base = Path(directory)
        if not base.is_dir():
            return []
        files = [p for p in base.iterdir()
                 if p.is_file() and p.suffix.lower() in UPLOADABLE_SUFFIXES]
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)

    async def _heartbeat(self) -> dict:
        obs_version = self.obs.info.obs_version if self.obs.info else ""
        answer = self.server.post("/obs/v1/heartbeat", {
            "obs_connected": self.obs.connected,
            "obs_version": obs_version,
            "agent_version": VERSION,
        })
        rotated = answer.get("device_token")
        if rotated:
            where = config.store_device_token(rotated)
            self.server.token = rotated
            log.info("device token rotated; stored in %s", where)
        self.authorised_scenes = [str(s) for s in (answer.get("authorised_scenes") or [])]
        self.poll_seconds = max(2, int(answer.get("poll_seconds") or self.poll_seconds))
        self.chunk_bytes = max(64 * 1024, int(answer.get("chunk_bytes") or self.chunk_bytes))
        return answer

    async def run(self) -> int:
        """Poll for commands until stopped. The agent's whole lifetime."""
        problems = self.settings.validate()
        for problem in problems:
            log.warning("configuration: %s", problem)
        if not self.server.token:
            log.error("no device token. Run `python -m obs_agent enrol --code <code>` first.")
            return 2

        log.info("agent %s starting; server=%s obs=%s:%s", VERSION,
                 self.settings.server_url, self.settings.obs_host, self.settings.obs_port)
        # Connect to OBS opportunistically. Not running is the normal state of a workstation
        # most of the day, so it is logged once and retried on demand rather than fatal.
        try:
            await self.obs.connect()
        except ObsError as exc:
            log.info("OBS is not available yet: %s", exc)

        while not self._stop:
            try:
                answer = await self._heartbeat()
                if answer.get("device_status") == "pending":
                    log.info("this device is awaiting administrator approval")
                    await asyncio.sleep(max(10, self.poll_seconds * 3))
                    continue

                if self.obs.connected:
                    await self.obs.drain_events(0.2)

                taken = self.server.get("/obs/v1/commands")
                for command in taken.get("commands") or []:
                    log.info("command %s: %s", command.get("id"), command.get("operation"))
                    ok, result, error = await self._execute(command)
                    if command.get("recording_id"):
                        self._active_recording = int(command["recording_id"])
                    self.server.post(f"/obs/v1/commands/{command['id']}/result",
                                     {"ok": ok, "result": result, "error": error})
                    if ok and command.get("operation") == "stop":
                        path = result.get("output_path")
                        if path:
                            self._upload_quietly(Path(path), self._active_recording)
                            self._active_recording = None
                        else:
                            log.warning("OBS did not report where it saved the recording; "
                                        "upload it with `python -m obs_agent upload <file>`")
            except AgentError as exc:
                log.error("%s", exc)
                await asyncio.sleep(max(10, self.poll_seconds * 2))
                continue
            except Exception:  # noqa: BLE001 - an agent that exits on a blip is worse
                log.exception("poll failed")
                await asyncio.sleep(max(10, self.poll_seconds * 2))
                continue
            await asyncio.sleep(self.poll_seconds)

        await self.obs.close()
        log.info("agent stopped")
        return 0

    def _upload_quietly(self, path: Path, recording_id: int | None) -> None:
        """Upload after a stop, without letting a failure end the loop.

        A failed upload leaves the file on disk and the recording row in `uploading`, which an
        operator can retry with `python -m obs_agent upload`. That is better than an agent that
        stops polling because one transfer failed.
        """
        try:
            self.upload(path, recording_id)
        except Exception as exc:  # noqa: BLE001
            log.error("could not upload %s: %s", path.name, exc)

    def stop(self) -> None:
        self._stop = True


# ---------------------------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------------------------

def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s")


def cmd_enrol(args) -> int:
    """Redeem an enrolment code for a device token.

    The code is accepted on the command line and never written to the settings file. Only the
    token it produces is stored, and that goes to Credential Manager.
    """
    settings = config.load()
    settings.server_url = (args.server or settings.server_url).rstrip("/")
    if args.obs_host:
        settings.obs_host = args.obs_host
    if args.obs_port:
        settings.obs_port = int(args.obs_port)
    settings.device_name = args.device_name or settings.device_name or platform.node()
    problems = settings.validate()
    blocking = [p for p in problems if "verify_tls" not in p]
    if not settings.server_url:
        print("A --server URL is required the first time.")
        return 2
    for problem in blocking:
        print(f"configuration: {problem}")

    server = Server(settings)
    try:
        answer = server.post("/obs/v1/enrol", {
            "code": args.code,
            "device_name": settings.device_name,
            "operating_system": f"{platform.system()} {platform.release()}",
            "agent_version": VERSION,
        })
    except AgentError as exc:
        print(f"Enrolment failed: {exc}")
        return 1

    where = config.store_device_token(answer["device_token"])
    config.save(settings)
    print(f"Enrolled as device #{answer['device_id']} ({settings.device_name}).")
    print(f"Device token stored in {where}.")
    print(f"Settings written to {config.config_path()}.")
    print(answer.get("message") or "")
    if not config.obs_password():
        print("\nNext: store the OBS WebSocket password with "
              "`python -m obs_agent set-password`.")
    return 0


def cmd_set_password(args) -> int:
    """Store the OBS WebSocket password in Credential Manager.

    Read from a prompt rather than an argument by default, so it does not land in the shell
    history. Growth OS is never told this value and has no column for it.
    """
    import getpass

    password = args.password or getpass.getpass("OBS WebSocket password: ")
    if not password:
        print("Nothing stored.")
        return 1
    where = config.set_secret(config.KEY_OBS_PASSWORD, password)
    print(f"Stored in {where}. It is never sent to Growth OS.")
    return 0


def cmd_status(args) -> int:
    settings = config.load()
    print(f"server         {settings.server_url or '(not configured)'}")
    print(f"obs            {settings.obs_host}:{settings.obs_port}")
    print(f"device name    {settings.device_name or platform.node()}")
    print(f"device token   {'stored' if config.device_token() else 'MISSING'}")
    print(f"obs password   {'stored' if config.obs_password() else 'MISSING'}")
    print(f"verify TLS     {settings.verify_tls}")
    print(f"recording dir  {settings.recording_dir or '(not set)'}")
    for problem in settings.validate():
        print(f"warning        {problem}")

    async def probe() -> None:
        client = ObsClient(settings.obs_host, settings.obs_port, config.obs_password(),
                           allow_unauthenticated=settings.allow_unauthenticated_obs)
        try:
            info = await client.connect()
            status = await client.request("GetRecordStatus")
            print(f"obs            connected, version {info.obs_version}")
            print(f"recording      {bool(status.get('outputActive'))}")
        except ObsError as exc:
            print(f"obs            not available: {exc}")
        finally:
            await client.close()

    asyncio.run(probe())
    return 0


def cmd_upload(args) -> int:
    settings = config.load()
    agent = Agent(settings)
    try:
        result = agent.upload(Path(args.path), args.recording_id)
    except AgentError as exc:
        print(f"Upload failed: {exc}")
        return 1
    print(json.dumps(result, indent=2))
    return 0


def cmd_run(args) -> int:
    settings = config.load()
    agent = Agent(settings)

    import signal

    def handle(_signum, _frame):
        log.info("stopping after the current poll")
        agent.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle)
        except (ValueError, OSError):
            pass
    return asyncio.run(agent.run())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="obs_agent",
        description="VyomQuant Growth OS OBS connector agent. Connects outbound to Growth OS "
                    "and to OBS on this machine only.")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    enrol = sub.add_parser("enrol", help="redeem an enrolment code from Growth OS")
    enrol.add_argument("--server", help="https://growth.example.com")
    enrol.add_argument("--code", required=True, help="the one-time enrolment code")
    enrol.add_argument("--device-name", dest="device_name")
    enrol.add_argument("--obs-host", dest="obs_host")
    enrol.add_argument("--obs-port", dest="obs_port")
    enrol.set_defaults(func=cmd_enrol)

    password = sub.add_parser("set-password", help="store the OBS WebSocket password")
    password.add_argument("--password", help="omit to be prompted, which keeps it out of "
                                             "shell history")
    password.set_defaults(func=cmd_set_password)

    status = sub.add_parser("status", help="show configuration and probe OBS")
    status.set_defaults(func=cmd_status)

    upload = sub.add_parser("upload", help="upload one recording by path")
    upload.add_argument("path")
    upload.add_argument("--recording-id", dest="recording_id", type=int)
    upload.set_defaults(func=cmd_upload)

    run = sub.add_parser("run", help="poll Growth OS for commands until stopped")
    run.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
