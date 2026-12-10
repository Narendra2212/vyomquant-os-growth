"""Self-hosted GPU media server for Growth OS (runs ONLY on the temporary GPU instance).

Not imported by the application. `gpumedia.launch()` uploads this file to S3 and starts a
spot (else on-demand) GPU instance whose boot script runs it. The instance deletes itself
when the work is done: after GPU_MEDIA_IDLE_MINUTES without a request it copies any newly
downloaded model files to S3 and powers off (shutdown behaviour = terminate). A hard limit
(GPU_MEDIA_MAX_HOURS) powers it off regardless.

    POST /v1/audio/speech         {"input"}                               -> wav  VoxCPM2
    POST /v1/video/generations    {"prompt","width","height","num_frames",
                                   "steps","negative_prompt","image_b64"?} -> mp4  Wan2.2-TI2V-5B
    POST /v1/images/generations   {"prompt","width","height"}             -> png  FLUX.1-schnell
    POST /v1/music/generations    {"prompt","duration"}                   -> wav  ACE-Step 1.5
    GET  /health

One model in memory at a time, one request at a time (a lock). ACE-Step 1.5 pins its own
torch, so it runs as its own process (its REST API on localhost:8001), started only for a
music request and stopped before another model loads.
"""
import base64
import gc
import io
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

TOKEN = os.getenv("GPU_MEDIA_API_KEY", "")
DATA = Path(os.getenv("GPU_MEDIA_DATA", "/data"))
CACHE_URI = os.getenv("GPU_MEDIA_CACHE_URI", "")          # s3://bucket/gpu-media
IDLE_MINUTES = float(os.getenv("GPU_MEDIA_IDLE_MINUTES", "3"))
MAX_HOURS = float(os.getenv("GPU_MEDIA_MAX_HOURS", "3"))
VOICE_MODEL = os.getenv("VOXCPM_MODEL", "openbmb/VoxCPM2")
VIDEO_MODEL = os.getenv("WAN_MODEL", "Wan-AI/Wan2.2-TI2V-5B-Diffusers")
IMAGE_MODEL = os.getenv("FLUX_MODEL", "black-forest-labs/FLUX.1-schnell")
ACESTEP_DIR = Path(os.getenv("ACESTEP_DIR", "/opt/ace-step"))
REFERENCE = DATA / "narrator.wav"
VOICE_PROMPT = os.getenv("VOXCPM_VOICE_PROMPT",
                         "A calm, confident, clear male narrator with a neutral Indian accent")
SEED = int(os.getenv("GPU_MEDIA_SEED", "42"))

app = FastAPI()
_lock = threading.Lock()
_loaded: dict = {"name": None, "model": None}
_state = {"last": time.time(), "busy": 0, "started": time.time(), "music": None}


def _vram_gb() -> float:
    return torch.cuda.get_device_properties(0).total_memory / 1e9 if torch.cuda.is_available() else 0


def _offload() -> bool:
    return _vram_gb() < 40


def _sync_up(path: Path, sub: str) -> None:
    """Copy newly downloaded models to the S3 cache so the next launch skips the internet."""
    if CACHE_URI and path.exists():
        subprocess.run(["aws", "s3", "sync", str(path), f"{CACHE_URI}/{sub}", "--only-show-errors"],
                       timeout=3600)


def _stop_music() -> None:
    proc = _state.get("music")
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(60)
        except Exception:  # noqa: BLE001
            proc.kill()
    _state["music"] = None


def _use(name: str):
    if _loaded["name"] == name:
        return _loaded["model"]
    _loaded.update(name=None, model=None)
    _stop_music()
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    if name == "voice":
        from voxcpm import VoxCPM

        # optimize=False: torch.compile warm-up costs minutes on every boot of a short-lived
        # instance (and stalls on T4), and saves little on a few minutes of narration.
        model = VoxCPM.from_pretrained(VOICE_MODEL, load_denoiser=False,
                                       optimize=os.getenv("VOXCPM_COMPILE", "") == "1")
    elif name in ("video", "video_i2v"):
        from diffusers import AutoencoderKLWan, WanImageToVideoPipeline, WanPipeline

        vae = AutoencoderKLWan.from_pretrained(VIDEO_MODEL, subfolder="vae",
                                               torch_dtype=torch.float32)
        cls = WanImageToVideoPipeline if name == "video_i2v" else WanPipeline
        model = cls.from_pretrained(VIDEO_MODEL, vae=vae, torch_dtype=torch.bfloat16)
        # Measured on an L40S (44 GB usable): with everything resident, decoding 121 frames at
        # 1280x704 ran out of memory by 2.6 GB. Model offload keeps only the active part on the
        # GPU (the 11 GB text encoder leaves after encoding), and VAE tiling decodes the frames
        # in tiles, so a 5 s 720p shot fits a 24 GB or a 48 GB card alike.
        model.enable_model_cpu_offload()
        if hasattr(model.vae, "enable_tiling"):
            model.vae.enable_tiling()
    elif name == "image":
        from diffusers import FluxPipeline

        model = FluxPipeline.from_pretrained(IMAGE_MODEL, torch_dtype=torch.bfloat16)
        model.enable_model_cpu_offload() if _offload() else model.to("cuda")
    elif name == "music":
        model = _start_music()
    else:
        raise HTTPException(400, f"unknown model {name}")
    _loaded.update(name=name, model=model)
    return model


