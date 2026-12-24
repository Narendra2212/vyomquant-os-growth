"""The scene-by-scene video engine (Phase A): storyboard -> per-scene voice -> per-scene
motion graphics -> assembled cut with word-level captions -> quality check.

THE SHAPE. After the compliance stage approves the narration, the `storyboard` stage splits it
into scenes at sentence boundaries (deterministically, so every word that was approved is the
word that is spoken) and makes ONE Grok call that picks a template and writes the on-screen text
for every scene. A person can then edit any scene on the video page, and approve.

Voice and render are per scene, and every output is content-addressed in `media_cache`:

    voice   sha256(provider, voice, rate, text)                -> narration audio + word times
    scene   sha256(template version, template, props, seconds, size, brand) -> rendered clip

So a second "make video" after editing scene 4 re-voices and re-renders scene 4 only. That is
the cost model of the whole engine: one cheap model call per video, free voice by default
(edge-tts; VoxCPM2 when its GPU server is configured), and CPU render on the worker the project
already pays for, spent only on scenes that changed.

Captions are word-level. The words come from the narration itself (so they are spelled as
approved) and their timings from faster-whisper run on each scene's own audio, which the worker
already has installed; when that is unavailable they fall back to timings proportional to word
length within the scene, which is accurate to well under a second because scenes are short.
"""
from __future__ import annotations

import difflib
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import compliance, hyperframes, storage
from .db import one, q

log = logging.getLogger(__name__)

#: Narration seconds per scene the splitter aims for. Short scenes keep the picture moving;
#: one scene per sentence for short videos, two or three sentences for long ones.
SCENE_SECONDS = float(os.getenv("VIDEO_SCENE_SECONDS", "9"))
MAX_SCENES = int(os.getenv("VIDEO_MAX_SCENES", "60"))
#: Silence after each scene's narration, so cuts do not clip the last word.
#: A breath between scenes: the narration stops, the picture settles, then the next idea.
SCENE_PAD = float(os.getenv("VIDEO_SCENE_PAD_SECONDS", "0.7"))
#: VoxCPM has no speed control: its narration is slowed with ffmpeg's atempo (pitch kept).
#: edge-tts is slowed with its own rate instead (VIDEO_TTS_RATE).
VOICE_TEMPO = float(os.getenv("VIDEO_VOICE_TEMPO", "0.94"))
#: faster-whisper model for caption timing. tiny.en is ~75 MB and fast on two ARM cores.
CAPTION_MODEL = os.getenv("VIDEO_CAPTION_MODEL", "tiny.en")
#: The product site the 'screen' scene may capture. Only paths on this host are fetched.
PRODUCT_SITE = os.getenv("VIDEO_PRODUCT_SITE", os.getenv("APP_URL", "https://vyomquant.in"))
#: For the cost panel: what an hour of the media worker costs (c7g.large on-demand, Mumbai).
WORKER_USD_PER_HOUR = float(os.getenv("VIDEO_WORKER_USD_PER_HOUR", "0.0605"))

ENGINE = "storyboard"


def engine_of(artefacts: dict) -> str:
    return (artefacts or {}).get("engine") or "classic"


def default_engine() -> str:
    chosen = os.getenv("VIDEO_ENGINE", ENGINE).strip().lower()
    return chosen if chosen in (ENGINE, "classic") else ENGINE


# ---------------- splitting ----------------

_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[\"'A-Z0-9(])")


def split_narration(text: str, *, words_per_minute: int = 145,
                    scene_seconds: float = SCENE_SECONDS) -> list[str]:
    """Narration -> scene texts, at sentence boundaries, never rewording anything."""
    text = " ".join((text or "").split())
    if not text:
        return []
    sentences = [s.strip() for s in _SENTENCE.split(text) if s.strip()]
    budget = max(8, int(words_per_minute * scene_seconds / 60))
    scenes: list[str] = []
    current: list[str] = []
    count = 0
    for sentence in sentences:
        n = len(sentence.split())
        if current and count + n > budget:
            scenes.append(" ".join(current))
            current, count = [], 0
        current.append(sentence)
        count += n
    if current:
        scenes.append(" ".join(current))
    # Too many scenes for the cap: merge neighbours, keeping order and every word.
    while len(scenes) > MAX_SCENES:
        merged = []
        for i in range(0, len(scenes), 2):
            merged.append(" ".join(scenes[i:i + 2]))
        scenes = merged
    return scenes


# ---------------- planning (the one Grok call) ----------------

def _fallback_plan(texts: list[str]) -> list[dict]:
    """Templates without a model: a title card per scene, a call to action at the end."""
    plan = []
    for i, text in enumerate(texts):
        first = re.split(r"(?<=[.!?,;:])\s", text)[0].rstrip(".,;:")
        headline = " ".join(first.split()[:8])
        if i == len(texts) - 1 and len(texts) > 1:
            plan.append({"template": "cta", "props": {"headline": headline, "subhead": ""}})
        else:
            plan.append({"template": "title", "props": {"headline": headline, "subhead": ""}})
    return plan


#: AI footage scenes per video: each costs GPU minutes, so the model may pick only a few.
MAX_AI_SCENES = int(os.getenv("VIDEO_MAX_AI_SCENES", "3"))


def ai_footage_ready() -> bool:
    from . import gpumedia

    return gpumedia.available()[0] and os.getenv("VIDEO_AI_FOOTAGE", "true").lower() not in (
        "0", "false", "no", "off")


def _catalogue(ai: bool) -> str:
    names = [n for n, t in hyperframes.TEMPLATES.items()
             if (ai or n != "ai_video") and not t.get("internal")]
    return json.dumps({n: json.loads(hyperframes.preview_json())[n] for n in names}, indent=1)


def plan_with_model(texts: list[str], *, title: str, aspect: str, knowledge: str,
                    ai_style: str = "auto", chosen: dict | None = None,
                    news_led: bool = False) -> list[dict]:
    """Templates per scene. With AI footage on and the style left on auto, the same call also
    picks the film's AI style (written to `chosen["ai_style"]`)."""
    from . import llm, looks

    ai = ai_footage_ready()
    pick_style = ai and ai_style == "auto"
    styles = {k: v["label"] for k, v in looks.AI_STYLES.items() if k != "auto"}

    numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(texts))
    prompt = f"""You are the motion designer for a {aspect} explainer video titled "{title}".
The narration is fixed and already approved; it is split into scenes below. For EVERY scene pick
one template and write its on-screen text. The on-screen text supports what is being said --
short, concrete, no new claims, no profit/return/win-rate figures, no promises.

Templates (name -> when to use, and its props):
{_catalogue(ai)}

Rules:
- Vary templates; do not use the same one more than twice in a row.
{'- First scene: "title" -- the news hook, with the story in the headline. These scenes are the NEWS part only: the last one is the bridge to the advertisement, so make it a "title" (or "line"/"candles") with the twist in `emphasis`, never "cta" or "screen". A dedicated VyomQuant advertisement scene and the end card follow automatically; do not mention VyomQuant on screen.' if news_led else '- First scene: "title". Last scene: "cta" pointing to the product site.'}
- Use "screen" only for a scene that talks about the product itself; its `path` is a page path
  on {PRODUCT_SITE} such as "/" or "/pricing".
- Use "stock" sparingly, for atmosphere only.
{f'- Use "ai_video" for at least 1 and at most {MAX_AI_SCENES} scenes, where a moving picture helps most (an opening atmosphere shot, a pause between ideas). Never for a scene that carries numbers or steps.' if ai and len(texts) >= 4 else ''}
- Headlines are 3-8 words. Bullets/steps are 2-6 words each.
- This is a trading platform: picture the market, not generic tech. For price action, signals,
  entries, exits, indicators or strategies use "candles" (pick the pattern and indicator that
  match the words); for how a strategy is built or what happens in order use "flow" with the
  real block names (e.g. Market feed, RSI(14), RSI < 30, Order size 2%, Paper order). Use one
  of these in at least every third scene.
- Show, don't list: when a scene explains a process, a count or something changing over time,
  prefer a visual that builds while it is said -- "tiles" for a count (days, trades, rules),
  "line" for a shape over time (a drawdown, a volatility spike, a stop level), "chart" for a
  handful of factual numbers -- over "bullets". Aim for at least one of these in every three
  scenes when the narration allows it.
- Use `emphasis` (title, line, tiles) for the twist of a scene, the line that turns the point:
  headline "14 days won't prove an edge.", emphasis "It will break a fragile one."
- "line" values describe a shape, never performance: no rising equity curves, returns or
  backtest results; a stress or a limit being hit is the honest use.
- The film ends on its own QR card with the address and the risk disclosure; the "cta" scene
  before it should say the one next step in a few words ("Paper trade it first"), never a
  warning or disclaimer line.
- A scene whose narration is the spoken risk disclosure is a plain "title" showing those words
  (headline = the first sentence); never "quote" or "cta".

Scenes:
{numbered}

{f"""Also choose ONE look for all AI footage in this film, the one that best fits the topic
and tone (a serious risk topic suits "cinematic"; a beginner's how-to suits "render3d",
"isometric" or "cartoon"): {json.dumps(styles)}. Put its key in "ai_style".
""" if pick_style else ""}
Return JSON: {{"scenes": [{{"i": 0, "template": "title", "props": {{...}}}}, ...]{', "ai_style": "<key>"' if pick_style else ''}}} with
one entry per scene index, in order."""
    data = llm.complete_json(prompt, max_tokens=min(6000, 220 * len(texts) + 400),
                             knowledge=knowledge, task="video")
    if pick_style and chosen is not None and data.get("ai_style") in styles:
        chosen["ai_style"] = data["ai_style"]
    by_index = {}
    for entry in data.get("scenes") or []:
        try:
            by_index[int(entry.get("i"))] = entry
        except (TypeError, ValueError):
            continue
    fallback = _fallback_plan(texts)
    plan = []
    ai_used = 0
    for i in range(len(texts)):
        entry = by_index.get(i) or {}
        template = str(entry.get("template") or "")
        if template == "ai_video":
            ai_used += 1
            if not ai or ai_used > MAX_AI_SCENES:
                template = "title"
                entry = {"props": {"headline": (entry.get("props") or {}).get("caption")
                                   or fallback[i]["props"]["headline"]}}
        if template not in hyperframes.TEMPLATES:
            plan.append(fallback[i])
            continue
        plan.append({"template": template,
                     "props": hyperframes.clean_props(template, entry.get("props"))})
    return plan


