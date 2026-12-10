"""The self-hosted GPU media server: created for a batch of work, deleted when it is done.

No GPU runs 24/7 and no paid footage API is used. When a stage needs voice, AI footage, an
image or music:

    no server answering?
      -> launch a GPU instance: spot first (about 60 % cheaper), on-demand if spot is refused,
         smallest type that fits the work (voice: T4 16 GB; video: L4 24 GB ...)
      -> its boot script installs the server from S3, restores models from the S3 cache (fast,
         same region, no internet download after the first time) and starts serving
      -> every video queued meanwhile uses the same instance
    no request for GPU_MEDIA_IDLE_MINUTES (3)?
      -> the server copies any new model files to S3 and powers off; the instance is set to
         terminate on power-off, so it deletes itself. GPU_MEDIA_MAX_HOURS (3) is a hard stop,
         and the worker's sweep terminates anything left over.

Fixed cost while idle: the S3 model cache only (~60 GB, about $1.5/month). Everything else is
per-minute while a video is being made.

Models (all open, served by growth_api/app/data/gpu_media_server.py):
    voice VoxCPM2 · video Wan2.2-TI2V-5B · image FLUX.1-schnell · music ACE-Step 1.5

Modes: GPU_MEDIA_AUTO_LAUNCH=true (the above), or GPU_MEDIA_URL for a server you run yourself.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
import urllib.request
from pathlib import Path

from .db import one, q

log = logging.getLogger(__name__)

STATE = "gpu_media"
TAG = "vyomquant-gpu-media"
PORT = 8808
SERVER_FILE = Path(__file__).parent / "data" / "gpu_media_server.py"

#: Instance types to try, smallest that fits first. Prices (ap-south-1, Dec 2026): g4dn.xlarge
#: $0.58 on-demand / ~$0.38 spot; g6.xlarge $0.97 / ~$0.42; g5.xlarge $1.21 / ~$0.69.
#: Voice also prefers the L4: measured, VoxCPM2 runs ~2.3x slower than real time on the T4
#: (no native bfloat16), so the T4 is the fallback, not the default.
#: Video needs more than VRAM: Wan 2.2 with its text encoder was OOM-killed on a 16 GB-RAM
#: g5.xlarge in production. So video runs on the L40S (48 GB VRAM: no CPU offload at all) or
#: on 2xlarge sizes (32 GB RAM).
#: Tried in order, spot first, in every configured subnet. The larger sizes at the end carry
#: the same GPU with more CPU and RAM: dearer per hour, but in a capacity shortage (seen in
#: ap-south-1, every smaller size refused in every zone) a dearer machine for a few minutes
#: beats no video.
TYPES = {"voice": ("g6.xlarge", "g4dn.xlarge", "g5.xlarge", "g6.2xlarge"),
         "video": ("g6e.xlarge", "g6.2xlarge", "g5.2xlarge", "g6e.2xlarge", "g6.4xlarge",
                   "g5.4xlarge")}

#: After AWS has no capacity for any of TYPES, later calls fail at once for this long instead of
#: each AI scene of the same video walking the whole list again (minutes per scene).
CAPACITY_COOLDOWN_SECONDS = int(os.getenv("GPU_MEDIA_CAPACITY_COOLDOWN", "600"))
VRAM = {"g4dn": 16, "g6": 24, "g5": 24, "g6e": 48}


def _env(name: str, legacy: str = "", default: str = "") -> str:
    return (os.getenv(name, "") or (os.getenv(legacy, "") if legacy else "")).strip() or default


def auto_launch() -> bool:
    return _env("GPU_MEDIA_AUTO_LAUNCH").lower() in ("1", "true", "yes", "on")


def region() -> str:
    return _env("GPU_MEDIA_REGION", "VOXCPM_REGION", os.getenv("AWS_REGION", "ap-south-1"))


def _state() -> dict:
    row = one("SELECT meta FROM service_state WHERE name = %s", (STATE,))
    return (row or {}).get("meta") or {}


def touch(**extra) -> None:
    q("""INSERT INTO service_state (name, meta, updated_at) VALUES (%s, %s::jsonb, now())
         ON CONFLICT (name) DO UPDATE SET meta = service_state.meta || EXCLUDED.meta,
                                          updated_at = now()""",
      (STATE, json.dumps({"last_used": time.time(), **extra})))


def _fixed_url() -> str:
    """Your own always-on server, if one is set. Anything that is not an http(s) URL is a
    mistake (a browser once autofilled an e-mail address here), not a server: ignored."""
    fixed = _env("GPU_MEDIA_URL", "VOXCPM_URL").rstrip("/")
    return fixed if fixed.startswith(("http://", "https://")) else ""


def url() -> str:
    fixed = _fixed_url()
    if fixed:
        return fixed
    ip = _state().get("ip") if auto_launch() else None
    return f"http://{ip}:{PORT}" if ip else ""


def available() -> tuple[bool, str]:
    if _fixed_url():
        return True, f"GPU server at {url()}"
    if auto_launch():
        return True, "a GPU instance is launched for each batch and deletes itself afterwards"
    return False, ("Not configured: switch on 'Launch a GPU only when needed' in Setup → "
                   "Self-hosted GPU (or set GPU_MEDIA_URL to your own server).")


def headers() -> dict:
    out = {"Content-Type": "application/json"}
    token = _env("GPU_MEDIA_API_KEY", "VOXCPM_API_KEY") or _state().get("token", "")
    if token:
        out["Authorization"] = f"Bearer {token}"
    return out


def healthy(timeout: float = 5) -> bool:
    if not url():
        return False
    try:
        req = urllib.request.Request(f"{url()}/health", headers=headers())
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def sites() -> list[dict]:
    """Where a GPU may be launched, in order: the home region, then the fallback region when
    one is configured. Seen in production: ap-south-1 had no GPU of any size in any zone for
    hours, while us-east-1 had plenty. Each site has its own subnets, security group and
    model-cache bucket (a copy, so a boot never pulls ~80 GB across the world); the fallback
    VPC is peered with the home one, so the worker still reaches the server privately."""
    home = {"region": region(), "subnets": _subnets(),
            "security_group": _env("GPU_MEDIA_SECURITY_GROUP"),
            "bucket": _env("GPU_MEDIA_BUCKET", default=os.getenv("MEDIA_S3_BUCKET", ""))}
    out = [home]
    fallback = _env("GPU_MEDIA_FALLBACK_REGION")
    if fallback and fallback != home["region"]:
        out.append({"region": fallback,
                    "subnets": [x.strip() for x in _env("GPU_MEDIA_FALLBACK_SUBNET_IDS")
                                .split(",") if x.strip()],
                    "security_group": _env("GPU_MEDIA_FALLBACK_SECURITY_GROUP"),
                    "bucket": _env("GPU_MEDIA_FALLBACK_BUCKET")})
    return [site for site in out if site["bucket"] and site["security_group"]] or [home]


def _instance_region() -> str:
    """The region of the instance in the shared state (older states predate regions)."""
    return str(_state().get("region") or region())


def _ec2(where: str | None = None):
    import boto3

    return boto3.client("ec2", region_name=where or _instance_region())


def _s3(where: str | None = None):
    import boto3

    return boto3.client("s3", region_name=where or region())


def cache_uri(bucket: str | None = None) -> str:
    bucket = bucket or _env("GPU_MEDIA_BUCKET", default=os.getenv("MEDIA_S3_BUCKET", ""))
    return f"s3://{bucket}/gpu-media" if bucket else ""


def _instance_state(instance_id: str) -> str:
    try:
        res = _ec2().describe_instances(InstanceIds=[instance_id])["Reservations"]
        return res[0]["Instances"][0]["State"]["Name"] if res else "gone"
    except Exception:  # noqa: BLE001
        return "gone"


def _ami(where: str | None = None) -> str:
    configured = _env("GPU_MEDIA_AMI")
    if configured and (where or region()) == region():
        return configured  # an AMI id is per region: a configured one is the home region's
    images = _ec2(where or region()).describe_images(Owners=["amazon"], Filters=[
        {"Name": "name",
         "Values": ["Deep Learning OSS Nvidia Driver AMI GPU PyTorch 2.* (Ubuntu 22.04)*"]},
        {"Name": "architecture", "Values": ["x86_64"]}, {"Name": "state", "Values": ["available"]},
    ])["Images"]
    if not images:
        raise RuntimeError("No AWS Deep Learning GPU AMI found in this region.")
    return sorted(images, key=lambda i: i["CreationDate"])[-1]["ImageId"]


def boot_script(token: str, *, music: bool, cache: str | None = None,
                where: str | None = None) -> str:
    """What the instance runs at boot. Public on purpose: nothing secret but the token, which
    the instance metadata service only serves to the instance itself (IMDSv2)."""
    cache = cache or cache_uri()
    where = where or region()
    idle = _env("GPU_MEDIA_IDLE_MINUTES", "VOXCPM_IDLE_MINUTES", "3")
    hours = _env("GPU_MEDIA_MAX_HOURS", default="3")
    ace = """
