"""VoxCPM2 narration from the self-hosted GPU media server, with edge-tts as the fallback.

The server, its on-demand start/stop and its settings live in `gpumedia` (one GPU box serves
voice, video and images). Select this voice with VIDEO_VOICE_PROVIDER=voxcpm. If the server
cannot be reached the storyboard engine falls back to edge-tts (VIDEO_VOICE_FALLBACK) and the
video page names the provider that actually spoke each scene.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from . import gpumedia, video


def available() -> tuple[bool, str]:
    return gpumedia.available()


def synthesise(text: str, destination: Path, *, voice: str, rate: str) -> Path:
    """One scene to an MP3. `voice`/`rate` are edge-tts vocabulary and ignored: the narrator is
    pinned on the server so every scene of every video has the same voice."""
    from . import looks

    narrator = looks.CURRENT_VOICE.get()
    preset = looks.VOICES.get(narrator, looks.VOICES[looks.DEFAULT_VOICE])
    prompt = preset["design"]
    if narrator == looks.DEFAULT_VOICE and os.getenv("VOXCPM_VOICE_PROMPT", "").strip():
        prompt = os.getenv("VOXCPM_VOICE_PROMPT", "").strip()   # Setup override for Arjun
    body = {"model": os.getenv("VOXCPM_MODEL", "openbmb/VoxCPM2"),
            "input": f"({prompt}){text}", "voice": narrator, "response_format": "wav"}
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "voice.wav"
        gpumedia.post("/v1/audio/speech", body, wav,
                      timeout=int(os.getenv("VOXCPM_TIMEOUT", "600")))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-ar", "48000", "-b:a",
                        "192k", str(destination)], check=True, timeout=300)
    return destination


def sweep_idle() -> None:  # kept for the sweep list; the work is gpumedia's
    gpumedia.sweep_idle()


video.register_voice_provider(video.VoiceProvider(
    name="voxcpm", available=available, synthesise=synthesise,
    voice_env="VOXCPM_VOICE_PROMPT", rate_env="VOXCPM_VOICE"))
