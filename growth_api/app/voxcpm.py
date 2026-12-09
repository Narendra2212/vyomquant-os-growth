"""VoxCPM2 narration, from an on-demand GPU server, with edge-tts as the fallback.

VoxCPM2 (OpenBMB, Apache-2.0 code and weights, 2B parameters, 48 kHz, 30 languages including
Hindi) needs a CUDA GPU with about 8 GB of memory. It does not fit on the media worker (2 ARM
cores, 3.8 GB), so it runs on its own GPU instance -- `infra/voxcpm/` -- that is **stopped
unless a video is being voiced**:

    voiceover stage needs a voice
      -> VOXCPM_INSTANCE_ID set and the server not answering? start the instance, wait for
         /health (a stopped instance costs only its disk)
      -> POST /v1/audio/speech per scene (OpenAI-compatible body)
      -> every call records "last used" in `service_state`
    sweep (every tick): idle for VOXCPM_IDLE_MINUTES -> stop the instance

Select it with VIDEO_VOICE_PROVIDER=voxcpm. If the server cannot be reached the storyboard
engine falls back to edge-tts (VIDEO_VOICE_FALLBACK) and the video page names the provider
that actually spoke each scene, so a fallback is visible rather than silent.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import video
from .db import one, q

log = logging.getLogger(__name__)

STATE = "voxcpm"


def _url() -> str:
    return os.getenv("VOXCPM_URL", "").strip().rstrip("/")


def _instance() -> str:
    return os.getenv("VOXCPM_INSTANCE_ID", "").strip()


def _region() -> str:
    return os.getenv("VOXCPM_REGION", os.getenv("AWS_REGION", "ap-south-1"))


def available() -> tuple[bool, str]:
    if not _url():
        return False, "VOXCPM_URL is not set (see infra/voxcpm/README.md)."
    if _instance():
        return True, f"on-demand GPU server {_instance()} at {_url()}"
    return True, f"server at {_url()}"


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    token = os.getenv("VOXCPM_API_KEY", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _healthy(timeout: float = 5) -> bool:
    try:
        req = urllib.request.Request(f"{_url()}/health", headers=_headers())
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _ec2():
    import boto3

    return boto3.client("ec2", region_name=_region())


def ensure_running(wait_seconds: int | None = None) -> None:
    """Start the GPU instance when it is configured and the server is not answering."""
    if _healthy():
        return
    if not _instance():
        raise RuntimeError(f"VoxCPM server at {_url()} is not answering.")
    wait_seconds = wait_seconds or int(os.getenv("VOXCPM_BOOT_SECONDS", "480"))
    log.info("voxcpm: starting GPU instance %s", _instance())
    try:
        _ec2().start_instances(InstanceIds=[_instance()])
    except Exception as exc:  # noqa: BLE001 - already starting is fine
        log.info("voxcpm: start_instances: %s", exc)
    _touch(started=True)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if _healthy():
            return
        time.sleep(10)
    raise RuntimeError(f"VoxCPM server did not come up within {wait_seconds}s.")


def _touch(**extra) -> None:
    q("""INSERT INTO service_state (name, meta, updated_at) VALUES (%s, %s::jsonb, now())
         ON CONFLICT (name) DO UPDATE SET meta = service_state.meta || EXCLUDED.meta,
                                          updated_at = now()""",
      (STATE, json.dumps({"last_used": time.time(), **extra})))


def synthesise(text: str, destination: Path, *, voice: str, rate: str) -> Path:
    """One scene to an MP3 at `destination`. `voice`/`rate` are edge-tts vocabulary and are
    ignored here: the VoxCPM voice is set on the server (a reference clip or a description) so
    every scene of every video has the same narrator."""
    ensure_running()
    prompt = os.getenv("VOXCPM_VOICE_PROMPT", "").strip()
    body = {"model": os.getenv("VOXCPM_MODEL", "openbmb/VoxCPM2"),
            "input": f"({prompt}){text}" if prompt else text,
            "voice": os.getenv("VOXCPM_VOICE", "narrator"), "response_format": "wav"}
    req = urllib.request.Request(f"{_url()}/v1/audio/speech", data=json.dumps(body).encode(),
                                 headers=_headers(), method="POST")
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "voice.wav"
        with urllib.request.urlopen(req, timeout=int(os.getenv("VOXCPM_TIMEOUT", "600"))) as r:
            wav.write_bytes(r.read())
        if wav.stat().st_size < 1000:
            raise RuntimeError("VoxCPM returned no audio.")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-ar", "48000", "-b:a",
                        "192k", str(destination)], check=True, timeout=300)
    _touch(last_call_seconds=round(time.monotonic() - started, 2))
    return destination


def sweep_idle() -> None:
    """Stop the GPU instance after VOXCPM_IDLE_MINUTES without a call. Runs every tick; costs
    one row read when nothing is configured."""
    if not _instance():
        return
    row = one("SELECT meta FROM service_state WHERE name = %s", (STATE,))
    last = float(((row or {}).get("meta") or {}).get("last_used") or 0)
    idle = float(os.getenv("VOXCPM_IDLE_MINUTES", "10")) * 60
    if last and time.time() - last < idle:
        return
    try:
        ec2 = _ec2()
        state = ec2.describe_instances(InstanceIds=[_instance()])["Reservations"][0][
            "Instances"][0]["State"]["Name"]
        if state == "running":
            log.info("voxcpm: idle, stopping GPU instance %s", _instance())
            ec2.stop_instances(InstanceIds=[_instance()])
            _touch(stopped_at=time.time())
    except Exception:  # noqa: BLE001 - a sweep must not break the tick
        log.exception("voxcpm: idle sweep failed")


video.register_voice_provider(video.VoiceProvider(
    name="voxcpm", available=available, synthesise=synthesise,
    voice_env="VOXCPM_VOICE_PROMPT", rate_env="VOXCPM_VOICE"))
