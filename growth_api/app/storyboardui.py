"""The storyboard editor on a video project page: every scene, editable, with its cost.

The flow a person sees:

    1. Write the script        (Grok writes it, or paste your own)
    2. Storyboard              (one Grok call splits it into scenes and designs each one)
       -> edit any scene: what is said, the template, the words on screen; reorder, add,
          delete, restore an earlier version. Every save is compliance-checked.
    3. Make video              (only scenes that changed are voiced and rendered again)
    4. Watch and approve       (the existing Review page)

Nothing here decides anything: every action is a call into `storyboard` or `video`.
"""
from __future__ import annotations

import json
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import hyperframes, storage, storyboard, video
from .auth import audit, current_user
from .common import require_editor, require_viewer
from .db import one
from .orgs import require_org
from .ui import esc

router = APIRouter()

CSS = """<style>
.sb-head{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between}
.sb-cost{display:flex;gap:14px;flex-wrap:wrap;font-size:13px}
.sb-cost span{background:#0001;border-radius:8px;padding:4px 10px}
.sb-scenes{display:grid;gap:12px;margin-top:12px}
.sb-scene{border:1px solid #8884;border-radius:12px;padding:12px;display:grid;
 grid-template-columns:220px 1fr;gap:14px}
.sb-scene.dirty{border-color:#e0a100}
.sb-scene video,.sb-scene .sb-ph{width:220px;aspect-ratio:16/9;border-radius:8px;background:#0a1628;
 color:#9fb3ff;display:flex;align-items:center;justify-content:center;font-size:12px}
.sb-scene.v video,.sb-scene.v .sb-ph{aspect-ratio:9/16;width:140px}
.sb-meta{font-size:12px;opacity:.75;margin:4px 0}
.sb-fields{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.sb-fields[hidden]{display:none}
.sb-fields label{font-size:12px;display:block}
.sb-fields input,.sb-fields textarea{width:100%}
.sb-tools{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.sb-tools form{display:inline}
.sb-tools button{padding:3px 10px;font-size:12px}
.sb-make{position:sticky;bottom:0;background:var(--card,#fff);border-top:1px solid #8884;
 padding:10px;margin-top:12px;display:flex;gap:12px;align-items:center;justify-content:space-between}
@media(max-width:700px){.sb-scene{grid-template-columns:1fr}.sb-fields{grid-template-columns:1fr}}
</style>"""


def _org_scene(scene_id: int) -> dict:
    scene = one("SELECT * FROM video_scenes WHERE id = %s AND org_id = %s",
                (scene_id, require_org()))
    if scene is None:
        raise HTTPException(404, "No such scene.")
    return scene


def _back(project_id: int, *, msg: str = "", error: str = "", anchor: str = "storyboard"):
    query = f"?msg={quote_plus(msg)}" if msg else f"?error={quote_plus(error)}" if error else ""
    return RedirectResponse(f"/admin/video/{project_id}{query}#{anchor}", status_code=303)


# ------------------------------------------------------------------ media

@router.get("/admin/video/scene/{scene_id}/{what}")
def scene_media(scene_id: int, what: str, user=Depends(require_viewer)):
    """Play one scene's rendered clip or its voice."""
    scene = _org_scene(scene_id)
    record = (scene.get("clip") if what == "clip" else scene.get("audio")
              if what == "audio" else None) or {}
    key = record.get("key")
    if not key:
        raise HTTPException(404, "Not made yet.")
    if storage.backend() == "s3":
        url, _why = storage.signed_url(key, expires_in=900)
        if url:
            return RedirectResponse(url, status_code=307,
                                    headers={"Cache-Control": "private, no-store"})
    path = storage._local_path(key)
    if not path.is_file():
        raise HTTPException(410, "That file is no longer in storage.")
    return FileResponse(path, media_type="video/mp4" if what == "clip" else "audio/mpeg",
                        headers={"Cache-Control": "private, max-age=600"})


# ------------------------------------------------------------------ page fragment