def _safe_props(template: str, props: dict, narration: str) -> tuple[str, dict, dict]:
    """Template and props that pass the compliance gate; a scene whose on-screen text fails it
    falls back to a plain title made from its (already approved) narration."""
    props = hyperframes.clean_props(template, props)
    if template == "screen":
        props["path"] = _safe_path(props.get("path"))
    if template == "ai_video":
        from . import promptguard
        # An AI shot must never show invented screens, readable text, balances or returns.
        if promptguard.prompt_problems(props.get("prompt") or ""):
            return "title", {"headline": props.get("caption") or " ".join(
                narration.split()[:8]), "subhead": ""}, {"ok": True, "promptguard": True}
    check = compliance.check(hyperframes.props_text(props), "video", kind="internal")
    if check.ok:
        return template, props, check.as_dict()
    first = " ".join(narration.split()[:8])
    return "title", {"headline": first, "subhead": ""}, check.as_dict()


def _safe_path(path: str | None) -> str:
    path = (path or "/").strip()
    if path.startswith("http"):
        from urllib.parse import urlparse

        site, given = urlparse(PRODUCT_SITE), urlparse(path)
        path = given.path or "/" if given.netloc == site.netloc else "/"
    if not path.startswith("/") or ".." in path:
        path = "/"
    return re.sub(r"[^A-Za-z0-9/_\-.?=&]", "", path)[:120] or "/"


def split_news_led(narration: str, promo: dict) -> tuple[str, dict, str]:
    """(news narration, advertisement parts, what follows) for a news-led project.

    The script stage placed the approved segment -- transition, advertisement, CTA -- after the
    news, and the compliance stage appended the spoken disclosure after that. This finds the
    segment by its exact words and returns the three parts; for any other project it returns
    the narration untouched with no advertisement parts.
    """
    text = " ".join((narration or "").split())
    segment = " ".join(str(promo.get("segment") or "").split())
    if not segment:
        return text, {}, ""
    parts = {"transition": " ".join(str(promo.get("transition_line") or "").split()),
             "ad": " ".join(str(promo.get("ad_line") or "").split()),
             "cta": " ".join(str(promo.get("cta_line") or "").split())}
    if segment in text:
        at = text.index(segment)
        return text[:at].strip(), parts, text[at + len(segment):].strip()
    # The approved segment is not there word for word (the script was edited on the approval
    # page, or a compliance rewrite touched it). The advertisement is still mandatory, so it is
    # rebuilt from the approved wording: the news is what precedes the spoken disclosure, minus
    # any sentence that named the brand, and the disclosure stays last.
    from . import brand_promotion, compliance
    name = brand_promotion.brand_name().lower()
    lead = compliance.ASCI_FULL.split(".")[0]
    at = text.find(lead)
    news, tail = (text[:at], text[at:]) if at >= 0 else (text, "")
    kept = [x for x in re.split(r"(?<=[.!?])\s+", news.strip())
            if x and name not in x.lower()]
    return " ".join(kept).strip(), {**parts, "rebuilt": "true"}, tail.strip()


def _at_least_two(text: str) -> list[str]:
    """A hook and an explanation, even for a short film: split one scene at a sentence."""
    sentences = [x for x in _SENTENCE.split(text) if x.strip()]
    if len(sentences) < 2:
        return [text]
    return [sentences[0], " ".join(sentences[1:])]


def news_led_scenes(news: list[dict], parts: dict, tail: str, promo: dict) -> list[dict]:
    """The news scenes, then the transition, the advertisement and the disclosure, labelled.

    Segments: the first scene is the `hook`, the rest of the reporting is `news`; the
    transition gets a plain title; the advertisement is one `vyomquant_ad` scene on the
    `promo` template, its words and props from the approved brief; whatever followed (the
    spoken risk disclosure) becomes `disclaimer` title scenes.
    """
    out: list[dict] = []
    for i, scene in enumerate(news):
        template = scene.get("template")
        if template in ("cta", "screen", "promo"):
            first = " ".join(str(scene.get("narration") or "").split()[:8])
            scene = {**scene, "template": "title", "props": {"headline": first, "subhead": ""}}
        out.append({**scene, "segment": "hook" if i == 0 else "news"})
    if parts.get("transition"):
        out.append({"narration": parts["transition"], "template": "title", "segment": "transition",
                    "props": {"headline": _short(parts["transition"], 60), "subhead": ""}})
    action = parts["ad"].split(" where you can ", 1)[-1].rstrip(".")
    out.append({"narration": " ".join(p for p in (parts["ad"], parts.get("cta")) if p),
                "template": "promo", "segment": "vyomquant_ad",
                "props": {"headline": str(promo.get("ad_headline") or "Test it before you trade"),
                          "subhead": _short(action[:1].upper() + action[1:], 140),
                          "items": list(promo.get("ad_points") or [])[:3],
                          "cta": _short(parts.get("cta", "").rstrip("."), 60)}})
    for text in split_narration(tail) if tail else []:
        first = re.split(r"(?<=[.!?])\s", text)[0]
        out.append({"narration": text, "template": "title", "segment": "disclaimer",
                    "props": {"headline": _short(first, 60), "subhead": ""}})
    return out


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "..."


def build(project) -> tuple[dict, dict]:
    """The storyboard stage: scenes from the approved narration, templates from Grok."""
    from . import video

    narration = project.artefacts.get("narration_final") or ""
    if not narration.strip():
        raise video.StageBlocked("No approved narration to storyboard. Re-run compliance.")
    promo = project.artefacts.get("brand_promotion") or {}
    news_text, ad_parts, tail = split_news_led(narration, promo)
    texts = split_narration(news_text if ad_parts else narration,
                            words_per_minute=video.WORDS_PER_MINUTE)
    if ad_parts and len(texts) == 1:
        texts = _at_least_two(texts[0])
    aspect = "vertical 9:16" if _size(project)[1] > _size(project)[0] else "landscape 16:9"
    planned_by = "grok"
    from . import looks
    chosen: dict = {}
    try:
        plan = plan_with_model(texts, title=project.title or project.topic, aspect=aspect,
                               knowledge=project.topic or project.title or "",
                               ai_style=looks.ai_style_of(project.artefacts), chosen=chosen,
                               news_led=bool(ad_parts))
    except Exception as exc:  # noqa: BLE001 - a storyboard without the model is still a video
        log.warning("storyboard model call failed for %s: %s", project.id, exc)
        plan, planned_by = _fallback_plan(texts), f"fallback ({type(exc).__name__})"
    scenes = [{"narration": t, **p} for t, p in zip(texts, plan)]
    if ad_parts:
        scenes = news_led_scenes(scenes, ad_parts, tail, promo)
    replace_scenes(project.id, project.org_id, scenes)
    out = {"storyboard": {"scenes": len(scenes), "planned_by": planned_by,
                          "size": list(_size(project)),
                          "news_led": bool(ad_parts)}}
    if chosen.get("ai_style"):
        out["ai_style"] = chosen["ai_style"]   # stored on the project: the render uses it
    return out, {}


def replace_scenes(project_id: int, org_id: int, scenes: list[dict]) -> None:
    q("DELETE FROM video_scenes WHERE project_id = %s", (project_id,))
    for position, scene in enumerate(scenes):
        template = scene.get("template") or "title"
        template, props, check = _safe_props(template, scene.get("props") or {},
                                              scene.get("narration") or "")
        q("""INSERT INTO video_scenes (org_id, project_id, position, narration, visual, template,
                                       props, compliance, segment)
             VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)""",
          (org_id, project_id, position, scene.get("narration") or "",
           hyperframes.TEMPLATES[template]["visual"], template, json.dumps(props),
           json.dumps(check), str(scene.get("segment") or "")))


def scenes_of(project_id: int) -> list[dict]:
    return q("SELECT * FROM video_scenes WHERE project_id = %s ORDER BY position, id",
             (project_id,))


# ---------------- editing ----------------

def update_scene(scene_id: int, *, narration: str, template: str, props: dict,
                 actor_id: int | None = None) -> dict:
    """Save an edit to one scene, keeping the previous version. Narration and on-screen text
    both go through the compliance gate; a blocking finding refuses the save."""
    scene = one("SELECT * FROM video_scenes WHERE id = %s", (scene_id,))
    if scene is None:
        raise ValueError("No such scene.")
    if template not in hyperframes.TEMPLATES:
        raise ValueError("Unknown template.")
    narration = " ".join((narration or "").split())
    if not narration:
        raise ValueError("A scene needs narration.")
    _guard_advert(scene, narration)
    props = hyperframes.clean_props(template, props)
    if template == "screen":
        props["path"] = _safe_path(props.get("path"))
    check = compliance.check(narration + "\n" + hyperframes.props_text(props), "video",
                             kind="internal")
    if not check.ok:
        rules = ", ".join(sorted({b["rule"] for b in check.blocking}))
        raise ValueError(f"Not saved: the compliance check blocked this ({rules}).")
    q("""INSERT INTO video_scene_versions (scene_id, version, narration, visual, template, props,
                                           edited_by)
         VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)""",
      (scene_id, scene["version"], scene["narration"], scene["visual"], scene["template"],
       json.dumps(scene["props"] or {}), actor_id))
    row = one("""UPDATE video_scenes
                    SET narration = %s, template = %s, visual = %s, props = %s::jsonb,
                        compliance = %s::jsonb, version = version + 1, status = 'draft',
                        last_error = NULL, updated_at = now()
                  WHERE id = %s RETURNING *""",
              (narration, template, hyperframes.TEMPLATES[template]["visual"], json.dumps(props),
               json.dumps(check.as_dict()), scene_id))
    _sync_narration(scene["project_id"])
    return row