def _auth(authorization: str) -> None:
    if not TOKEN or authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "bad token")


class _Busy:
    def __enter__(self):
        _state["busy"] += 1
        _state["served"] = True
        _state["last"] = time.time()

    def __exit__(self, *exc):
        _state["busy"] -= 1
        _state["last"] = time.time()


#: Before the first request the idle clock does not run: the worker may still be waiting for
#: /health while this instance boots and installs. After that, IDLE_MINUTES applies.
FIRST_REQUEST_GRACE = float(os.getenv("GPU_MEDIA_FIRST_REQUEST_MINUTES", "20")) * 60


def _watchdog() -> None:
    """Delete the machine when the work is done: idle -> sync cache and logs -> power off."""
    while True:
        time.sleep(20)
        idle = time.time() - _state["last"]
        age = time.time() - _state["started"]
        waiting_for_first = not _state.get("served") and age < FIRST_REQUEST_GRACE
        if (_state["busy"] == 0 and idle > IDLE_MINUTES * 60 and not waiting_for_first) \
                or age > MAX_HOURS * 3600:
            try:
                _sync_up(DATA / "hf", "hf")
                if CACHE_URI:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    for log in ("/var/log/gpu-media-boot.log", "/var/log/gpu-media.log"):
                        subprocess.run(["aws", "s3", "cp", log,
                                        f"{CACHE_URI}/logs/{stamp}-{Path(log).name}",
                                        "--only-show-errors"], timeout=120)
            finally:
                subprocess.run(["shutdown", "-h", "now"])
            return


@app.on_event("startup")
def _start():
    if not TOKEN:
        raise RuntimeError("Set GPU_MEDIA_API_KEY.")
    threading.Thread(target=_watchdog, daemon=True).start()


@app.get("/health")
def health():
    return {"ok": True, "loaded": _loaded["name"], "vram_gb": round(_vram_gb(), 1),
            "idle_s": round(time.time() - _state["last"])}


# ---------------------------------------------------------------- voice (VoxCPM2)

class Speech(BaseModel):
    input: str
    model: str | None = None
    voice: str | None = None
    response_format: str = "wav"


def _voice(model, **kwargs):
    """model.generate with only the options this voxcpm version accepts (its README shows
    `seed`, the published package rejects it), seeded through torch for a stable voice."""
    import inspect

    torch.manual_seed(SEED)
    target = getattr(model, "_generate", model.generate)
    params = inspect.signature(target).parameters
    if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
        kwargs = {k: v for k, v in kwargs.items() if k in params}
    return model.generate(**kwargs)


def _reference(model, voice: str, design: str) -> Path:
    """This narrator's pinned clip: designed once from its description, saved to S3, and
    cloned for every later line, so the voice is identical across scenes and videos."""
    voice = re.sub(r"[^a-z0-9_-]", "", (voice or "narrator").lower())[:40] or "narrator"
    ref = DATA / "narrators" / f"{voice}.wav"
    if ref.is_file():
        return ref
    legacy = DATA / "narrator.wav"
    if voice == "narrator" and legacy.is_file():
        return legacy
    ref.parent.mkdir(parents=True, exist_ok=True)
    wav = _voice(model, text=f"({design or VOICE_PROMPT})Welcome. In this video we walk "
                             f"through one idea, step by step, and keep it practical.",
                 cfg_value=2.0, inference_timesteps=10)
    sf.write(ref, wav, model.tts_model.sample_rate)
    if CACHE_URI:
        subprocess.run(["aws", "s3", "cp", str(ref), f"{CACHE_URI}/narrators/{ref.name}",
                        "--only-show-errors"], timeout=300)
    return ref


@app.post("/v1/audio/speech")
def speech(body: Speech, authorization: str = Header(default="")):
    _auth(authorization)
    found = re.match(r"^\(([^)]{0,300})\)", body.input.strip())
    design = found.group(1).strip() if found else ""
    text = re.sub(r"^\([^)]{0,300}\)", "", body.input.strip()).strip()
    if not text or len(text) > 5000:
        raise HTTPException(400, "input must be 1-5000 characters")
    with _lock, _Busy():
        model = _use("voice")
        wav = _voice(model, text=text,
                     reference_wav_path=str(_reference(model, body.voice or "", design)),
                     cfg_value=2.0, inference_timesteps=10)
        buf = io.BytesIO()
        sf.write(buf, np.asarray(wav), model.tts_model.sample_rate, format="WAV")
    return Response(buf.getvalue(), media_type="audio/wav")


# ---------------------------------------------------------------- video (Wan 2.2)

class VideoRequest(BaseModel):
    prompt: str
    width: int = 1280
    height: int = 704
    num_frames: int = 121
    steps: int = 30
    guidance: float = 5.0
    negative_prompt: str = ""
    image_b64: str | None = None


