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
import os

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
#: `alert` flags what goes wrong on screen (a spike, a losing day); `warn` marks notes and rules.
#: Themes without them use the Signal colours.
THEMES: dict[str, dict] = {
    "signal": {"label": "Signal: ink navy, teal and coral, explainer style (default)",
               "primary": "0x0B111B", "accent": "0x2DD4BF", "text": "0xFFFFFF",
               "alert": "0xFF7A6B", "warn": "0xFBBF24", "font": "Inter"},
    "midnight": {"label": "Midnight: navy and electric blue", "primary": "0x0A1628",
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
DEFAULT_THEME = "signal"

#: The narrator for the voice being made right now (set by the voiceover stage), so providers
#: that only receive (text, file) still speak as the project's chosen narrator.
CURRENT_VOICE: contextvars.ContextVar[str] = contextvars.ContextVar("video_voice",
                                                                     default=DEFAULT_VOICE)


#: How AI footage looks (Phase B): words added to every FLUX keyframe and Wan shot prompt. "auto"
#: lets the storyboard model pick the style that fits the topic, once per video, so every shot
#: in a film shares one look. No style may introduce people or faces (promptguard and the
#: negative prompt keep them out too).
AI_STYLES: dict[str, dict] = {
    "auto": {"label": "Auto: chosen to fit the topic (default)", "prompt": ""},
    "cinematic": {"label": "Cinematic film",
                  "prompt": "cinematic, premium technology aesthetic, dark navy and electric blue "
                            "palette, soft volumetric light, shallow depth of field, high detail"},
    "render3d": {"label": "Soft 3D render",
                 "prompt": "soft 3D render, smooth matte materials, rounded shapes, studio "
                           "lighting, gentle shadows, clean minimal composition, polished "
                           "animation-studio quality, no characters"},
    "isometric": {"label": "Isometric diorama",
                  "prompt": "isometric 3D diorama, tidy miniature world, low-poly shapes, soft "
                            "global illumination, teal and coral accents on a dark navy base, "
                            "tilt-shift depth"},
    "cartoon": {"label": "2D cartoon",
                "prompt": "flat 2D cartoon illustration, bold clean outlines, limited palette, "
                          "smooth hand-drawn animation feel, playful but professional, no "
                          "characters or faces"},
}
DEFAULT_AI_STYLE = "auto"

#: The AI style for the video being rendered now (set by the render stage), like CURRENT_VOICE.
CURRENT_AI_STYLE: contextvars.ContextVar[str] = contextvars.ContextVar("video_ai_style",
                                                                        default="cinematic")


def ai_style_of(artefacts: dict | None) -> str:
    """The project's AI style as stored: a concrete style, or "auto" until the storyboard picks."""
    chosen = (artefacts or {}).get("ai_style")
    return chosen if chosen in AI_STYLES else DEFAULT_AI_STYLE


def ai_style_prompt(style: str | None = None) -> str:
    style = style or CURRENT_AI_STYLE.get()
    if style in ("auto", "cinematic", None, "") or style not in AI_STYLES:
        return os.getenv("VIDEO_AI_STYLE", "").strip() or AI_STYLES["cinematic"]["prompt"]
    return AI_STYLES[style]["prompt"]


def ai_style_options(selected: str = DEFAULT_AI_STYLE) -> str:
    return "".join(f"<option value='{k}'{' selected' if k == selected else ''}>{v['label']}"
                   f"</option>" for k, v in AI_STYLES.items())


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


def _hex(colour: str) -> str:
    raw = (colour or "").lower().replace("0x", "").lstrip("#")
    return "#" + raw if len(raw) == 6 else "#0a1628"


def theme_picker(name: str = "look", selected: str = DEFAULT_THEME) -> str:
    """Radio tiles showing each look's colours and font, for the Create and video pages."""
    tiles = []
    for key, t in THEMES.items():
        bg, acc, fg = _hex(t["primary"]), _hex(t["accent"]), _hex(t["text"])
        label = t["label"].split(":")[0]
        tiles.append(
            f"<label class=lookt><input type=radio name={name} value={key}"
            f"{' checked' if key == selected else ''}>"
            f"<span class=sw style='background:linear-gradient(150deg,{bg} 55%,{acc}55);"
            f"color:{fg};font-family:\"{t['font']}\",Inter,sans-serif'>"
            f"<b>Aa</b><i style='background:{acc}'></i></span>"
            f"<span class=ln>{label}</span></label>")
    return ("<style>.looks{display:flex;gap:10px;flex-wrap:wrap}.lookt{cursor:pointer;"
            "text-align:center;font-size:13px;color:var(--text)}.lookt input{display:none}"
            ".lookt .sw{display:flex;flex-direction:column;justify-content:space-between;"
            "width:92px;height:70px;border-radius:12px;padding:8px 10px;border:2px solid "
            "transparent;box-shadow:0 1px 3px rgba(0,0,0,.15)}.lookt .sw b{font-size:20px;"
            "text-align:left}.lookt .sw i{display:block;width:34px;height:6px;border-radius:4px}"
            ".lookt input:checked+.sw{border-color:var(--accent);box-shadow:var(--ring)}"
            ".lookt .ln{display:block;margin-top:5px}</style>"
            f"<div class=looks>{''.join(tiles)}</div>")