def restore_version(scene_id: int, version: int, *, actor_id: int | None = None) -> dict:
    old = one("SELECT * FROM video_scene_versions WHERE scene_id = %s AND version = %s",
              (scene_id, version))
    if old is None:
        raise ValueError("No such version.")
    return update_scene(scene_id, narration=old["narration"], template=old["template"],
                        props=old["props"] or {}, actor_id=actor_id)


def versions_of(scene_id: int) -> list[dict]:
    return q("SELECT * FROM video_scene_versions WHERE scene_id = %s ORDER BY version DESC",
             (scene_id,))


def _advert_required(project_id: int) -> bool:
    row = one("SELECT artefacts FROM video_projects WHERE id = %s", (project_id,))
    return bool(((row or {}).get("artefacts") or {}).get("brand_promotion"))


def _guard_advert(scene: dict, narration: str | None) -> None:
    """The mandatory advertisement scene cannot be deleted or edited into something else.

    Editors may reword it, but it must still name the brand with a product context; anything
    else would let an edit silently remove the promotion a news video is required to carry.
    """
    if str(scene.get("segment") or "") != "vyomquant_ad":
        return
    if not _advert_required(int(scene["project_id"])):
        return
    from . import brand_promotion
    if narration is None:
        raise ValueError("This is the mandatory VyomQuant advertisement of a news video; it "
                         "cannot be deleted. Reword it instead.")
    if brand_promotion.brand_name().lower() not in narration.lower() or \
            not brand_promotion._has_product_context(narration):  # noqa: SLF001
        raise ValueError("The advertisement scene must still name VyomQuant and say what it "
                         "does (for example backtesting or paper trading).")


def delete_scene(scene_id: int) -> None:
    current = one("SELECT * FROM video_scenes WHERE id = %s", (scene_id,))
    if current is not None:
        _guard_advert(current, None)
    scene = one("DELETE FROM video_scenes WHERE id = %s RETURNING project_id", (scene_id,))
    if scene:
        _renumber(scene["project_id"])
        _sync_narration(scene["project_id"])


def move_scene(scene_id: int, offset: int) -> None:
    scene = one("SELECT project_id, position FROM video_scenes WHERE id = %s", (scene_id,))
    if not scene:
        return
    rows = scenes_of(scene["project_id"])
    ids = [r["id"] for r in rows]
    i = ids.index(scene_id)
    j = max(0, min(len(ids) - 1, i + offset))
    ids.insert(j, ids.pop(i))
    for position, sid in enumerate(ids):
        q("UPDATE video_scenes SET position = %s WHERE id = %s", (position, sid))
    _sync_narration(scene["project_id"])


def add_scene(project_id: int, after_position: int, *, narration: str,
              actor_id: int | None = None) -> dict:
    project = one("SELECT org_id FROM video_projects WHERE id = %s", (project_id,))
    if project is None:
        raise ValueError("No such project.")
    narration = " ".join((narration or "").split())
    check = compliance.check(narration, "video", kind="internal")
    if not narration or not check.ok:
        raise ValueError("A new scene needs narration that passes the compliance check.")
    q("UPDATE video_scenes SET position = position + 1 WHERE project_id = %s AND position > %s",
      (project_id, after_position))
    row = one("""INSERT INTO video_scenes (org_id, project_id, position, narration, template,
                                           props, compliance)
                 VALUES (%s, %s, %s, %s, 'title', %s::jsonb, %s::jsonb) RETURNING *""",
              (project["org_id"], project_id, after_position + 1, narration,
               json.dumps({"headline": " ".join(narration.split()[:7]), "subhead": ""}),
               json.dumps(check.as_dict())))
    _sync_narration(project_id)
    return row


def _renumber(project_id: int) -> None:
    for position, row in enumerate(scenes_of(project_id)):
        q("UPDATE video_scenes SET position = %s WHERE id = %s", (position, row["id"]))


def _sync_narration(project_id: int) -> None:
    """The project's narration is the scenes' narration, so SEO, captions and the review page
    describe what is actually said."""
    text = " ".join(r["narration"] for r in scenes_of(project_id))
    q("""UPDATE video_projects
            SET artefacts = jsonb_set(artefacts, '{narration_final}', to_jsonb(%s::text)),
                updated_at = now()
          WHERE id = %s""", (text, project_id))


# ---------------- cache ----------------

def _hash(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def cache_get(key: str) -> dict | None:
    row = one("""UPDATE media_cache SET hits = hits + 1, last_used_at = now()
                  WHERE cache_key = %s RETURNING storage_key, meta""", (key,))
    if row is None:
        return None
    try:
        present = storage.exists(row["storage_key"])
    except Exception:  # noqa: BLE001 - an unreachable store is a miss, not an error
        present = False
    if not present:
        q("DELETE FROM media_cache WHERE cache_key = %s", (key,))
        return None
    return {"key": row["storage_key"], **(row["meta"] or {})}


def cache_put(key: str, kind: str, storage_key: str, meta: dict) -> None:
    q("""INSERT INTO media_cache (cache_key, kind, storage_key, meta)
         VALUES (%s, %s, %s, %s::jsonb)
         ON CONFLICT (cache_key) DO UPDATE SET storage_key = EXCLUDED.storage_key,
                                              meta = EXCLUDED.meta, last_used_at = now()""",
      (key, kind, storage_key, json.dumps(meta)))


# ---------------- voice ----------------

#: How long a video waits for AWS to have a GPU before it is made without one (edge-tts voice,
#: no AI shots, no music). Seen in production: ap-south-1 had no GPU of any size in any zone
#: for a stretch, and the video quietly shipped in reduced quality.
GPU_WAIT_MINUTES = int(os.getenv("GPU_MEDIA_WAIT_MINUTES", "180"))
GPU_RETRY_SECONDS = int(os.getenv("GPU_MEDIA_RETRY_SECONDS", "900"))


def need_gpu(project, rows, need: str) -> dict:
    """Start the GPU the video needs, or wait for one. Returns {} when it is up (or not
    needed), raises StageDeferred while AWS has no capacity and the wait window is open, and
    returns {"gpu_unavailable": reason} once the window has passed, so the stage carries on
    with its fallbacks and the video page says why."""
    from . import gpumedia, video

    if not gpumedia.auto_launch() or not gpumedia.available()[0]:
        return {}
    try:
        gpumedia.ensure_running(need)
        q("""UPDATE video_projects SET artefacts = artefacts - 'gpu_wait_since'
              WHERE id = %s""", (project.id,))
        return {}
    except Exception as exc:  # noqa: BLE001 - only a capacity shortage is worth waiting out
        if not gpumedia.capacity_wait():
            log.warning("GPU start failed for project %s", project.id, exc_info=True)
            return {"gpu_unavailable": str(exc)[:300]}
        row = one("""UPDATE video_projects
                        SET artefacts = jsonb_set(artefacts, '{gpu_wait_since}',
                            COALESCE(artefacts->'gpu_wait_since', to_jsonb(%s::float)))
                      WHERE id = %s RETURNING artefacts->>'gpu_wait_since' AS since""",
                  (time.time(), project.id))
        waited = time.time() - float((row or {}).get("since") or time.time())
        if waited < GPU_WAIT_MINUTES * 60:
            raise video.StageDeferred(
                f"AWS has no GPU free in this region right now; trying again in "
                f"{GPU_RETRY_SECONDS // 60} min (waited {int(waited // 60)} of "
                f"{GPU_WAIT_MINUTES} min). Voice, AI shots and music need it.",
                GPU_RETRY_SECONDS) from exc
        return {"gpu_unavailable": f"No GPU after {GPU_WAIT_MINUTES} min of trying: made with "
                                   f"the fallbacks (edge-tts voice, no AI shots, no music)."}


def voice(project) -> tuple[dict, dict]:
    """Voice every scene, reusing any scene whose text and voice have been voiced before."""
    from . import video

    provider = video.voice_provider()
    if provider is None:
        raise video.StageBlocked(video.tts_available()[1])
    rows = scenes_of(project.id)
    if not rows:
        raise video.StageBlocked("This video has no scenes. Re-run the storyboard stage.")
    gpu_note: dict = {}
    if provider.name == "voxcpm":
        # One GPU instance for the whole video: sized for the footage when the video has AI
        # shots or music, so the render stage does not replace a voice-only instance.
        need = "video" if (music_on() or any(r["template"] == "ai_video" for r in rows)) \
            else "voice"
        gpu_note = need_gpu(project, rows, need)
    total, reused, providers = 0.0, 0, set()
    from . import looks
    narrator = looks.voice_of(project.artefacts)
    token = looks.CURRENT_VOICE.set(narrator)
    try:
        out, extra = _voice_scenes(project, provider, rows, narrator, total, reused, providers)
    finally:
        looks.CURRENT_VOICE.reset(token)
    if gpu_note:
        out["voiceover"]["warning"] = gpu_note["gpu_unavailable"]
    return out, extra


def _voice_scenes(project, provider, rows, narrator, total, reused, providers):
    from . import video

    with tempfile.TemporaryDirectory() as tmp:
        for row in rows:
            key = _hash("voice", provider.name, video.tts_voice(), video.TTS_RATE, narrator,
                        row["narration"], VOICE_TEMPO)
            cached = cache_get(key)
            if cached:
                audio, reused = cached, reused + 1
                audio["cached"] = True
            else:
                path = Path(tmp) / f"scene-{row['id']}.mp3"
                synth_started = time.monotonic()
                used = synthesise_with_fallback(row["narration"], path)
                synth_seconds = round(time.monotonic() - synth_started, 2)
                duration = video._probe_duration(path)
                words = word_times(path, row["narration"], duration)
                stored = storage.save_path(path, org_id=project.org_id, kind="voiceover",
                                           filename=f"project-{project.id}-scene-{row['id']}.mp3")
                audio = {"key": stored.key, "duration_s": duration, "words": words,
                         "provider": used, "synth_seconds": synth_seconds}
                cache_put(key, "voice", stored.key,
                          {k: v for k, v in audio.items() if k != "key"})
            audio["hash"] = key
            providers.add(audio.get("provider") or provider.name)
            total += float(audio.get("duration_s") or 0)
            q("""UPDATE video_scenes SET audio = %s::jsonb, status = 'voiced', last_error = NULL,
                                        updated_at = now() WHERE id = %s""",
              (json.dumps(audio), row["id"]))
    try:
        from . import creative
        spoken = sum(len(r["narration"]) for r in rows)
        creative.record_voice_usage(org_id=project.org_id, campaign_id=project.id,
                                    characters=spoken, provider_name=provider.name,
                                    seconds=total)
    except Exception:  # noqa: BLE001 - the ledger row must not cost the voiceover
        log.exception("could not record voice usage for project %s", project.id)
    return {"voiceover": {"scenes": len(rows), "reused": reused,
                          "duration_s": round(total, 2),
                          "provider": ", ".join(sorted(providers))}}, {}


def calm_tempo(path: Path) -> None:
    """Slow a narration to VOICE_TEMPO without changing its pitch. In place; a failure keeps
    the original speed rather than losing the scene's voice."""
    from . import video

    if not 0.5 <= VOICE_TEMPO < 0.999:
        return
    slowed = path.with_name(path.stem + "-calm" + path.suffix)
    try:
        video._run_ffmpeg(["-i", str(path), "-af", f"atempo={VOICE_TEMPO:.3f}", str(slowed)])
        slowed.replace(path)
    except Exception:  # noqa: BLE001
        log.warning("could not slow the narration; keeping its speed", exc_info=True)


def synthesise_with_fallback(text: str, destination: Path) -> str:
    """The configured provider, then edge-tts when VIDEO_VOICE_FALLBACK allows it. Returns the
    name of the provider that produced the audio, which the video page shows."""
    from . import video

    provider = video.voice_provider()
    try:
        video._synthesise(text, destination)
        if provider and provider.name != "edge-tts":
            calm_tempo(destination)
        return provider.name if provider else "unknown"
    except Exception as exc:  # noqa: BLE001
        fallback = os.getenv("VIDEO_VOICE_FALLBACK", "edge-tts").strip()
        if not fallback or provider is None or provider.name == fallback:
            raise
        backup = video.VOICE_PROVIDERS.get(fallback)
        if backup is None or not backup.available()[0]:
            raise
        log.warning("%s failed (%s); using %s", provider.name, exc, fallback)
        backup.synthesise(text, destination, voice=video.tts_voice(), rate=video.TTS_RATE)
        if not destination.is_file() or destination.stat().st_size == 0:
            raise
        return f"{fallback} (fallback)"


_WHISPER = None


def _whisper():
    global _WHISPER
    if _WHISPER is None:
        from faster_whisper import WhisperModel

        _WHISPER = WhisperModel(CAPTION_MODEL, device="cpu", compute_type="int8")
    return _WHISPER


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9]", "", word.lower())