def _field_inputs(scene: dict) -> str:
    """Inputs for every template's fields, shown for the selected template only."""
    current = scene["template"]
    props = scene["props"] or {}
    blocks = []
    for name, spec in hyperframes.TEMPLATES.items():
        rows = []
        for field, limit in spec["fields"].items():
            value = props.get(field, "") if name == current else ""
            label = field.replace("_", " ")
            if isinstance(limit, list):
                text = "\n".join(value) if isinstance(value, list) else str(value or "")
                rows.append(f"<label>{esc(label)} <span class=muted>(one per line, up to "
                            f"{limit[0]})</span><textarea name='{name}__{field}' rows=3>"
                            f"{esc(text)}</textarea></label>")
            else:
                rows.append(f"<label>{esc(label)}<input name='{name}__{field}' "
                            f"maxlength={limit} value='{esc(str(value or ''))}'></label>")
        hidden = "" if name == current else " hidden"
        blocks.append(f"<div class=sb-fields data-tpl='{name}'{hidden}>{''.join(rows)}</div>")
    return "".join(blocks)


def _template_options(current: str) -> str:
    return "".join(f"<option value='{n}'{' selected' if n == current else ''}>"
                   f"{esc(t['label'])}</option>" for n, t in hyperframes.TEMPLATES.items())


def _scene_card(scene: dict, index: int, total: int, vertical: bool, has_render: bool,
                can_edit: bool) -> str:
    sid = scene["id"]
    audio, clip = scene.get("audio") or {}, scene.get("clip") or {}
    seconds = storyboard.scene_seconds(scene) if audio else round(
        len(scene["narration"].split()) / video.WORDS_PER_MINUTE * 60, 1)
    dirty = has_render and scene["status"] == "draft"
    media = (f"<video src='/admin/video/scene/{sid}/clip#t=1' preload=metadata controls "
             f"playsinline muted></video>" if clip.get("key") and not dirty else
             f"<div class=sb-ph>{'changed: re-made on next render' if dirty else 'not rendered yet'}"
             f"</div>")
    voice = (f"voice: {esc(str(audio.get('provider') or ''))}"
             f"{' (reused)' if audio.get('cached') else ''}") if audio else "not voiced yet"
    made = f" · picture: {esc(str(clip.get('how') or ''))}" if clip.get("how") else ""
    notes = (scene.get("compliance") or {}).get("warnings") or []
    warn = (f"<div class=sb-meta>compliance notes: "
            f"{esc('; '.join(str(w.get('rule', w)) for w in notes))}</div>") if notes else ""
    if not can_edit:
        return (f"<div class='sb-scene{' v' if vertical else ''}'>{media}<div>"
                f"<b>Scene {index + 1}</b> · {seconds}s · "
                f"{esc(hyperframes.TEMPLATES.get(scene['template'], {}).get('label', ''))}"
                f"<p>{esc(scene['narration'])}</p><div class=sb-meta>{voice}{made}</div>"
                f"</div></div>")
    versions = storyboard.versions_of(sid)
    restore = "".join(
        f"<form method=post action='/admin/video/scene/{sid}/restore'>"
        f"<input type=hidden name=version value='{v['version']}'>"
        f"<button type=submit title='{esc(v['narration'][:200])}'>restore v{v['version']}"
        f"</button></form>" for v in versions[:5])
    return f"""<div class='sb-scene{' v' if vertical else ''}{' dirty' if dirty else ''}' id='scene-{sid}'>
  <div>{media}<div class=sb-meta>Scene {index + 1} of {total} · ~{seconds}s · v{scene['version']}</div>
    <div class=sb-meta>{voice}{made}</div>{warn}</div>
  <div>
    <form method=post action='/admin/video/scene/{sid}/save' class=stack>
      <label>What is said <span class=muted>(narration)</span>
        <textarea name=narration rows=3 style="width:100%">{esc(scene['narration'])}</textarea></label>
      <label>Picture <select name=template onchange="sbTpl(this)">{_template_options(scene['template'])}</select></label>
      {_field_inputs(scene)}
      <div class=sb-tools><button type=submit>Save scene</button></div>
    </form>
    <div class=sb-tools>
      <form method=post action='/admin/video/scene/{sid}/move'><input type=hidden name=by value=-1>
        <button {'disabled' if index == 0 else ''}>↑ up</button></form>
      <form method=post action='/admin/video/scene/{sid}/move'><input type=hidden name=by value=1>
        <button {'disabled' if index == total - 1 else ''}>↓ down</button></form>
      <form method=post action='/admin/video/scene/{sid}/delete'
            onsubmit="return confirm('Delete this scene and what it says?')">
        <button {'disabled' if total <= 1 else ''}>delete</button></form>
      {restore}
    </div>
    <details><summary class=muted>+ add a scene after this one</summary>
      <form method=post action='/admin/video/{scene['project_id']}/scene/add' class=stack>
        <input type=hidden name=after value='{scene['position']}'>
        <textarea name=narration rows=2 style="width:100%" placeholder="What the new scene says"></textarea>
        <button type=submit>Add scene</button></form></details>
  </div>
</div>"""