if [ ! -d /opt/ace-step ]; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
  git clone --depth 1 https://github.com/ACE-Step/ACE-Step-1.5.git /opt/ace-step
  (cd /opt/ace-step && uv sync)
fi""" if music else ""
    hf_token = _env("HF_TOKEN")
    hf = f"HF_TOKEN={hf_token}" if hf_token else ""
    return f"""#!/bin/bash
exec > /var/log/gpu-media-boot.log 2>&1
set -x
# Hard stop whatever happens: the instance terminates on power-off.
shutdown -h +{int(float(hours) * 60)}
C={cache}
export AWS_DEFAULT_REGION={where}
mkdir -p /data/hf /srv/gpu /srv/pipcache
aws s3 cp $C/server.py /srv/gpu/server.py
aws s3 cp $C/narrator.wav /data/narrator.wav || true
aws s3 sync $C/narrators /data/narrators --only-show-errors || true
aws s3 sync $C/pipcache /srv/pipcache --only-show-errors || true
source /opt/pytorch/bin/activate || true
export PIP_CACHE_DIR=/srv/pipcache
pip install voxcpm "diffusers>=0.35" "transformers>=4.51,<4.58" accelerate sentencepiece \\
  ftfy imageio imageio-ffmpeg soundfile pillow "fastapi>=0.110" "uvicorn[standard]>=0.29"
