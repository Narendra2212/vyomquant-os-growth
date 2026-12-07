"""The public REST API: /api/v1, for other tools to post, read results and reply.

AUTHENTICATION. `Authorization: Bearer vq_...` (or `X-API-Key: vq_...`). Keys are created on
Setup -> API & webhooks, belong to one workspace, and carry scopes:

    read     list destinations, posts, metrics and comments
    write    create posts (they wait for review), upload media, reply to comments
    publish  also approve and schedule what it creates, as the person who made the key

Only a hash of each key is stored. A key acts as the person who created it, inside the
workspace it was created in, and never with more rights than that person has.

ENDPOINTS
    GET  /api/v1/me
    GET  /api/v1/destinations
    GET  /api/v1/posts?status=&limit=
    GET  /api/v1/posts/{id}
    POST /api/v1/posts            {title, body, destination_ids[], asset_ids[], approve, schedule_at}
    GET  /api/v1/posts/{id}/metrics
    POST /api/v1/media            multipart field "file"
    GET  /api/v1/comments?status=&platform=
    POST /api/v1/comments/{id}/reply   {text}
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from .db import one, q

router = APIRouter(prefix="/api/v1", tags=["public-api"])

SCOPES = ("read", "write", "publish")
KEY_PREFIX = "vq_"


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_key(org_id: int, user, name: str, scopes: list[str]) -> tuple[dict, str]:
    """Create a key. Returns (row, key); the key itself is shown once and never stored."""
    scopes = [s for s in SCOPES if s in set(scopes)] or ["read"]
    if "publish" in scopes and "write" not in scopes:
        scopes.insert(1, "write")
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    row = one("""INSERT INTO api_keys (org_id, name, prefix, key_hash, scopes, created_by)
                 VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
              (org_id, (name or "API key").strip()[:80], key[:10], _hash(key), scopes,
               (user or {}).get("id")))
    return row, key


def list_keys(org_id: int) -> list[dict]:
    return q("""SELECT k.*, u.name AS created_by_name FROM api_keys k
             LEFT JOIN users u ON u.id = k.created_by
                 WHERE k.org_id = %s ORDER BY k.revoked_at NULLS FIRST, k.id DESC""", (org_id,))


def revoke_key(org_id: int, key_id: int) -> None:
    q("UPDATE api_keys SET revoked_at = now() WHERE id = %s AND org_id = %s "
      "AND revoked_at IS NULL", (key_id, org_id))


def require_key(authorization: str = Header(default=""), x_api_key: str = Header(default="")):
    """The caller's key, or 401. Named `require_key` so the route audit counts these routes
    as API-key protected."""
    raw = x_api_key.strip()
    if not raw and authorization.lower().startswith("bearer "):
        raw = authorization[7:].strip()
    if not raw.startswith(KEY_PREFIX):
        raise HTTPException(401, "Send an API key as 'Authorization: Bearer vq_...'.")
    key = one("""SELECT k.*, u.id AS user_id, u.email, u.name AS user_name, u.role, u.active
                   FROM api_keys k LEFT JOIN users u ON u.id = k.created_by
                  WHERE k.key_hash = %s""", (_hash(raw),))
    if key is None or key["revoked_at"] is not None:
        raise HTTPException(401, "This API key is not valid or has been revoked.")
    if not key.get("active"):
        raise HTTPException(401, "The person who created this key no longer has access.")
    q("UPDATE api_keys SET last_used_at = now() WHERE id = %s "
      "AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')", (key["id"],))
    return key


def _need(key: dict, scope: str) -> None:
    if scope not in (key.get("scopes") or []):
        raise HTTPException(403, f"This API key does not have the '{scope}' scope.")


def _actor(key: dict) -> dict:
    """The key's creator, acting inside the key's workspace."""
    return {"id": key["user_id"], "email": key["email"], "name": key["user_name"],
            "role": key["role"], "org_id": key["org_id"]}


def _target_out(t: dict) -> dict:
    return {"id": t["id"], "platform": t["platform"], "destination_id": t.get("destination_id"),
            "status": t["status"], "scheduled_at": t.get("scheduled_at"),
            "published_at": t.get("published_at"), "external_post_id": t.get("external_post_id"),
            "url": t.get("external_url"), "error": t.get("last_error") or None}


def _post_out(item: dict) -> dict:
    from . import publishing
    return {"id": item["id"], "title": item["title"], "body": item["body"],
            "status": item["status"], "created_at": item["created_at"],
            "scheduled_at": item.get("scheduled_at"),
            "targets": [_target_out(t) for t in publishing.targets_of(item["id"])]}


@router.get("/me")
def me(key=Depends(require_key)):
    from . import orgs
    return {"workspace": {"id": key["org_id"], "name": orgs.org_name(key["org_id"])},
            "key": {"id": key["id"], "name": key["name"], "scopes": key["scopes"]},
            "acting_as": {"name": key["user_name"], "role": key["role"]}}