def word_times(audio: Path, text: str, duration: float) -> list[dict]:
    """[{w, s, e}] for every word of `text`: the script's spelling, the audio's timing."""
    words = text.split()
    if not words:
        return []
    heard: list[tuple[str, float, float]] = []
    if os.getenv("VIDEO_CAPTION_TIMING", "whisper") == "whisper":
        try:
            segments, _info = _whisper().transcribe(str(audio), word_timestamps=True,
                                                    vad_filter=False, beam_size=1)
            for seg in segments:
                for w in seg.words or []:
                    heard.append((_norm(w.word), float(w.start), float(w.end)))
        except Exception:  # noqa: BLE001 - proportional timing below is the fallback
            log.info("caption timing: whisper unavailable, using proportional timing")
            heard = []
    times: list[tuple[float, float] | None] = [None] * len(words)
    if heard:
        matcher = difflib.SequenceMatcher(a=[_norm(w) for w in words],
                                          b=[h[0] for h in heard], autojunk=False)
        for block in matcher.get_matching_blocks():
            for k in range(block.size):
                h = heard[block.b + k]
                times[block.a + k] = (h[1], h[2])
    # Fill gaps proportionally to word length between known neighbours.
    weights = [max(1, len(w)) for w in words]
    i = 0
    while i < len(words):
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < len(words) and times[j] is None:
            j += 1
        start = times[i - 1][1] if i > 0 else 0.0
        end = times[j][0] if j < len(words) else max(start, duration)
        span = max(0.0, end - start)
        total = sum(weights[i:j]) or 1
        cursor = start
        for k in range(i, j):
            step = span * weights[k] / total
            times[k] = (cursor, cursor + step)
            cursor += step
        i = j
    return [{"w": w, "s": round(t[0], 3), "e": round(t[1], 3)} for w, t in zip(words, times)]


# ---------------- scene render ----------------

def _size(project) -> tuple[int, int]:
    from . import video

    kind = ((project.artefacts or {}).get("length") or {}).get("kind")
    return video.VERTICAL if kind == "short" else video.LANDSCAPE


def scene_seconds(row: dict) -> float:
    return round(float((row.get("audio") or {}).get("duration_s") or 3.0) + SCENE_PAD, 2)


def _themed_kit(theme: str | None):
    """The brand kit with the project's theme colours (the logo, CTA and disclaimer stay)."""
    import dataclasses

    from . import looks, video

    kit = video.brand()
    if not theme:
        return kit
    t = looks.THEMES.get(theme, looks.THEMES[looks.DEFAULT_THEME])
    return dataclasses.replace(kit, primary=t["primary"], accent=t["accent"],
                               text_colour=t["text"])


def render_scene(row: dict, size: tuple[int, int], workdir: Path, *, org_id: int,
                 theme: str | None = None) -> dict:
    """Render (or reuse) one scene's clip. Returns the clip record."""
    from . import video

    kit = _themed_kit(theme)
    seconds = scene_seconds(row)
    template, props = row["template"], row["props"] or {}
    page = f"{PRODUCT_SITE.rstrip('/')}{props.get('path') or '/'}" if template == "screen" else ""
    from . import looks
    look = looks.THEMES.get(theme or "", {})
    font = look.get("font", "Inter")
    alert, warn = look.get("alert", "0xFF7A6B"), look.get("warn", "0xFBBF24")
    key = _hash("scene", hyperframes.TEMPLATE_VERSION, template, props, seconds, size,
                kit.primary, kit.accent, kit.text_colour, font, page, alert, warn,
                *((ai_style()[0],) if template == "ai_video" and
                  ai_style()[0] != "cinematic" else ()))
    cached = cache_get(key)
    if cached:
        return {**cached, "hash": key, "cached": True}
    out = workdir / f"scene-{row['id']}.mp4"
    how = "hyperframes"
    meta_extra: dict = {}
    try:
        if template == "stock":
            how = _render_stock(props, seconds, size, out, workdir)
        elif template == "ai_video":
            how = _render_ai(props, seconds, size, out, workdir)
            meta_extra["gpu_seconds"] = how[1]
            how = how[0]
        else:
            assets = {}
            if template == "screen":
                shot = _page_capture(page, workdir)
                if shot:
                    assets["page.png"] = shot
            markup = hyperframes.compose(
                template, props, seconds, size, primary=kit.primary, accent=kit.accent,
                text=kit.text_colour, font=font, alert=alert, warn=warn,
                brand_name=os.getenv("VIDEO_BRAND_NAME", "VyomQuant"),
                image="page.png" if assets else "", page_label=page.replace("https://", ""))
            if hyperframes.available()[0]:
                hyperframes.render(markup, out, assets=assets)
            else:
                how = _render_card(props, seconds, size, out, kit)
    except Exception as exc:  # noqa: BLE001 - one scene's failure falls back to a card
        log.warning("scene %s render failed (%s); using a title card", row["id"], exc)
        how = _fallback_title(props, seconds, size, out, kit, font)
    stored = storage.save_path(out, org_id=org_id, kind="video",
                               filename=f"scene-{row['id']}-v{row['version']}.mp4")
    meta = {"seconds": seconds, "size": list(size), "how": how, **meta_extra}
    if how != "card":
        # A fallback card is not what was asked for: the next render tries again.
        cache_put(key, "scene", stored.key, meta)
    return {"key": stored.key, **meta, "hash": key}


def _page_capture(url: str, workdir: Path) -> Path | None:
    """A capture of a product page, cached for a day so a re-render does not refetch it."""
    day = time.strftime("%Y-%m-%d")
    key = _hash("page", url, day)
    cached = cache_get(key)
    dest = workdir / f"page-{key[:10]}.png"
    if cached:
        try:
            return storage.fetch_to(cached["key"], dest)
        except Exception:  # noqa: BLE001
            pass
    try:
        hyperframes.screenshot(url, dest)
    except Exception as exc:  # noqa: BLE001
        log.warning("page capture failed for %s: %s", url, exc)
        return None
    stored = storage.save_path(dest, org_id=1, kind="image", filename=dest.name)
    cache_put(key, "page", stored.key, {"url": url})
    return dest


#: Wording added to every AI image prompt: keeps generated footage on-brand.
def ai_style() -> tuple[str, str]:
    """(style key, prompt words) for the video being rendered; see looks.AI_STYLES."""
    from . import looks

    key = looks.CURRENT_AI_STYLE.get()
    return key, looks.ai_style_prompt(key)