(aws s3 sync /srv/pipcache $C/pipcache --only-show-errors &)
aws s3 sync $C/hf /data/hf --only-show-errors || true{ace}
cd /srv/gpu
set +x   # the next line carries the token; keep it out of the boot log (copied to S3)
export HF_HOME=/data/hf GPU_MEDIA_DATA=/data GPU_MEDIA_API_KEY={token} {hf} \\
  GPU_MEDIA_CACHE_URI=$C GPU_MEDIA_IDLE_MINUTES={idle} GPU_MEDIA_MAX_HOURS={hours} \\
  VOXCPM_VOICE_PROMPT="{_env('VOXCPM_VOICE_PROMPT', default='A calm, confident, clear male narrator with a neutral Indian accent').replace('"', '')}"
nohup python -m uvicorn server:app --host 0.0.0.0 --port {PORT} > /var/log/gpu-media.log 2>&1 &
"""


def _types(need: str) -> tuple[str, ...]:
    configured = _env("GPU_MEDIA_INSTANCE_TYPES")
    if configured:
        return tuple(t.strip() for t in configured.split(",") if t.strip())
    return TYPES["video" if need in ("video", "image", "music") else "voice"]


def _subnets() -> list[str]:
    return [s.strip() for s in _env("GPU_MEDIA_SUBNET_IDS").split(",") if s.strip()]


def launch(need: str = "voice") -> dict:
    """Start one GPU instance for `need`: in each site in turn (home region, then fallback),
    spot first, then on-demand, across that site's subnets."""
    if not cache_uri():
        raise RuntimeError("Set MEDIA_S3_BUCKET (or GPU_MEDIA_BUCKET) for the model cache.")
    token = secrets.token_urlsafe(32)
    music = _env("VIDEO_AI_MUSIC").lower() in ("1", "true", "yes", "on")
    markets = ("spot", "on-demand") if _env("GPU_MEDIA_SPOT", default="true").lower() != "false" \
        else ("on-demand",)
    errors: list[str] = []
    for site in sites():
        where, cache = site["region"], cache_uri(site["bucket"])
        try:
            bucket, prefix = cache[5:].split("/", 1)
            _s3(where).upload_file(str(SERVER_FILE), bucket, f"{prefix}/server.py")
            ec2 = _ec2(where)
            image = _ami(where)
            root = ec2.describe_images(ImageIds=[image])["Images"][0]["BlockDeviceMappings"][0]
        except Exception as exc:  # noqa: BLE001 - a broken site must not hide the next one
            errors.append(f"{where}: {str(exc)[:160]}")
            continue
        size = int(root.get("Ebs", {}).get("VolumeSize", 100)) + 80
        base = dict(
            ImageId=image, MinCount=1, MaxCount=1,
            SecurityGroupIds=[site["security_group"]],
            IamInstanceProfile={"Name": _env("GPU_MEDIA_INSTANCE_PROFILE", default=TAG)},
            InstanceInitiatedShutdownBehavior="terminate",
            MetadataOptions={"HttpTokens": "required"},
            BlockDeviceMappings=[{"DeviceName": root["DeviceName"],
                                  "Ebs": {"VolumeSize": size, "VolumeType": "gp3",
                                          # Faster first reads of the AMI's PyTorch and the
                                          # restored models; billed per second, so pennies.
                                          "Iops": 6000, "Throughput": 500,
                                          "DeleteOnTermination": True}}],
            UserData=boot_script(token, music=music, cache=cache, where=where),
            TagSpecifications=[{"ResourceType": "instance",
                                "Tags": [{"Key": "Project", "Value": TAG},
                                         {"Key": "Name", "Value": f"{TAG}-{need}"}]}])
        unsupported: set[tuple[str, str]] = set()
        for market in markets:
            for itype in _types(need):
                for subnet in site["subnets"] or [None]:
                    if (itype, subnet) in unsupported:
                        continue  # this zone does not offer the type: no point asking twice
                    params = {**base, "InstanceType": itype}
                    if subnet:
                        params["SubnetId"] = subnet
                    if market == "spot":
                        params["InstanceMarketOptions"] = {
                            "MarketType": "spot",
                            "SpotOptions": {"SpotInstanceType": "one-time",
                                            "InstanceInterruptionBehavior": "terminate"}}
                    try:
                        inst = ec2.run_instances(**params)["Instances"][0]
                    except Exception as exc:  # noqa: BLE001 - try the next option
                        text = str(exc)
                        if "Unsupported" in text:
                            unsupported.add((itype, subnet))
                        errors.append(f"{where} {market} {itype}: {text[:120]}")
                        continue
                    info = {"instance_id": inst["InstanceId"], "type": itype, "market": market,
                            "ip": inst.get("PrivateIpAddress"), "token": token, "need": need,
                            "region": where, "launched_at": time.time()}
                    touch(**info, capacity_failed_at=0)
                    log.info("gpu-media: launched %s %s in %s (%s)", market, itype, where,
                             inst["InstanceId"])
                    return info
    if any("InsufficientInstanceCapacity" in e or "MaxSpotInstanceCountExceeded" in e
           or "VcpuLimitExceeded" in e for e in errors):
        touch(capacity_failed_at=time.time())
    raise RuntimeError("Could not launch a GPU instance: " + "; ".join(errors[-6:]))