def _estimate(scenes: list[dict], has_render: bool) -> dict:
    """Work left before the next cut, from what needs making (cached scenes are free)."""
    todo = [s for s in scenes if not has_render or s["status"] != "rendered"]
    seconds = sum(storyboard.scene_seconds(s) if (s.get("audio") or {}) else
                  len(s["narration"].split()) / video.WORDS_PER_MINUTE * 60 for s in todo)
    # Measured: a scene renders in about its own length on two cores, plus assembly.
    worker_minutes = (seconds * 1.15 + 20) / 60 if todo else 0.4
    return {"scenes": len(todo), "minutes": round(worker_minutes, 1),
            "usd": round(worker_minutes / 60 * storyboard.WORKER_USD_PER_HOUR, 4)}


def storyboard_card(project: dict, user) -> str:
    """The editor, or nothing for projects made with the classic engine."""
    art = project.get("artefacts") or {}
    if storyboard.engine_of(art) != storyboard.ENGINE:
        return ""
    scenes = storyboard.scenes_of(project["id"])
    pid = project["id"]
    status = project["status"]
    if not scenes:
        if project["stage"] in ("research", "script", "compliance", "storyboard"):
            return (f"<div class=card id=storyboard>{CSS}<h3>Storyboard</h3><p class=muted>"
                    f"The script is being written and checked; the scenes appear here next "
                    f"(about a minute).</p></div>")
        return ""
    from .auth import ROLE_RANK
    making = project["stage"] in ("voiceover", "broll", "render") and status in (
        "queued", "running")
    can_edit = (ROLE_RANK.get((user or {}).get("role") or "viewer", 1) >= ROLE_RANK["editor"]
                and not making and status != "cancelled")
    has_render = bool((art.get("render") or {}).get("main"))
    vertical = (art.get("storyboard") or {}).get("size", [16, 9])[1] > \
        (art.get("storyboard") or {}).get("size", [16, 9])[0]
    cost = storyboard.cost_summary(pid)
    est = _estimate(scenes, has_render)
    total_seconds = sum(storyboard.scene_seconds(s) if s.get("audio") else
                        len(s["narration"].split()) / video.WORDS_PER_MINUTE * 60
                        for s in scenes)
    cards = "".join(_scene_card(s, i, len(scenes), vertical, has_render, can_edit)
                    for i, s in enumerate(scenes))
    dirty = sum(1 for s in scenes if has_render and s["status"] == "draft")
    if making:
        action = "<b>Making the video now…</b> <span class=muted>This page updates when it is done.</span>"
    elif status == "awaiting_script":
        action = (f"<span>Happy with the scenes? <span class=muted>{est['scenes']} scene(s) to voice "
                  f"and render, about {est['minutes']} min, ≈ ${est['usd']}</span></span>"
                  f"<form method=post action='/admin/video/{pid}/make'>"
                  f"<button class=ok type=submit>Make the video →</button></form>")
    elif dirty:
        action = (f"<span><b>{dirty} scene(s) changed</b> since the last cut. <span class=muted>"
                  f"Only those are re-made: about {est['minutes']} min, ≈ ${est['usd']}</span>"
                  f"</span><form method=post action='/admin/video/{pid}/make'>"
                  f"<button class=ok type=submit>Make new version →</button></form>")
    else:
        action = "<span class=muted>Edit any scene to change the video; only edited scenes are re-made.</span>"
    planned = (art.get("storyboard") or {}).get("planned_by", "")
    return f"""{CSS}<div class=card id=storyboard>
  <div class=sb-head><h3 style="margin:0">Storyboard · {len(scenes)} scenes · ~{round(total_seconds)}s</h3>
    <div class=sb-cost>
      <span>Spent so far ≈ <b>${cost['total_usd']}</b></span>
      <span>Grok ${cost['model_usd']} ({cost['tokens']} tokens)</span>
      <span>Worker {cost['worker_minutes']} min ≈ ${cost['worker_usd']}</span>
      {f"<span>GPU (voice + AI footage) ≈ ${cost['voice_usd']}</span>" if cost['voice_usd'] else ""}
      <span>Reused: {cost['reused_voice']} voice, {cost['reused_render']} scene renders</span>
    </div></div>
  <p class=muted>Each scene is one piece of the narration with its own picture. Change what is
  said, the picture type or the words on screen; every save is compliance-checked and the old
  version is kept. <a href='/admin/video/engines'>Which engines make each scene</a>. {'Scenes designed by Grok.' if planned in ('', 'grok') else 'Grok was unavailable, so simple title scenes were used: edit them, or press Redesign once Grok works.'}
  {f"<form method=post action='/admin/video/{pid}/restoryboard' style='display:inline' onsubmit=\"return confirm('Design all scenes again from the script? Your scene edits are replaced.')\"><button type=submit>Redesign all scenes</button></form>" if can_edit else ""}</p>
  {_style_form(project, can_edit)}
  <div class=sb-scenes>{cards}</div>
  <div class=sb-make>{action}</div>
</div>
<script>function sbTpl(sel){{var f=sel.closest('form');f.querySelectorAll('[data-tpl]').forEach(function(d){{d.hidden=d.dataset.tpl!==sel.value}});}}</script>"""