def _keyframes_on() -> bool:
    """FLUX keyframes need a Hugging Face token: FLUX.1-schnell is a gated repository (seen in
    production: 401 without one). Without it Wan makes the shot from the text alone."""
    if os.getenv("VIDEO_AI_KEYFRAMES", "true").lower() in ("0", "false", "no", "off"):
        return False
    return bool(os.getenv("HF_TOKEN", "").strip())


def keyframe(prompt: str, size, workdir: Path) -> Path:
    """A FLUX.1-schnell still for an AI shot, cached by prompt. Starting Wan from a sharp,
    composed frame gives cleaner, more on-brand footage than text-to-video alone."""
    from . import gpumedia

    portrait = size[1] > size[0]
    style_key, style = ai_style()
    key = _hash("keyframe", "flux.1-schnell", prompt, style, portrait)
    dest = workdir / f"kf-{key[:12]}.png"
    cached = cache_get(key)
    if cached:
        return storage.fetch_to(cached["key"], dest)
    info = gpumedia.generate_image(f"{prompt}. {style}", dest, size=size)
    stored = storage.save_path(dest, org_id=1, kind="image", filename=dest.name)
    cache_put(key, "keyframe", stored.key, {"prompt": prompt, "style": style_key, **info})
    return dest


def prepare_gpu_work(rows: list[dict], size, workdir: Path) -> None:
    """Make every new keyframe before any video, so the GPU loads each model once per
    video (voice -> images -> video -> music) instead of swapping per scene."""
    if not _keyframes_on() or not ai_footage_ready():
        return
    for row in rows:
        if row["template"] == "ai_video":
            props = row["props"] or {}
            prompt = props.get("prompt") or props.get("caption")
            if prompt:
                try:
                    keyframe(prompt, size, workdir)
                except Exception:  # noqa: BLE001 - the shot falls back to text-to-video
                    log.warning("keyframe failed for scene %s", row["id"], exc_info=True)


def _render_ai(props: dict, seconds: float, size, out: Path, workdir: Path) -> tuple[str, float]:
    """A Wan 2.2 shot (cached by prompt and orientation), fitted to the scene: played once,
    then held with a slow push-in rather than looped, which reads as intentional."""
    from . import gpumedia, video

    if not ai_footage_ready():
        raise RuntimeError("AI footage needs the self-hosted GPU (Setup → Self-hosted GPU).")
    prompt = props.get("prompt") or props.get("caption") or "abstract data visualisation"
    portrait = size[1] > size[0]
    keyframes = _keyframes_on()
    style_key, style = ai_style()
    # The default (cinematic) keeps the key it had before styles existed, so shots already
    # paid for are reused; any other style is a different shot.
    key = _hash("ai_video", "wan2.2-ti2v-5b", prompt, portrait, keyframes,
                *(() if style_key == "cinematic" else (style,)))
    raw = workdir / f"ai-{key[:12]}.mp4"
    cached = cache_get(key)
    gpu = 0.0
    if cached:
        storage.fetch_to(cached["key"], raw)
    else:
        still = None
        if keyframes:
            try:
                still = keyframe(prompt, size, workdir)
            except Exception:  # noqa: BLE001 - text-to-video still works without it
                log.warning("keyframe failed; generating from text only", exc_info=True)
        gpu = gpumedia.generate_video(f"{prompt}. {style}", raw, size=size, seconds=seconds,
                                      image=still)["gpu_seconds"]
        stored = storage.save_path(raw, org_id=1, kind="video", filename=raw.name)
        cache_put(key, "ai_video", stored.key, {"prompt": prompt, "style": style_key,
                                                "gpu_seconds": gpu})
    w, h = size
    video._run_ffmpeg(["-i", str(raw), "-vf",
                       f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                       f"setsar=1,fps={video.FPS},tpad=stop_mode=clone:stop_duration={seconds},"
                       f"format=yuv420p", "-t", f"{seconds:.3f}", "-an", *video.INTERMEDIATE,
                       str(out)])
    return "wan2.2", gpu


#: Words that keep a stock search on topic. Pixabay matches loosely, so a bare "growth" or
#: "network" query returned plexus animations and office towers (seen in production).
TRADING_WORDS = ("stock", "trading", "trader", "market", "chart", "candle", "finance",
                 "financial", "exchange", "crypto", "bitcoin", "forex", "monitor", "ticker")


def trading_query(query: str) -> str:
    q_ = " ".join((query or "").split())[:60]
    if not any(w in q_.lower() for w in TRADING_WORDS):
        q_ = (q_ + " stock market").strip()
    return q_


def _render_stock(props: dict, seconds: float, size, out: Path, workdir: Path) -> str:
    from . import video

    query = trading_query(props.get("query") or "stock market monitor")
    api_key = os.getenv("PIXABAY_API_KEY", "").strip()
    url = pixabay_pick(query, api_key) if api_key else None
    source = "pixabay"
    if not url:
        raise RuntimeError("no stock footage (PIXABAY_API_KEY unset, or no match)")
    import urllib.request

    raw = workdir / f"stock-{abs(hash(url))}.mp4"
    # Pixabay's CDN refuses Python's default user agent (403), so name ourselves.
    req = urllib.request.Request(url, headers={"User-Agent": "VyomQuant-GrowthOS/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, raw.open("wb") as fh:
        shutil.copyfileobj(resp, fh)
    w, h = size
    video._run_ffmpeg(["-stream_loop", "-1", "-t", f"{seconds:.3f}", "-i", str(raw), "-vf",
                       f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                       f"setsar=1,fps={video.FPS},format=yuv420p", "-an", *video.INTERMEDIATE,
                       str(out)])
    return source


def pixabay_pick(query: str, api_key: str) -> str | None:
    """The smallest Pixabay video rendition at least 1280 wide (free API)."""
    import urllib.parse
    import urllib.request

    url = "https://pixabay.com/api/videos/?" + urllib.parse.urlencode(
        {"key": api_key, "q": query[:100], "per_page": 3, "safesearch": "true"})
    req = urllib.request.Request(url, headers={"User-Agent": "VyomQuant-GrowthOS/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        hits = json.loads(resp.read().decode()).get("hits") or []
    for hit in hits:
        renditions = sorted((v for v in (hit.get("videos") or {}).values()
                             if isinstance(v, dict) and v.get("url")),
                            key=lambda v: v.get("width") or 0)
        good = [v for v in renditions if (v.get("width") or 0) >= 1280]
        pick = good or renditions[-1:]
        if pick:
            return pick[0]["url"]
    return None


def _fallback_title(props: dict, seconds: float, size, out: Path, kit, font: str) -> str:
    """When a scene's own engine fails (GPU busy, no footage), show its words as a proper
    motion-graphics title in the video's look, not a bare text card."""
    text = props.get("caption") or props.get("headline") or props.get("heading") or \
        props.get("text") or props.get("prompt") or ""
    if hyperframes.available()[0] and text:
        try:
            words = text.split()
            markup = hyperframes.compose(
                "title", {"headline": " ".join(words[:9]), "subhead": ""}, seconds, size,
                primary=kit.primary, accent=kit.accent, text=kit.text_colour, font=font,
                brand_name=os.getenv("VIDEO_BRAND_NAME", "VyomQuant"))
            hyperframes.render(markup, out)
            return "card"
        except Exception:  # noqa: BLE001 - last resort below
            log.warning("fallback title render failed", exc_info=True)
    return _render_card(props, seconds, size, out, kit)


def _render_card(props: dict, seconds: float, size, out: Path, kit) -> str:
    """A plain branded card with the headline, when HyperFrames is not available."""
    from . import video

    w, h = size
    text = props.get("headline") or props.get("heading") or props.get("caption") or \
        props.get("text") or props.get("value") or ""
    args = ["-f", "lavfi", "-i", f"color=c={kit.primary}:s={w}x{h}:r={video.FPS}:d={seconds:.3f}"]
    if kit.font and text:
        import textwrap

        size_px = int(min(w, h) * 0.06)
        per_line = max(10, int(w * 0.8 / (size_px * 0.55)))
        wrapped = "\n".join(textwrap.wrap(text, per_line)[:4])
        textfile = video._write_text(out.parent, f"{out.stem}.txt", wrapped)
        args += ["-vf", f"drawtext=fontfile={video._escape_filter_path(kit.font)}"
                        f":textfile={video._escape_filter_path(textfile)}:fontcolor=white"
                        f":fontsize={size_px}:line_spacing={size_px // 3}"
                        f":x=(w-tw)/2:y=(h-th)/2"]
    video._run_ffmpeg([*args, *video.INTERMEDIATE, str(out)])
    return "card"


# ---------------- assembly ----------------

def _ass_time(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def _ass_colour(hex_colour: str) -> str:
    raw = (hex_colour or "").lower().replace("0x", "").lstrip("#")
    raw = raw if len(raw) == 6 else "1e6fd9"
    return f"&H00{raw[4:6]}{raw[2:4]}{raw[0:2]}&".upper()


CAPTION_FONT = "Inter" if glob.glob("/usr/share/fonts/**/Inter*", recursive=True) \
    else "DejaVu Sans"


def build_ass(words: list[dict], size: tuple[int, int], *, highlight: str,
              chunk: int = 4) -> str:
    """Karaoke-style captions: a few words at a time, the spoken word highlighted."""
    w, h = size
    font = int(min(w, h) * (0.062 if h > w else 0.052))
    margin_v = int(h * (0.22 if h > w else 0.17))
    head = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\n"
            "WrapStyle: 0\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            # A dark box behind the words (BorderStyle 3): readable over any picture, the way
            # explainer captions are set. Outline is the box padding here. Inter where the
            # worker has it (fonts-inter), DejaVu Sans otherwise.
            f"Style: Cap,{CAPTION_FONT},{font},&H00FFFFFF,&H00FFFFFF,&H26000000,&H26000000,"
            f"-1,0,0,0,100,100,0,0,3,{max(8, font // 3)},0,2,90,90,{margin_v},1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
            "Effect, Text\n")
    colour = _ass_colour(highlight)
    lines = []
    groups: list[list[dict]] = []
    current: list[dict] = []
    for word in words:
        current.append(word)
        if len(current) >= chunk or re.search(r"[.!?,;:]$", word["w"]):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    for group in groups:
        for i, word in enumerate(group):
            start = word["s"]
            end = group[i + 1]["s"] if i + 1 < len(group) else word["e"]
            if end <= start:
                end = start + 0.05
            text = " ".join(
                ("{\\c" + colour + "}" + _ass_escape(g["w"]) + "{\\c&H00FFFFFF&}")
                if j == i else _ass_escape(g["w"]) for j, g in enumerate(group))
            lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Cap,,0,0,0,,{text}")
    return head + "\n".join(lines) + "\n"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")")


def _srt_from_words(words: list[dict], chunk: int = 7) -> str:
    from . import video

    cues = []
    for n, i in enumerate(range(0, len(words), chunk), start=1):
        group = words[i:i + chunk]
        cues.append(f"{n}\n{video._srt_time(group[0]['s'])} --> "
                    f"{video._srt_time(group[-1]['e'])}\n{' '.join(g['w'] for g in group)}\n")
    return "\n".join(cues)


def _assemble(rows: list[dict], clips: list[Path], audios: list[Path], size, tmp: Path,
              name: str, kit) -> tuple[Path, list[dict], float]:
    """Scenes -> one captioned visual track + one narration track, both the same length."""
    from . import video

    # Narration: each scene's audio padded to its scene length, then joined.
    parts = []
    for i, (row, audio) in enumerate(zip(rows, audios)):
        padded = tmp / f"{name}-a{i:03d}.wav"
        video._run_ffmpeg(["-i", str(audio), "-af", f"apad=whole_dur={scene_seconds(row):.3f}",
                           "-ar", "48000", "-ac", "1", str(padded)])
        parts.append(padded)
    listing = tmp / f"{name}-audio.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts))
    narration = tmp / f"{name}-narration.m4a"
    video._run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(listing), "-c:a", "aac",
                       "-b:a", "160k", str(narration)])

    # Words on the film's clock.
    words, offset = [], 0.0
    for row in rows:
        for word in (row.get("audio") or {}).get("words") or []:
            words.append({"w": word["w"], "s": word["s"] + offset, "e": word["e"] + offset})
        offset += scene_seconds(row)

    ass = tmp / f"{name}.ass"
    ass.write_text(build_ass(words, size, highlight=kit.accent), encoding="utf-8")
    w, h = size
    inputs, chains = [], []
    # A short dip through the theme's background colour at every cut: scenes flow into each
    # other instead of jumping, and the film's length (and so the narration sync) is unchanged.
    dip = float(os.getenv("VIDEO_SCENE_FADE_SECONDS", "0.35"))
    colour = "#" + (kit.primary or "0x0A1628").lower().replace("0x", "")
    for i, clip in enumerate(clips):
        inputs += ["-i", str(clip)]
        seconds = scene_seconds(rows[i])
        fades = ""
        if dip > 0 and seconds > dip * 4:
            fades = (f",fade=t=in:st=0:d={dip:.2f}:color={colour}"
                     f",fade=t=out:st={seconds - dip:.3f}:d={dip:.2f}:color={colour}")
        chains.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=increase:"
                      f"flags=lanczos,crop={w}:{h},setsar=1,fps={video.FPS},format=yuv420p,"
                      f"trim=duration={seconds:.3f},setpts=PTS-STARTPTS{fades}[v{i}]")
    graph = (";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(len(clips)))
             + f"concat=n={len(clips)}:v=1:a=0[cat];[cat]subtitles="
             + video._escape_filter_path(ass) + "[out]")
    visual = tmp / f"{name}-visual.mp4"
    video._run_ffmpeg([*inputs, "-filter_complex", graph, "-map", "[out]", *video.INTERMEDIATE,
                       str(visual)])
    return visual, words, offset


