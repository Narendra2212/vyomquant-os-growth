"""The video engine registry: every open-source repository the video plan named, what it does
here, where it runs, and why the ones that are not used are not used.

The rule from the plan, kept: use the smallest set of engines that does the job well. Each
storyboard scene picks its engine by template (`hyperframes.TEMPLATES[...]["visual"]`), so a
video only touches the engines its scenes need, and the GPU loads one model at a time.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from .common import require_viewer
from .ui import admin_page, esc

router = APIRouter()

#: status: "used" | "available" (switch in Setup) | "not used"
ENGINES: tuple[dict, ...] = (
    # ------------------------------------------------------------ planning
    {"name": "Grok (xAI)", "repo": "", "role": "Script, storyboard and engine choice per scene "
     "(the Production Director): one call per storyboard", "where": "API (the only paid API)",
     "status": "used"},
    # ------------------------------------------------------------ picture
    {"name": "HyperFrames", "repo": "https://github.com/heygen-com/hyperframes",
     "role": "Motion graphics, kinetic type, bar charts, product-screen frames",
     "where": "media worker (CPU)", "status": "used"},
    {"name": "Playwright", "repo": "https://github.com/microsoft/playwright",
     "role": "Headless Chrome for HyperFrames and real product-page captures",
     "where": "media worker (CPU)", "status": "used"},
    {"name": "Wan 2.2 (TI2V-5B)", "repo": "https://github.com/Wan-Video/Wan2.2",
     "role": "AI footage: text- or image-to-video, 720p 24 fps", "where": "on-demand GPU",
     "status": "available"},
    {"name": "FLUX.1-schnell", "repo": "https://github.com/black-forest-labs/flux",
     "role": "Keyframes for AI footage (sharper, on-brand shots)", "where": "on-demand GPU",
     "status": "available"},
    {"name": "Pexels / Pixabay", "repo": "",
     "role": "Free stock footage scenes", "where": "free APIs", "status": "available"},
    {"name": "FFmpeg", "repo": "https://github.com/FFmpeg/FFmpeg",
     "role": "Assembly, burned word captions, branding, loudness mastering, encoding, QC",
     "where": "media worker (CPU)", "status": "used"},
    # ------------------------------------------------------------ sound
    {"name": "VoxCPM2", "repo": "https://github.com/OpenBMB/VoxCPM",
     "role": "Narration with one pinned narrator voice (30 languages incl. Hindi)",
     "where": "on-demand GPU", "status": "available"},
    {"name": "edge-tts", "repo": "https://github.com/rany2/edge-tts",
     "role": "Free narration; default and automatic fallback", "where": "media worker",
     "status": "used"},
    {"name": "ACE-Step 1.5", "repo": "https://github.com/ACE-Step/ACE-Step-1.5",
     "role": "Instrumental background music, cached and reused", "where": "on-demand GPU",
     "status": "available"},
    {"name": "Whisper (faster-whisper)", "repo": "https://github.com/SYSTRAN/faster-whisper",
     "role": "Word-level caption timing from the real audio", "where": "media worker (CPU)",
     "status": "used"},
    # ------------------------------------------------------------ considered, not used
    {"name": "LTX-2.5", "repo": "https://github.com/Lightricks/LTX-2",
     "role": "Video generation", "where": "-", "status": "not used",
     "why": "22B parameters, a 66 GB download, and a licence needing a paid agreement above "
            "US$10M revenue; Wan 2.2 covers the same shots on a 24 GB GPU."},
    {"name": "ComfyUI", "repo": "https://github.com/Comfy-Org/ComfyUI",
     "role": "Workflow orchestration", "where": "-", "status": "not used",
     "why": "Three fixed jobs (voice, image, video) are simpler and faster as direct calls; "
            "ComfyUI would be a second orchestrator to run and secure."},
    {"name": "WhisperX", "repo": "https://github.com/m-bain/whisperX",
     "role": "Word alignment", "where": "-", "status": "not used",
     "why": "faster-whisper word timestamps aligned to the known script already give exact "
            "words and sub-second timing on the CPU worker."},
    {"name": "Motion Canvas / Manim / Remotion", "repo": "https://github.com/ManimCommunity/manim",
     "role": "Programmatic animation", "where": "-", "status": "not used",
     "why": "HyperFrames renders the same templates and charts; a second renderer doubles "
            "maintenance. Remotion also needs a company licence for SaaS use."},
    {"name": "Blender", "repo": "https://github.com/blender/blender", "role": "3D",
     "where": "-", "status": "not used",
     "why": "No 3D scenes in the product's videos yet; heavy to host."},
    {"name": "MuseTalk / SadTalker / LivePortrait / Wan-Animate",
     "repo": "https://github.com/TMElyralab/MuseTalk", "role": "Presenters and lip-sync",
     "where": "-", "status": "not used",
     "why": "The videos are faceless by choice; these add value only with a presenter."},
    {"name": "Demucs / DeepFilterNet / Auto-Editor / pyannote", "repo":
     "https://github.com/facebookresearch/demucs", "role": "Cleaning recorded audio",
     "where": "-", "status": "not used",
     "why": "Narration is synthesised clean; nothing recorded needs separating or denoising."},
    {"name": "VideoLingo / pyVideoTrans", "repo": "https://github.com/Huanshere/VideoLingo",
     "role": "Dubbing", "where": "-", "status": "not used",
     "why": "A Hindi version is made directly: a Hindi script voiced by VoxCPM2 or edge-tts."},
    {"name": "ViMax / OpenMontage", "repo": "https://github.com/HKUDS/ViMax",
     "role": "Agentic film pipelines", "where": "-", "status": "not used",
     "why": "Their planning role is the Grok storyboard here, which is compliance-checked."},
    {"name": "OBS Studio", "repo": "https://github.com/obsproject/obs-studio",
     "role": "Screen recording", "where": "your computer", "status": "available",
     "why": "Upload recordings at Clips & design; headless product captures need no OBS."},
)


@router.get("/admin/video/engines", response_class=HTMLResponse)
def engines_page(user=Depends(require_viewer)):
    from . import gpumedia

    _ok, gpu_why = gpumedia.available()
    def repo(e):
        return f"<br><a class=muted href='{esc(e['repo'])}'>repo</a>" if e["repo"] else ""

    rows = "".join(
        f"<tr><td><b>{esc(e['name'])}</b>{repo(e)}</td><td>{esc(e['role'])}</td>"
        f"<td class=muted>{esc(e['where'])}</td><td>{esc(e['status'])}</td>"
        f"<td class=muted>{esc(e.get('why', ''))}</td></tr>" for e in ENGINES)
    body = f"""<div class=card><h3>Video engines</h3>
<p class=muted>Each scene uses only the engine its picture type needs. Everything runs on your
AWS account except Grok. GPU engines run on an instance launched for a batch of work that
deletes itself afterwards: <b>{esc(gpu_why)}</b>.</p>
<table><tr><th>Engine</th><th>Job</th><th>Runs on</th><th>Status</th><th>Notes</th></tr>
{rows}</table></div>"""
    return HTMLResponse(admin_page("Video engines", body, active="video"))