def _style_form(project: dict, can_edit: bool) -> str:
    from . import looks

    art = project.get("artefacts") or {}
    voice, theme = looks.voice_of(art), looks.theme_of(art)
    style = looks.ai_style_of(art)
    if not can_edit:
        return (f"<p class=muted>Narrator: {esc(looks.VOICES[voice]['label'])} · Look: "
                f"{esc(looks.THEMES[theme]['label'])} · AI footage: "
                f"{esc(looks.AI_STYLES[style]['label'])}</p>")
    return f"""<form method=post action='/admin/video/{project['id']}/style' class=row
      style="gap:10px;align-items:end;flex-wrap:wrap">
  <label>Narrator <select name=voice>{looks.voice_options(voice)}</select></label>
  <label>Look <select name=theme>{looks.theme_options(theme)}</select></label>
  <label>AI footage <select name=ai_style>{looks.ai_style_options(style)}</select></label>
  <button type=submit>Apply to all scenes</button>
  <span class=muted>Changing the narrator re-voices every scene; changing the look re-renders
  them. Both are free with the default voice; with VoxCPM2 they use GPU minutes.</span>
</form>"""


# ------------------------------------------------------------------ actions

def hold_for_review(project_id: int) -> None:
    """The next storyboard waits for a person before anything is voiced or rendered."""
    from .db import q

    q("""UPDATE video_projects
            SET artefacts = (artefacts - 'script_approved') || '{"approve_script": true}'::jsonb
          WHERE id = %s""", (project_id,))


def open_for_edits(project_id: int) -> None:
    """Back to the storyboard after a cut: the scenes stay, nothing runs until Make video."""
    from .db import q

    q("""UPDATE video_projects SET stage = 'voiceover', status = 'awaiting_script',
                last_error = NULL, updated_at = now() WHERE id = %s""", (project_id,))

def _props_from_form(form, template: str) -> dict:
    spec = hyperframes.TEMPLATES[template]["fields"]
    props = {}
    for field, limit in spec.items():
        raw = str(form.get(f"{template}__{field}") or "")
        props[field] = [x for x in raw.splitlines() if x.strip()] if isinstance(limit, list) \
            else raw
    return props


@router.post("/admin/video/scene/{scene_id}/save", dependencies=[Depends(require_editor)])
async def scene_save(scene_id: int, request: Request):
    scene = _org_scene(scene_id)
    form = await request.form()
    template = str(form.get("template") or scene["template"])
    if template not in hyperframes.TEMPLATES:
        return _back(scene["project_id"], error="Unknown picture type.")
    try:
        storyboard.update_scene(scene_id, narration=str(form.get("narration") or ""),
                                template=template, props=_props_from_form(form, template),
                                actor_id=current_user()["id"])
    except ValueError as exc:
        return _back(scene["project_id"], error=str(exc), anchor=f"scene-{scene_id}")
    audit("video.scene.save", str(scene_id), template)
    return _back(scene["project_id"], msg=f"Scene {scene['position'] + 1} saved.",
                 anchor=f"scene-{scene_id}")


@router.post("/admin/video/scene/{scene_id}/move", dependencies=[Depends(require_editor)])
async def scene_move(scene_id: int, request: Request):
    scene = _org_scene(scene_id)
    form = await request.form()
    storyboard.move_scene(scene_id, -1 if str(form.get("by")) == "-1" else 1)
    return _back(scene["project_id"], anchor=f"scene-{scene_id}")