# ---------------- end card ----------------

#: Every video and every Short ends on a card with a QR code to the platform: a viewer on a TV
#: or a second screen scans it, and a Short's viewer gets the address without a link in bio.
#: At least five seconds: the end card carries the full ASCI risk disclosure, which the house
#: rules (claims.md) require on screen for five seconds or more in promotional video.
END_CARD_SECONDS = max(5.0, float(os.getenv("VIDEO_END_CARD_SECONDS", "5.5")))


def end_card_on() -> bool:
    from . import qr

    if os.getenv("VIDEO_END_CARD", "true").strip().lower() in ("0", "false", "no", "off"):
        return False
    if not qr.available():
        log.warning("segno is not installed here: videos end without the QR card")
        return False
    return True


def qr_url(project_id: int) -> str:
    """The platform address the QR opens, tagged so a visit is credited to this video."""
    from . import qr

    return qr.tracked_url("video", f"v{project_id}")


def site_label() -> str:
    from . import qr

    return qr.site_label()


def qr_svg(url: str, box_px: int) -> tuple[str, int]:
    from . import qr

    return qr.svg(url, box_px)


def end_card_props(project_id: int, portrait: bool, *, headline: str = "") -> dict:
    from . import compliance

    unit_box = 520 if portrait else 400
    svg, pad = qr_svg(qr_url(project_id), unit_box)
    return {"headline": headline or os.getenv("VIDEO_END_CARD_HEADLINE", "Try it on VyomQuant"),
            "subhead": os.getenv("VIDEO_END_CARD_SUBHEAD", "Scan to start"),
            "qr_svg": svg, "qr_pad": pad, "site": site_label(),
            "disclaimer": compliance.ASCI_FULL}


def end_card_clip(project, size: tuple[int, int], workdir: Path, kit, theme: str | None,
                  headline: str = "") -> Path:
    """The end card as a clip, cached per project, size and look."""
    from . import looks

    look = looks.THEMES.get(theme or "", {})
    props = end_card_props(project.id, size[1] > size[0], headline=headline)
    key = _hash("endcard", hyperframes.TEMPLATE_VERSION, props, size, END_CARD_SECONDS,
                kit.primary, kit.accent, kit.text_colour, look.get("font", "Inter"))
    out = workdir / f"endcard-{size[0]}x{size[1]}.mp4"
    cached = cache_get(key)
    if cached:
        return storage.fetch_to(cached["key"], out)
    if hyperframes.available()[0]:
        markup = hyperframes.compose(
            "endcard", props, END_CARD_SECONDS, size, primary=kit.primary, accent=kit.accent,
            text=kit.text_colour, font=look.get("font", "Inter"),
            alert=look.get("alert", "0xFF7A6B"), warn=look.get("warn", "0xFBBF24"),
            brand_name=os.getenv("VIDEO_BRAND_NAME", "VyomQuant"))
        hyperframes.render(markup, out)
    else:
        _end_card_still(props, size, out, kit, qr_url(project.id))
    stored = storage.save_path(out, org_id=project.org_id, kind="video", filename=out.name)
    cache_put(key, "endcard", stored.key, {"seconds": END_CARD_SECONDS})
    return out


