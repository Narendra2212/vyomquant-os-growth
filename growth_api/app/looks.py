"""Voices and visual themes a video can be made in: the variety layer of the storyboard engine.

A project picks one narrator and one theme (`artefacts.voice`, `artefacts.theme`); every scene
of that video uses them, so a video is consistent and different videos can look and sound
different. Both are part of the cache keys, so switching one re-voices or re-renders exactly
what it changes.

VOICES. Each narrator is a VoxCPM2 voice *design* (a description). The GPU server designs it
once, saves the clip to S3, and clones that clip for every later line, so "Priya" sounds like
Priya in every scene of every video. Each also names the closest free edge-tts voice, used
when the GPU is off or unreachable.
"""
from __future__ import annotations

import contextvars

VOICES: dict[str, dict] = {
    "arjun": {"label": "Arjun: calm, confident Indian English male (default)",
              "design": "A calm, confident, clear adult male narrator with a neutral Indian "
                        "English accent, warm and trustworthy, measured pace",
              "edge": "en-IN-PrabhatNeural"},
    "priya": {"label": "Priya: warm, clear Indian English female",
              "design": "A warm, articulate adult female narrator with a soft Indian English "
                        "accent, friendly and professional, steady pace",
              "edge": "en-IN-NeerjaNeural"},
    "dev": {"label": "Dev: energetic, upbeat young male (Shorts and Reels)",
            "design": "An energetic, upbeat young male presenter with an Indian English accent, "
                      "lively and engaging, slightly fast pace",
            "edge": "en-IN-PrabhatNeural"},
    "maya": {"label": "Maya: crisp, international female (explainers)",
             "design": "A crisp, polished adult female narrator with a neutral international "
                       "English accent, precise and calm, documentary style",
             "edge": "en-US-JennyNeural"},
    "kabir": {"label": "Kabir: Hindi narrator, deep and calm",
              "design": "A deep, calm adult male Hindi narrator, clear pronunciation, "
                        "reassuring and serious, measured pace",
              "edge": "hi-IN-MadhurNeural"},
}
DEFAULT_VOICE = "arjun"

#: Colours are 0xRRGGBB like the brand kit; `font` must be one HyperFrames bundles.
THEMES: dict[str, dict] = {
    "midnight": {"label": "Midnight: navy and electric blue (default)", "primary": "0x0A1628",
                 "accent": "0x1E6FD9", "text": "0xFFFFFF", "font": "Inter"},
    "aurora": {"label": "Aurora: deep violet with teal", "primary": "0x140B2E",
               "accent": "0x19C3B0", "text": "0xF4F1FF", "font": "Outfit"},
    "clean": {"label": "Clean: light and minimal", "primary": "0xF5F7FB",
              "accent": "0x2459E0", "text": "0x0F172A", "font": "Inter"},
    "terminal": {"label": "Terminal: black and green, monospaced", "primary": "0x05090A",
                 "accent": "0x22C55E", "text": "0xE6FFEE", "font": "JetBrains Mono"},
    "sunset": {"label": "Sunset: charcoal with warm orange", "primary": "0x17120F",
               "accent": "0xF97316", "text": "0xFFF7ED", "font": "Montserrat"},
}
DEFAULT_THEME = "midnight"

#: The narrator for the voice being made right now (set by the voiceover stage), so providers
#: that only receive (text, file) still speak as the project's chosen narrator.
CURRENT_VOICE: contextvars.ContextVar[str] = contextvars.ContextVar("video_voice",
                                                                     default=DEFAULT_VOICE)


def voice_of(artefacts: dict | None) -> str:
    chosen = (artefacts or {}).get("voice")
    return chosen if chosen in VOICES else DEFAULT_VOICE


def theme_of(artefacts: dict | None) -> str:
    chosen = (artefacts or {}).get("theme")
    return chosen if chosen in THEMES else DEFAULT_THEME


def voice_options(selected: str = DEFAULT_VOICE) -> str:
    return "".join(f"<option value='{k}'{' selected' if k == selected else ''}>{v['label']}"
                   f"</option>" for k, v in VOICES.items())


def theme_options(selected: str = DEFAULT_THEME) -> str:
    return "".join(f"<option value='{k}'{' selected' if k == selected else ''}>{v['label']}"
                   f"</option>" for k, v in THEMES.items())