@router.post("/admin/video/scene/{scene_id}/delete", dependencies=[Depends(require_editor)])
def scene_delete(scene_id: int):
    scene = _org_scene(scene_id)
    storyboard.delete_scene(scene_id)
    audit("video.scene.delete", str(scene_id), scene["narration"][:200])
    return _back(scene["project_id"], msg="Scene deleted.")


@router.post("/admin/video/scene/{scene_id}/restore", dependencies=[Depends(require_editor)])
async def scene_restore(scene_id: int, request: Request):
    scene = _org_scene(scene_id)
    form = await request.form()
    try:
        storyboard.restore_version(scene_id, int(form.get("version") or 0),
                                   actor_id=current_user()["id"])
    except ValueError as exc:
        return _back(scene["project_id"], error=str(exc))
    return _back(scene["project_id"], msg="Earlier version restored.", anchor=f"scene-{scene_id}")


def _org_project(project_id: int) -> dict:
    project = one("SELECT * FROM video_projects WHERE id = %s AND org_id = %s",
                  (project_id, require_org()))
    if project is None:
        raise HTTPException(404, "No such video project.")
    return project


@router.post("/admin/video/{project_id}/scene/add", dependencies=[Depends(require_editor)])
async def scene_add(project_id: int, request: Request):
    _org_project(project_id)
    form = await request.form()
    try:
        row = storyboard.add_scene(project_id, int(form.get("after") or 0),
                                   narration=str(form.get("narration") or ""),
                                   actor_id=current_user()["id"])
    except ValueError as exc:
        return _back(project_id, error=str(exc))
    return _back(project_id, msg="Scene added.", anchor=f"scene-{row['id']}")


@router.post("/admin/video/{project_id}/make", dependencies=[Depends(require_editor)])
def video_make(project_id: int):
    """Make the video from the storyboard: the first cut after approval, or a new version
    after edits. Unchanged scenes come from the cache."""
    from . import reviewui

    project = _org_project(project_id)
    user = current_user()
    if project["stage"] in ("voiceover", "broll", "render") and project["status"] in (
            "queued", "running"):
        return _back(project_id, msg="It is already being made.")
    if project["status"] == "awaiting_script":
        try:
            video.approve_script(project_id, actor_id=user["id"])
        except ValueError as exc:
            return _back(project_id, error=str(exc))
    else:
        reviewui.withdraw_filed(project_id, project["org_id"], user,
                                "Replaced by a new version.")
        video.retry_stage(project_id, "voiceover", actor_id=user["id"])
    audit("video.make", str(project_id), json.dumps({"status": project["status"]}))
    return _back(project_id, msg="Making the video. Changed scenes are voiced and rendered; "
                                 "the rest are reused.", anchor="top")


@router.post("/admin/video/{project_id}/style", dependencies=[Depends(require_editor)])
async def video_style(project_id: int, request: Request):
    from . import looks
    from .db import q

    _org_project(project_id)
    form = await request.form()
    voice, theme = str(form.get("voice") or ""), str(form.get("theme") or "")
    style = str(form.get("ai_style") or "") or looks.DEFAULT_AI_STYLE
    if voice not in looks.VOICES or theme not in looks.THEMES or style not in looks.AI_STYLES:
        return _back(project_id, error="Choose a narrator, a look and an AI style from the lists.")
    q("""UPDATE video_projects SET artefacts = artefacts || %s::jsonb, updated_at = now()
          WHERE id = %s""", (json.dumps({"voice": voice, "theme": theme, "ai_style": style}),
                             project_id))
    # Scenes count as changed so "Make new version" re-makes them in the new voice and look.
    q("UPDATE video_scenes SET status = 'draft' WHERE project_id = %s", (project_id,))
    audit("video.style", str(project_id), f"{voice}/{theme}")
    return _back(project_id, msg=f"Narrator {voice}, look {theme}. Press Make the video to "
                                 f"apply them.")


@router.post("/admin/video/{project_id}/restoryboard", dependencies=[Depends(require_editor)])
def video_restoryboard(project_id: int):
    _org_project(project_id)
    hold_for_review(project_id)
    video.retry_stage(project_id, "storyboard", actor_id=current_user()["id"])
    return _back(project_id, msg="Designing the scenes again (about a minute).")