def capacity_wait() -> int:
    """Seconds left in the cool-down after AWS had no GPU capacity; 0 when launching may run."""
    failed = float(_state().get("capacity_failed_at") or 0)
    return max(0, int(failed + CAPACITY_COOLDOWN_SECONDS - time.time()))


def _fits(state: dict, need: str) -> bool:
    return need == "voice" or str(state.get("type") or "") in TYPES["video"]


def ensure_running(need: str = "voice", wait_seconds: int | None = None) -> None:
    """A server that can do `need` is answering, launching one if allowed and necessary."""
    if healthy() and (not auto_launch() or _fits(_state(), need) or _fixed_url()):
        touch()
        return
    if not auto_launch():
        raise RuntimeError(f"GPU media server at {url() or '(not set)'} is not answering.")
    from .db import tone, tx

    with tx() as c:  # one launcher at a time across workers
        tone(c, "SELECT pg_advisory_xact_lock(hashtext('gpu_media_launch')) AS ok")
        state = _state()
        alive = state.get("instance_id") and _instance_state(state["instance_id"]) in (
            "pending", "running")
        if alive and not _fits(state, need):
            _ec2().terminate_instances(InstanceIds=[state["instance_id"]])
            alive = False
        if not alive:
            wait = capacity_wait()
            if wait:
                raise RuntimeError(
                    f"AWS had no GPU capacity in this region a moment ago; not retrying for "
                    f"{wait // 60 + 1} min. The scene uses its motion-graphics fallback.")
            launch(need)
    wait_seconds = wait_seconds or int(_env("GPU_MEDIA_BOOT_SECONDS", default="1500"))
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if healthy():
            touch()
            return
        state = _state()
        if state.get("instance_id") and _instance_state(state["instance_id"]) in (
                "shutting-down", "terminated", "gone"):
            raise RuntimeError("The GPU instance stopped while booting (spot reclaimed?).")
        time.sleep(15)
    raise RuntimeError(f"GPU media server did not come up within {wait_seconds}s.")