def _end_card_still(props: dict, size, out: Path, kit, url: str) -> None:
    """Without HyperFrames: the same card drawn with Pillow and held. Still scannable."""
    from PIL import Image, ImageDraw, ImageFont

    from . import qr as qrcode
    from . import video

    w, h = size
    colour = "#" + (kit.primary or "0x0B111B").lower().replace("0x", "")
    img = Image.new("RGB", (w, h), colour)
    side = int(min(w, h) * 0.48)
    code = qrcode.image(url, side)
    img.paste(code, ((w - side) // 2, int(h * 0.30) if h > w else (h - side) // 2))
    draw = ImageDraw.Draw(img)
    font_path = kit.font or ""
    try:
        big = ImageFont.truetype(font_path, int(min(w, h) * 0.06))
        small = ImageFont.truetype(font_path, int(min(w, h) * 0.035))
    except OSError:
        big = small = ImageFont.load_default()
    draw.text((w // 2, int(h * 0.16)), props["headline"], fill="white", font=big, anchor="mm")
    draw.text((w // 2, int(h * 0.30) + side + int(min(w, h) * 0.06) if h > w
               else (h + side) // 2 + int(h * 0.06)), props["site"], fill="white", font=small,
              anchor="mm")
    still = out.with_suffix(".png")
    img.save(still)
    video._run_ffmpeg(["-loop", "1", "-i", str(still), "-t", f"{END_CARD_SECONDS:.2f}",
                       "-vf", f"fps={video.FPS},format=yuv420p", *video.INTERMEDIATE, str(out)])


def append_end_card(visual: Path, narration: Path, card: Path, seconds: float,
                    size: tuple[int, int], tmp: Path, name: str) -> tuple[Path, Path, float]:
    """The film with the end card after its last scene, and the narration padded with silence
    to match (music, if any, runs under the card). Returns (visual, narration, seconds)."""
    from . import video

    w, h = size
    total = seconds + END_CARD_SECONDS
    joined = tmp / f"{name}-with-end.mp4"
    video._run_ffmpeg([
        "-i", str(visual), "-i", str(card), "-filter_complex",
        f"[0:v]setsar=1,fps={video.FPS},format=yuv420p[a];"
        f"[1:v]scale={w}:{h}:flags=lanczos,setsar=1,fps={video.FPS},format=yuv420p,"
        f"trim=duration={END_CARD_SECONDS:.3f},setpts=PTS-STARTPTS[b];"
        f"[a][b]concat=n=2:v=1:a=0[out]", "-map", "[out]", *video.INTERMEDIATE, str(joined)])
    padded = tmp / f"{name}-narration-end.m4a"
    video._run_ffmpeg(["-i", str(narration), "-af", f"apad=whole_dur={total:.3f}",
                       "-c:a", "aac", "-b:a", "160k", str(padded)])
    return joined, padded, total


def render(project) -> tuple[dict, dict]:
    """The render stage for storyboard projects: scenes, assembly, branding, QC."""
    from . import video

    ok, why = video.ffmpeg_available()
    if not ok:
        raise video.StageBlocked(why)
    rows = scenes_of(project.id)
    if not rows or any(not (r.get("audio") or {}).get("key") for r in rows):
        raise video.StageBlocked("Some scenes have no voice yet. Re-run the voiceover stage.")
    size = _size(project)
    from . import looks
    theme = looks.theme_of(project.artefacts)
    kit = _themed_kit(theme)
    style = looks.ai_style_of(project.artefacts)
    looks.CURRENT_AI_STYLE.set("cinematic" if style == "auto" else style)
    gpu_note: dict = {}
    if (music_on() or (ai_footage_ready() and any(r["template"] == "ai_video" for r in rows))):
        gpu_note = need_gpu(project, rows, "video")
    out: dict = {"engine": ENGINE, "theme": theme, "voice": looks.voice_of(project.artefacts),
                 "ai_style": looks.CURRENT_AI_STYLE.get()}
    if gpu_note:
        out["warning"] = gpu_note["gpu_unavailable"]
    started = time.monotonic()
    rendered = reused = 0
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        clips, audios = [], []
        # Music right after the voice, while that GPU is still up: asked for after the scenes
        # (15+ minutes of CPU work), the idle instance had deleted itself and a second one
        # booted just for the bed (seen in production).
        planned = sum(scene_seconds(r) for r in rows) + (END_CARD_SECONDS if end_card_on()
                                                         else 0)
        early_music = music_bed(project, planned, tmp)
        prepare_gpu_work(rows, size, tmp)
        for row in rows:
            clip = render_scene(row, size, tmp, org_id=project.org_id, theme=theme)
            reused += 1 if clip.get("cached") else 0
            rendered += 0 if clip.get("cached") else 1
            q("""UPDATE video_scenes SET clip = %s::jsonb, status = 'rendered', updated_at = now()
                  WHERE id = %s""", (json.dumps(clip), row["id"]))
            row["clip"] = clip
            clips.append(storage.fetch_to(clip["key"], tmp / f"c-{row['id']}.mp4"))
            audios.append(storage.fetch_to(row["audio"]["key"], tmp / f"a-{row['id']}.mp3"))

        visual, words, total = _assemble(rows, clips, audios, size, tmp, "main", kit)
        narration = tmp / "main-narration.m4a"
        cta = kit.cta
        if end_card_on():
            try:
                card = end_card_clip(project, size, tmp, kit, theme)
                visual, narration, total = append_end_card(visual, narration, card, total,
                                                           size, tmp, "main")
                out["end_card"] = {"url": qr_url(project.id), "seconds": END_CARD_SECONDS}
                cta = ""  # the card is the call to action; no strip under the whole film
            except Exception:  # noqa: BLE001 - the film without its card is still the film
                log.exception("end card failed for project %s", project.id)
        srt = tmp / "captions.srt"
        srt.write_text(_srt_from_words(words), encoding="utf-8")
        stored_srt = storage.save_path(srt, org_id=project.org_id, kind="caption",
                                       filename=f"project-{project.id}.srt")
        out["captions"] = {"key": stored_srt.key, "words": len(words), "word_level": True}
        # The caption text itself, so brand validation reads what the subtitle file says rather
        # than inferring it from the narration. Bounded to what a validator needs.
        out["subtitles_text"] = srt.read_text(encoding="utf-8")[:20000]

        logo = video._fetch_brand_asset(kit.logo_asset_id, project.org_id, tmp / "logo",
                                        ("image",))
        music = video._fetch_brand_asset(kit.music_asset_id, project.org_id, tmp / "music",
                                         ("audio",))
        if music is None:
            music = early_music if early_music is not None else music_bed(project, total, tmp)
            out["music"] = "ace-step" if music else "none"
        else:
            out["music"] = "brand"
        disclaimer = video.disclaimer_for(size) if kit.disclaimer_in_video else ""
        mixed = video._mux(visual, narration, tmp / "mixed.mp4", brand_kit=kit, logo=logo,
                           music=music, cta=cta, disclaimer=disclaimer, size=size)
        main = loudness_normalise(mixed, tmp / "main.mp4")
        report = quality_check(main, expected_seconds=total, size=size)
        out["qc"] = report
        if not report["passed"]:
            raise video.StageBlocked("Quality check failed: " + "; ".join(
                c["detail"] for c in report["checks"] if not c["ok"] and c["severity"] == "fail"))
        if project.artefacts.get("brand_promotion"):
            out["verification"] = verify_final(project, rows, clips, main, total,
                                               end_card=bool(out.get("end_card")), tmp=tmp)
        asset = video._store_asset(project, main, kind="video",
                                   filename=f"{video._slug(project)}-main.mp4")
        q("UPDATE video_projects SET main_asset_id = %s WHERE id = %s", (asset["id"], project.id))
        out["main"] = {"asset_id": asset["id"], "bytes": asset["bytes"],
                       "duration_s": float(asset["duration_s"] or 0), "size": list(size)}
        thumb = video._thumbnail(main, tmp / "thumb.jpg", at_seconds=min(2.0, total / 3))
        thumb_asset = video._store_asset(project, thumb, kind="image",
                                         filename=f"{video._slug(project)}-thumb.jpg")
        out["thumbnail"] = {"asset_id": thumb_asset["id"]}
        if size[1] > size[0]:
            q("UPDATE video_projects SET short_asset_ids = array_append(short_asset_ids, %s) "
              "WHERE id = %s AND NOT (%s = ANY(short_asset_ids))",
              (asset["id"], project.id, asset["id"]))
        else:
            out["short"] = _vertical_short(project, rows, tmp, kit, logo, music)
    out["scenes"] = {"total": len(rows), "rendered": rendered, "reused": reused,
                     "seconds": round(time.monotonic() - started, 1)}
    return {"render": out}, {}


#: How alike the final cut's frame and the advertisement scene's own frame must be (centre
#: region, so burned-in captions and the corner logo do not count against the match).
AD_MATCH = float(os.getenv("VIDEO_AD_MATCH", "0.80"))
_AD_REGION = (0.08, 0.12, 0.92, 0.58)


def verify_final(project, rows: list[dict], clips: list[Path], main: Path, total: float, *,
                 end_card: bool, tmp: Path) -> dict:
    """Open the finished file and confirm what the advertisement requires actually rendered.

    * `ad_visual`: a frame of the final cut at the middle of the advertisement scene matches
      that scene's own render -- the advertisement is on screen at its time, not just planned;
    * `end_card_qr`: the end card's QR code, read from the final file, opens the tracked
      platform address;
    * `disclaimer_seconds`: the ASCI disclosure is on screen for at least five seconds (the end
      card carries it in full);
    * `ad_spoken`: the words recognised in the advertisement window name the brand -- checked
      when a speech recogniser is installed, reported as unchecked otherwise.
    Never raises: each check records what it found.
    """
    from . import brand_promotion, media_verify

    result: dict = {}
    ad_index = next((i for i, r in enumerate(rows) if r.get("segment") == "vyomquant_ad"), None)
    start = sum(scene_seconds(r) for r in rows[:ad_index]) if ad_index is not None else 0.0
    length = scene_seconds(rows[ad_index]) if ad_index is not None else 0.0
    if ad_index is None:
        result["ad_visual"] = {"ok": False, "detail": "no advertisement scene"}
    else:
        try:
            mid = start + length * 0.55
            final_frame = media_verify.frame_at(main, mid, tmp / "verify-ad-final.png")
            own_frame = media_verify.frame_at(clips[ad_index], length * 0.55,
                                              tmp / "verify-ad-scene.png")
            score = media_verify.similarity(final_frame, own_frame, box_fraction=_AD_REGION)
            result["ad_visual"] = {"ok": score >= AD_MATCH, "score": round(score, 3),
                                   "at_s": round(mid, 2), "start_s": round(start, 2),
                                   "seconds": round(length, 2),
                                   "detail": f"match {score:.2f} (needs {AD_MATCH:.2f})"}
        except Exception as exc:  # noqa: BLE001 - a failed check is a finding, not a crash
            result["ad_visual"] = {"ok": False, "detail": f"could not inspect ({exc})"}
    if end_card:
        try:
            frame = media_verify.frame_at(main, max(0.0, total - 1.0), tmp / "verify-end.png")
            found = media_verify.decode_qr(frame)
            expected = qr_url(project.id)
            result["end_card_qr"] = {"ok": media_verify.same_destination(found, expected),
                                     "decoded": found or "", "expected": expected,
                                     "detail": "decoded" if found else "no QR code read"}
        except Exception as exc:  # noqa: BLE001
            result["end_card_qr"] = {"ok": False, "detail": f"could not read ({exc})"}
    else:
        result["end_card_qr"] = {"ok": False, "detail": "the end card was not rendered"}
    shown = END_CARD_SECONDS if end_card else 0.0
    result["disclaimer_seconds"] = {"ok": shown >= 5.0, "seconds": shown,
                                    "detail": f"{shown:.1f}s on the end card"}
    if ad_index is not None:
        try:
            heard = media_verify.transcribe(main, start, start + length, tmp)
        except Exception as exc:  # noqa: BLE001
            heard, result["ad_spoken"] = None, {"checked": False, "detail": str(exc)[:200]}
        if heard is not None:
            ok = media_verify.spoken_brand(heard, brand_promotion.brand_name())
            result["ad_spoken"] = {"checked": True, "ok": ok, "transcript": heard[:300],
                                   "detail": "brand heard" if ok else "brand not heard"}
        else:
            result.setdefault("ad_spoken", {"checked": False,
                                            "detail": "no speech recogniser installed"})
    return result


#: Streaming platforms normalise to about -14 LUFS; mastering to it keeps the narration from
#: being turned down (or up, with its noise) by YouTube, Instagram and TikTok.
TARGET_LUFS = float(os.getenv("VIDEO_TARGET_LUFS", "-14"))


def loudness_normalise(source: Path, destination: Path) -> Path:
    """EBU R128 loudness to TARGET_LUFS, true peak -1 dB. The picture is copied, not
    re-encoded, so this costs seconds."""
    from . import video

    try:
        video._run_ffmpeg(["-i", str(source), "-map", "0", "-c:v", "copy", "-c:s", "copy",
                           "-af", f"loudnorm=I={TARGET_LUFS}:TP=-1.0:LRA=11", "-c:a", "aac",
                           "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
                           str(destination)])
        return destination
    except Exception:  # noqa: BLE001 - an unnormalised mix is still a correct video
        log.warning("loudness normalisation failed; keeping the mix as it is", exc_info=True)
        return source


def music_on() -> bool:
    from . import gpumedia

    return os.getenv("VIDEO_AI_MUSIC", "").lower() in ("1", "true", "yes", "on") and \
        gpumedia.available()[0]


def music_bed(project, seconds: float, workdir: Path) -> Path | None:
    """An instrumental bed from ACE-Step 1.5, made once per style and length band and reused,
    looped to the video's length. None when music is off or the GPU is unavailable."""
    if not music_on() or seconds <= 0:
        return None
    from . import gpumedia, video

    style = os.getenv("VIDEO_MUSIC_STYLE", "minimal modern electronic background music, calm, "
                      "warm pads, soft pulse, 100 bpm, no vocals, corporate technology")
    length = min(600.0, max(30.0, seconds))
    key = _hash("music", "ace-step-1.5", style, round(length / 30))
    bed = workdir / f"music-{key[:10]}.wav"
    cached = cache_get(key)
    try:
        if cached:
            storage.fetch_to(cached["key"], bed)
        else:
            info = gpumedia.generate_music(style, bed, seconds=length)
            stored = storage.save_path(bed, org_id=1, kind="audio", filename=bed.name)
            cache_put(key, "music", stored.key, {"style": style, **info})
    except Exception:  # noqa: BLE001 - narration without music is still the video
        log.warning("music generation failed for project %s", project.id, exc_info=True)
        return None
    if seconds <= length:
        return bed
    looped = workdir / "music-looped.wav"
    video._run_ffmpeg(["-stream_loop", "-1", "-i", str(bed), "-t", f"{seconds:.2f}",
                       "-af", f"afade=t=out:st={max(0.0, seconds - 3):.2f}:d=3", str(looped)])
    return looped


def _vertical_short(project, rows, tmp: Path, kit, logo, music) -> dict | None:
    """The opening scenes again at 9:16, up to the Shorts limit: a teaser cut for the
    vertical platforms, from the same voice and the same storyboard."""
    from . import video

    chosen, total = [], 0.0
    # The end card counts towards the Shorts limit.
    limit = video.SHORT_MAX_SECONDS - (END_CARD_SECONDS if end_card_on() else 0)
    for row in rows:
        if total + scene_seconds(row) > limit:
            break
        chosen.append(row)
        total += scene_seconds(row)
    if not chosen or total < 8:
        return None
    try:
        size = video.VERTICAL
        theme = (project.artefacts or {}).get("theme")
        clips = [storage.fetch_to(render_scene(r, size, tmp, org_id=project.org_id,
                                               theme=theme)["key"],
                                  tmp / f"vc-{r['id']}.mp4") for r in chosen]
        audios = [tmp / f"a-{r['id']}.mp3" for r in chosen]
        visual, _words, seconds = _assemble(chosen, clips, audios, size, tmp, "short", kit)
        narration, cta = tmp / "short-narration.m4a", kit.cta
        if end_card_on():
            try:
                card = end_card_clip(project, size, tmp, kit, theme)
                visual, narration, seconds = append_end_card(visual, narration, card, seconds,
                                                             size, tmp, "short")
                cta = ""
            except Exception:  # noqa: BLE001
                log.exception("end card failed for the short of project %s", project.id)
        disclaimer = video.disclaimer_for(size) if kit.disclaimer_in_video else ""
        short = video._mux(visual, narration, tmp / "short.mp4", brand_kit=kit,
                           logo=logo, music=music, cta=cta, disclaimer=disclaimer, size=size)
        asset = video._store_asset(project, short, kind="video",
                                   filename=f"{video._slug(project)}-short.mp4")
        q("UPDATE video_projects SET short_asset_ids = array_append(short_asset_ids, %s) "
          "WHERE id = %s AND NOT (%s = ANY(short_asset_ids))",
          (asset["id"], project.id, asset["id"]))
        return {"asset_id": asset["id"], "duration_s": round(seconds, 2)}
    except Exception:  # noqa: BLE001 - the main cut is the deliverable; the short is a bonus
        log.exception("vertical short failed for project %s", project.id)
        return None


# ---------------- quality check ----------------

def quality_check(path: Path, *, expected_seconds: float, size: tuple[int, int]) -> dict:
    """Checks on the finished file. 'fail' blocks the video from review; 'warn' is shown."""
    from . import video

    checks: list[dict] = []

    def add(name, ok, detail, severity="fail"):
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "severity": severity})

    probe = video.probe_media(path)
    duration = float(probe.get("duration_s") or 0)
    add("video stream", probe.get("video_codec"), f"video codec {probe.get('video_codec')}")
    add("audio stream", probe.get("audio_codec"), f"audio codec {probe.get('audio_codec')}")
    add("resolution", (probe.get("width"), probe.get("height")) == tuple(size),
        f"{probe.get('width')}x{probe.get('height')} (expected {size[0]}x{size[1]})")
    add("length", abs(duration - expected_seconds) <= max(1.5, expected_seconds * 0.03),
        f"{duration:.1f}s (expected {expected_seconds:.1f}s)")
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
             "ebur128=framelog=quiet,silencedetect=n=-45dB:d=2.5", "-vf",
             "blackdetect=d=1.5:pix_th=0.08", "-f", "null", "-"],
            capture_output=True, text=True, timeout=900)
        log_text = result.stderr
        m = re.findall(r"I:\s+(-?[\d.]+) LUFS", log_text)
        if m:
            lufs = float(m[-1])
            add("loudness", -24 <= lufs <= -9, f"{lufs:.1f} LUFS (aim -16 to -14)", "warn")
        # The end card has no narration by design (music, if any, runs under it): a silence
        # that starts there is not a gap in the film.
        card_from = expected_seconds - (END_CARD_SECONDS if end_card_on() else 0) - 0.6
        silences = [st for st in re.findall(r"silence_start: ([\d.]+)", log_text)
                    if float(st) < card_from]
        add("no long silences", not silences,
            f"{len(silences)} silence(s) over 2.5s" if silences else "none", "warn")
        blacks = re.findall(r"black_duration:([\d.]+)", log_text)
        add("no black frames", not blacks,
            f"{len(blacks)} black stretch(es)" if blacks else "none", "warn")
    except Exception as exc:  # noqa: BLE001 - the analysis is advisory
        add("signal analysis", True, f"skipped ({type(exc).__name__})", "warn")
    passed = all(c["ok"] for c in checks if c["severity"] == "fail")
    return {"passed": passed, "checks": checks}


# ---------------- cost ----------------

def cost_summary(project_id: int) -> dict:
    """What this video has cost so far, from the event log, and what was saved by reuse."""
    row = one("""SELECT COALESCE(SUM(cost_usd), 0) AS model_usd,
                        COALESCE(SUM(input_tokens), 0) AS tokens_in,
                        COALESCE(SUM(output_tokens), 0) AS tokens_out,
                        COALESCE(SUM(seconds) FILTER (WHERE stage IN
                            ('voiceover', 'broll', 'render')), 0) AS worker_seconds
                   FROM video_project_events WHERE project_id = %s AND outcome = 'ok'""",
              (project_id,))
    scenes = scenes_of(project_id)
    reused_voice = sum(1 for s in scenes if (s.get("audio") or {}).get("cached"))
    reused_render = sum(1 for s in scenes if (s.get("clip") or {}).get("cached"))
    # The GPU bill is the time the instance is up; synthesis/generation time is the part this
    # video caused (boot and the idle tail are shared by whatever runs in that window).
    gpu_rate = float(os.getenv("GPU_MEDIA_USD_PER_HOUR", os.getenv("VOXCPM_USD_PER_HOUR",
                                                                     "2.2")) or 0)
    gpu_seconds = sum(float((s.get("audio") or {}).get("synth_seconds") or 0) for s in scenes
                      if str((s.get("audio") or {}).get("provider") or "").startswith("voxcpm")
                      and not (s.get("audio") or {}).get("cached"))
    gpu_seconds += sum(float((s.get("clip") or {}).get("gpu_seconds") or 0) for s in scenes
                       if not (s.get("clip") or {}).get("cached"))
    voice_usd = gpu_seconds / 3600 * gpu_rate
    worker_usd = float(row["worker_seconds"]) / 3600 * WORKER_USD_PER_HOUR
    model_usd = float(row["model_usd"])
    return {"model_usd": round(model_usd, 4), "worker_usd": round(worker_usd, 4),
            "voice_usd": round(voice_usd, 4),
            "total_usd": round(model_usd + worker_usd + voice_usd, 4),
            "tokens": int(row["tokens_in"]) + int(row["tokens_out"]),
            "worker_minutes": round(float(row["worker_seconds"]) / 60, 1),
            "scenes": len(scenes), "reused_voice": reused_voice, "reused_render": reused_render}
