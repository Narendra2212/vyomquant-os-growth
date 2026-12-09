"""The self-hosted GPU media server: VoxCPM2 voice, Wan 2.2 video, FLUX.1-schnell images.

Replaces Google Veo (billed per second) with open models on our own GPU, which is **stopped
except while it is working**:

    a stage needs voice / footage / an image
      -> server not answering and GPU_MEDIA_INSTANCE_ID set? start the instance, wait for /health
      -> call it (one model is loaded at a time; the server swaps models, never runs two)
      -> every call records "last used" in `service_state`
    sweep (every tick): idle GPU_MEDIA_IDLE_MINUTES -> stop the instance

Models, and why these (see infra/gpu-media/README.md):
    voice   VoxCPM2              Apache-2.0 code + weights, 48 kHz, 30 languages incl. Hindi
    video   Wan2.2-TI2V-5B       Apache-2.0, text- and image-to-video, 720p 24 fps, fits 24 GB
    image   FLUX.1-schnell       Apache-2.0, 4-step images (FLUX.1-dev is non-commercial)
LTX-2.5 was considered and not chosen: 22B parameters, a 66 GB download, and a licence that
requires a paid agreement above US$10M revenue.

Settings: GPU_MEDIA_URL, GPU_MEDIA_API_KEY, GPU_MEDIA_INSTANCE_ID. The VOXCPM_* names from the
first version still work as fallbacks.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from pathlib import Path

from .db import one, q

log = logging.getLogger(__name__)

STATE = "gpu_media"


def _env(name: str, legacy: str = "") -> str:
    return (os.getenv(name, "") or (os.getenv(legacy, "") if legacy else "")).strip()


def url() -> str:
    return _env("GPU_MEDIA_URL", "VOXCPM_URL").rstrip("/")


def instance() -> str:
    return _env("GPU_MEDIA_INSTANCE_ID", "VOXCPM_INSTANCE_ID")


def region() -> str:
    return _env("GPU_MEDIA_REGION", "VOXCPM_REGION") or os.getenv("AWS_REGION", "ap-south-1")


def available() -> tuple[bool, str]:
    if not url():
        return False, "GPU_MEDIA_URL is not set (see infra/gpu-media/README.md)."
    if instance():
        return True, f"on-demand GPU server {instance()} at {url()}"
    return True, f"GPU server at {url()}"


def headers() -> dict:
    out = {"Content-Type": "application/json"}
    token = _env("GPU_MEDIA_API_KEY", "VOXCPM_API_KEY")
    if token:
        out["Authorization"] = f"Bearer {token}"
    return out


def healthy(timeout: float = 5) -> bool:
    try:
        req = urllib.request.Request(f"{url()}/health", headers=headers())
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _ec2():
    import boto3

    return boto3.client("ec2", region_name=region())


def touch(**extra) -> None:
    q("""INSERT INTO service_state (name, meta, updated_at) VALUES (%s, %s::jsonb, now())
         ON CONFLICT (name) DO UPDATE SET meta = service_state.meta || EXCLUDED.meta,
                                          updated_at = now()""",
      (STATE, json.dumps({"last_used": time.time(), **extra})))


def ensure_running(wait_seconds: int | None = None) -> None:
    """Start the GPU instance when it is configured and the server is not answering."""
    if healthy():
        return
    if not instance():
        raise RuntimeError(f"GPU media server at {url()} is not answering.")
    wait_seconds = wait_seconds or int(os.getenv("GPU_MEDIA_BOOT_SECONDS", "600"))
    log.info("gpu-media: starting instance %s", instance())
    try:
        _ec2().start_instances(InstanceIds=[instance()])
    except Exception as exc:  # noqa: BLE001 - already starting is fine
        log.info("gpu-media: start_instances: %s", exc)
    touch(started=time.time())
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if healthy():
            return
        time.sleep(10)
    raise RuntimeError(f"GPU media server did not come up within {wait_seconds}s.")


def post(path: str, body: dict, destination: Path, *, timeout: int = 1800) -> dict:
    """POST to the server, write the binary answer to `destination`. Returns timing."""
    ensure_running()
    req = urllib.request.Request(f"{url()}{path}", data=json.dumps(body).encode(),
                                 headers=headers(), method="POST")
    started = time.monotonic()
    touch()  # a long generation must not look idle to the sweep
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        destination.write_bytes(resp.read())
    seconds = round(time.monotonic() - started, 2)
    touch(last_call=path, last_call_seconds=seconds)
    if destination.stat().st_size < 1000:
        raise RuntimeError(f"GPU media server returned no media for {path}.")
    return {"gpu_seconds": seconds}


def generate_video(prompt: str, destination: Path, *, size: tuple[int, int],
                   seconds: float, image: Path | None = None) -> dict:
    """Wan 2.2 text-to-video (or image-to-video with `image`), 720p 24 fps, up to ~5 s; the
    caller fits it to the scene length."""
    import base64

    portrait = size[1] > size[0]
    body = {"prompt": prompt, "width": 704 if portrait else 1280,
            "height": 1280 if portrait else 704,
            "num_frames": min(121, max(49, int(min(seconds, 5.0) * 24) // 4 * 4 + 1)),
            "steps": int(os.getenv("GPU_MEDIA_VIDEO_STEPS", "30")),
            "negative_prompt": os.getenv(
                "GPU_MEDIA_NEGATIVE_PROMPT",
                "text, watermark, logo, subtitles, faces, people, blurry, distorted, low quality")}
    if image is not None:
        body["image_b64"] = base64.b64encode(Path(image).read_bytes()).decode()
    return post("/v1/video/generations", body, destination)


def generate_image(prompt: str, destination: Path, *, size: tuple[int, int]) -> dict:
    """FLUX.1-schnell, 4 steps."""
    w, h = (768, 1344) if size[1] > size[0] else (1344, 768)
    return post("/v1/images/generations", {"prompt": prompt, "width": w, "height": h},
                destination, timeout=600)


def sweep_idle() -> None:
    """Stop the GPU instance after GPU_MEDIA_IDLE_MINUTES without a call."""
    if not instance():
        return
    row = one("SELECT meta FROM service_state WHERE name = %s", (STATE,))
    last = float(((row or {}).get("meta") or {}).get("last_used") or 0)
    idle = float(_env("GPU_MEDIA_IDLE_MINUTES", "VOXCPM_IDLE_MINUTES") or 10) * 60
    if last and time.time() - last < idle:
        return
    try:
        ec2 = _ec2()
        state = ec2.describe_instances(InstanceIds=[instance()])["Reservations"][0][
            "Instances"][0]["State"]["Name"]
        if state == "running":
            log.info("gpu-media: idle, stopping instance %s", instance())
            ec2.stop_instances(InstanceIds=[instance()])
            touch(stopped_at=time.time())
    except Exception:  # noqa: BLE001 - a sweep must not break the tick
        log.exception("gpu-media: idle sweep failed")