def post(path: str, body: dict, destination: Path, *, timeout: int = 1800,
         need: str = "voice") -> dict:
    """POST to the server, write the binary answer to `destination`. Returns timing."""
    ensure_running(need)
    req = urllib.request.Request(f"{url()}{path}", data=json.dumps(body).encode(),
                                 headers=headers(), method="POST")
    started = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        destination.write_bytes(resp.read())
    seconds = round(time.monotonic() - started, 2)
    touch(last_call=path, last_call_seconds=seconds)
    if destination.stat().st_size < 1000:
        raise RuntimeError(f"GPU media server returned no media for {path}.")
    return {"gpu_seconds": seconds}


def generate_video(prompt: str, destination: Path, *, size: tuple[int, int],
                   seconds: float, image: Path | None = None) -> dict:
    """Wan 2.2: text-to-video, or image-to-video from `image` (sharper, on-brand framing)."""
    import base64

    portrait = size[1] > size[0]
    body = {"prompt": prompt, "width": 704 if portrait else 1280,
            "height": 1280 if portrait else 704,
            "num_frames": min(121, max(49, int(min(seconds, 5.0) * 24) // 4 * 4 + 1)),
            "steps": int(_env("GPU_MEDIA_VIDEO_STEPS", default="30")),
            "negative_prompt": _env(
                "GPU_MEDIA_NEGATIVE_PROMPT",
                default="text, watermark, logo, subtitles, faces, people, blurry, distorted, "
                        "low quality, jpeg artifacts, flicker")}
    if image is not None:
        body["image_b64"] = base64.b64encode(Path(image).read_bytes()).decode()
    return post("/v1/video/generations", body, destination, need="video")


def generate_image(prompt: str, destination: Path, *, size: tuple[int, int]) -> dict:
    """FLUX.1-schnell still (also the keyframe for image-to-video)."""
    w, h = (768, 1344) if size[1] > size[0] else (1344, 768)
    return post("/v1/images/generations", {"prompt": prompt, "width": w, "height": h},
                destination, timeout=900, need="image")


def generate_music(prompt: str, destination: Path, *, seconds: float) -> dict:
    """ACE-Step 1.5 instrumental bed."""
    return post("/v1/music/generations", {"prompt": prompt, "duration": seconds},
                destination, timeout=2400, need="music")


def sweep_idle() -> None:
    """Backstop to the server's own idle power-off: terminate an instance that has had no
    call for twice the idle time (a crashed server cannot power itself off)."""
    if not auto_launch() and not _env("GPU_MEDIA_INSTANCE_ID", "VOXCPM_INSTANCE_ID"):
        return
    state = _state()
    instance = state.get("instance_id") or _env("GPU_MEDIA_INSTANCE_ID", "VOXCPM_INSTANCE_ID")
    if not instance:
        return
    idle = float(_env("GPU_MEDIA_IDLE_MINUTES", "VOXCPM_IDLE_MINUTES", "3")) * 60
    last = float(state.get("last_used") or 0)
    boot = float(_env("GPU_MEDIA_BOOT_SECONDS", default="1500"))
    if time.time() - last < max(idle * 2, 600) or \
            time.time() - float(state.get("launched_at") or 0) < boot:
        return
    try:
        if _instance_state(instance) in ("pending", "running", "stopped"):
            log.info("gpu-media: idle backstop, terminating %s", instance)
            _ec2().terminate_instances(InstanceIds=[instance])
            touch(terminated_at=time.time())
    except Exception:  # noqa: BLE001 - a sweep must not break the tick
        log.exception("gpu-media: idle sweep failed")