@router.get("/destinations")
def destinations(key=Depends(require_key)):
    _need(key, "read")
    from . import social
    return {"data": [{"id": d["id"], "platform": d["platform"], "name": d["destination_name"],
                      "identifier": d["external_destination_id"], "status": d["status"],
                      "type": d.get("destination_type")}
                     for d in social.list_destinations(key["org_id"])]}


@router.get("/posts")
def list_posts(key=Depends(require_key), status: str = "", limit: int = 20):
    _need(key, "read")
    rows = q("""SELECT * FROM social_content_items WHERE org_id = %s
                  AND (%s = '' OR status = %s) ORDER BY id DESC LIMIT %s""",
             (key["org_id"], status, status, max(1, min(limit, 100))))
    return {"data": [_post_out(r) for r in rows]}


def _item(key: dict, post_id: int) -> dict:
    from . import publishing
    item = publishing.get_item(post_id, key["org_id"])
    if item is None:
        raise HTTPException(404, "No such post in this workspace.")
    return item


@router.get("/posts/{post_id}")
def get_post(post_id: int, key=Depends(require_key)):
    _need(key, "read")
    return _post_out(_item(key, post_id))


class NewPost(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    body: str = Field("", max_length=20000)
    destination_ids: list[int] = Field(..., min_length=1, max_length=50)
    asset_ids: list[int] = Field(default_factory=list, max_length=10)
    approve: bool = False
    schedule_at: datetime | None = None


@router.post("/posts", status_code=201)
def create_post(payload: NewPost, key=Depends(require_key)):
    _need(key, "write")
    from . import publishing, social
    if (payload.approve or payload.schedule_at) and "publish" not in key["scopes"]:
        raise HTTPException(403, "Approving or scheduling needs the 'publish' scope.")
    dests = q("SELECT id, platform FROM social_destinations WHERE org_id = %s AND id = ANY(%s)",
              (key["org_id"], payload.destination_ids))
    if len(dests) != len(set(payload.destination_ids)):
        raise HTTPException(400, "A destination id does not exist in this workspace.")
    if payload.asset_ids:
        owned = q("SELECT id FROM media_assets WHERE org_id = %s AND id = ANY(%s)",
                  (key["org_id"], payload.asset_ids))
        if len(owned) != len(set(payload.asset_ids)):
            raise HTTPException(400, "An asset id does not exist in this workspace.")
    actor = _actor(key)
    item = publishing.create_item(
        org_id=key["org_id"], creator=actor, title=payload.title, body=payload.body,
        platforms=[], asset_id=payload.asset_ids[0] if payload.asset_ids else None,
        note=f"Created through the API with key '{key['name']}'.",
        destinations=[{"destination_id": d["id"], "platform": d["platform"]} for d in dests])
    if len(payload.asset_ids) > 1:
        social.set_assets(item["id"], key["org_id"], payload.asset_ids)
    if payload.approve:
        publishing.approve(item["id"], actor, mode="bulk",
                           note=f"Approved through the API with key '{key['name']}'.")
        if payload.schedule_at:
            publishing.schedule(item["id"], actor, when=payload.schedule_at)
    return _post_out(_item(key, item["id"]))


@router.get("/posts/{post_id}/metrics")
def post_metrics(post_id: int, key=Depends(require_key)):
    _need(key, "read")
    from . import publishing, social
    _item(key, post_id)
    out = []
    for t in publishing.targets_of(post_id):
        m = social.latest_metrics(t["id"])
        out.append({"target_id": t["id"], "platform": t["platform"],
                    "collected_at": (m or {}).get("collected_at"),
                    "available": bool(m and m.get("available")),
                    "metrics": (m or {}).get("metrics") or {}})
    return {"data": out}


@router.post("/media", status_code=201)
async def upload_media(request: Request, key=Depends(require_key)):
    _need(key, "write")
    from . import media
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile) or not (upload.filename or "").strip():
        raise HTTPException(400, "Send the file as multipart form field 'file'.")
    asset = media.store_upload(upload, org_id=key["org_id"], uploader_id=key["user_id"],
                               origin="upload")
    return {"id": asset["id"], "kind": asset["kind"], "filename": asset["filename"],
            "bytes": asset["bytes"], "mime": asset["mime"]}


@router.get("/comments")
def comments(key=Depends(require_key), status: str = "", platform: str = "", limit: int = 50):
    _need(key, "read")
    from .social import inbox
    return {"data": [inbox.public(c) for c in inbox.list_comments(
        key["org_id"], status=status, platform=platform, limit=limit)]}


class ReplyIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=5000)


@router.post("/comments/{comment_id}/reply")
def reply(comment_id: int, payload: ReplyIn, key=Depends(require_key)):
    _need(key, "write")
    from . import connectors
    from .social import inbox
    try:
        sent = inbox.reply(key["org_id"], comment_id, payload.text, key["user_id"])
    except connectors.ConnectorError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"sent": True, "reply": sent}