@app.post("/v1/video/generations")
def video(body: VideoRequest, authorization: str = Header(default="")):
    _auth(authorization)
    if (body.width, body.height) not in ((1280, 704), (704, 1280)):
        raise HTTPException(400, "Wan2.2-TI2V-5B renders 1280x704 or 704x1280")
    frames = max(17, min(121, body.num_frames)) // 4 * 4 + 1
    from diffusers.utils import export_to_video

    with _lock, _Busy():
        args = dict(prompt=body.prompt[:1000], negative_prompt=body.negative_prompt[:500],
                    height=body.height, width=body.width, num_frames=frames,
                    guidance_scale=body.guidance,
                    num_inference_steps=max(10, min(50, body.steps)),
                    generator=torch.Generator("cpu").manual_seed(SEED))
        if body.image_b64:
            from PIL import Image

            pipe = _use("video_i2v")
            img = Image.open(io.BytesIO(base64.b64decode(body.image_b64))).convert("RGB")
            args["image"] = img.resize((body.width, body.height))
        else:
            pipe = _use("video")
        frames_out = pipe(**args).frames[0]
        with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
            export_to_video(frames_out, tmp.name, fps=24)
            data = Path(tmp.name).read_bytes()
    return Response(data, media_type="video/mp4")


# ---------------------------------------------------------------- images (FLUX.1-schnell)

class ImageRequest(BaseModel):
    prompt: str
    width: int = 1344
    height: int = 768


@app.post("/v1/images/generations")
def image(body: ImageRequest, authorization: str = Header(default="")):
    _auth(authorization)
    with _lock, _Busy():
        pipe = _use("image")
        out = pipe(body.prompt[:1000], width=body.width // 16 * 16,
                   height=body.height // 16 * 16, num_inference_steps=4, guidance_scale=0.0,
                   generator=torch.Generator("cpu").manual_seed(SEED)).images[0]
        buf = io.BytesIO()
        out.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png")


# ---------------------------------------------------------------- music (ACE-Step 1.5)

ACE_URL = "http://127.0.0.1:8001"
#: ACE-Step treats ACESTEP_API_KEY="" as a key that must be sent (its check is `is None`), so an
#: empty value made every call 401. A random per-boot key, sent on every call, is both correct
#: and keeps the local port closed to anything else on the box.
ACE_KEY = secrets.token_urlsafe(24)


def _start_music():
    """ACE-Step's own REST server, in its own environment (it pins its own torch)."""
    if not (ACESTEP_DIR / "pyproject.toml").is_file():
        raise HTTPException(503, "ACE-Step 1.5 is not installed on this instance")
    env = {**os.environ, "ACESTEP_API_HOST": "127.0.0.1", "ACESTEP_API_PORT": "8001",
           "ACESTEP_API_KEY": ACE_KEY, "HF_HOME": str(DATA / "hf")}
    proc = subprocess.Popen(["uv", "run", "acestep-api"], cwd=ACESTEP_DIR, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _state["music"] = proc
    deadline = time.time() + 900
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{ACE_URL}/health", timeout=5):
                return proc
        except Exception:  # noqa: BLE001
            if proc.poll() is not None:
                raise HTTPException(503, "ACE-Step failed to start")
            time.sleep(5)
    raise HTTPException(503, "ACE-Step did not start in time")


def _ace(path: str, body: dict) -> dict:
    req = urllib.request.Request(f"{ACE_URL}{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {ACE_KEY}"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())


class MusicRequest(BaseModel):
    prompt: str
    duration: float = 60


@app.post("/v1/music/generations")
def music(body: MusicRequest, authorization: str = Header(default="")):
    _auth(authorization)
    with _lock, _Busy():
        _use("music")
        task = _ace("/release_task", {
            "prompt": body.prompt[:500], "lyrics": "[Instrumental]",
            "audio_duration": max(10, min(600, body.duration)), "inference_steps": 8,
            "batch_size": 1, "audio_format": "wav", "seed": SEED, "use_random_seed": False})
        task_id = (task.get("data") or task).get("task_id")
        deadline = time.time() + 1200
        while time.time() < deadline:
            res = _ace("/query_result", {"task_id_list": [task_id]})
            items = res.get("data") or res.get("results") or []
            item = items[0] if isinstance(items, list) and items else {}
            if item.get("status") == 1:
                found = json.loads(item["result"]) if isinstance(item.get("result"), str) \
                    else item.get("result") or item
                first = found[0] if isinstance(found, list) else found
                url = first.get("file") or first.get("path")
                if url.startswith("/"):
                    url = f"{ACE_URL}{url}"
                audio = urllib.request.Request(
                    url, headers={"Authorization": f"Bearer {ACE_KEY}"})
                with urllib.request.urlopen(audio, timeout=300) as resp:
                    return Response(resp.read(), media_type="audio/wav")
            if item.get("status") == 2:
                raise HTTPException(500, "ACE-Step generation failed")
            time.sleep(3)
    raise HTTPException(504, "music generation timed out")
