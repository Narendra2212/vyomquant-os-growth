"""Engagement on posts this app published: read their comments, reply, repost.

One adapter per platform, each written against that platform's official API and each reusing
the connector's own credential resolution, so a reply goes out from exactly the account and
token the post went out from. The comments inbox, the plugs and the public API all call the
three functions at the bottom (`comments`, `reply`, `repost`) and never a platform directly.

WHAT EACH PLATFORM OFFERS, AND WHAT IT DOES NOT.

    platform   read comments   reply   repost
    x          yes (search)    yes     yes (retweet)
    bluesky    yes             yes     yes
    mastodon   yes             yes     yes (boost)
    reddit     yes             yes     no   -- Reddit has no repost; a crosspost is a new post
    facebook   yes             yes     no   -- a Page sharing its own post is not offered by Graph
    instagram  yes             yes     no
    threads    yes             yes     yes
    youtube    yes             yes     no
    telegram   no              yes     no   -- bots only see replies through their own updates
                                              feed, which this app does not run

Anything else (LinkedIn, TikTok, Pinterest, Discord, Dev.to) answers `Unsupported` with a
sentence, rather than pretending: those APIs either do not expose comments to this kind of app
or require a product approval this app does not assume.

X's recent search needs a paid X API tier. On a tier without it, reading comments reports that
plainly; replying and reposting still work.
"""
from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field

from .. import connectors
from ..db import one
from . import destination_of, posts_of, rest


class Unsupported(connectors.ConnectorError):
    """This platform does not offer the action to this app."""


@dataclass(frozen=True, slots=True)
class Comment:
    external_id: str
    author: str
    body: str
    created_at: str = ""
    author_handle: str = ""
    parent_id: str = ""
    url: str = ""
    extra: dict = field(default_factory=dict)


def _post_ids(target: dict) -> list[str]:
    ids = [p["provider_post_id"] for p in posts_of(target["id"]) if p.get("provider_post_id")]
    if not ids and target.get("external_post_id"):
        ids = [str(target["external_post_id"])]
    return ids


def _post_meta(target: dict) -> dict:
    rows = posts_of(target["id"])
    return dict((rows[0].get("response_metadata") or {})) if rows else {}


def _head(target: dict) -> str:
    ids = _post_ids(target)
    if not ids:
        raise connectors.ConnectorError("No published post id is recorded for this target.")
    return ids[0]


# ------------------------------------------------------------------------------------------ X

def _x(target: dict) -> tuple[str, dict]:
    from . import x
    dest = destination_of(target)
    return connectors._x_token(target.get("org_id")), x._account_of(target, dest)


def _x_get(url: str, token: str) -> dict:
    return connectors._json_request(url, platform="X", timeout=60,
                                    headers={"Authorization": f"Bearer {token}"})


def x_comments(target: dict) -> list[Comment]:
    from . import x
    head = _head(target)
    token, _ = _x(target)
    query = urllib.parse.quote(f"conversation_id:{head}")
    try:
        data = _x_get(f"{x.API_BASE}/tweets/search/recent?query={query}&max_results=100"
                      "&tweet.fields=author_id,created_at,in_reply_to_user_id,referenced_tweets"
                      "&expansions=author_id&user.fields=username,name", token)
    except connectors.ConnectorError as exc:
        raise connectors.ConnectorError(
            f"X did not allow reading replies ({exc}). Reading replies needs an X API tier with "
            "recent search; replying and reposting still work.") from None
    users = {u["id"]: u for u in (data.get("includes") or {}).get("users") or []}
    own = set(_post_ids(target))
    out = []
    for row in data.get("data") or []:
        if row["id"] in own:
            continue
        user = users.get(row.get("author_id"), {})
        parent = next((r["id"] for r in row.get("referenced_tweets") or []
                       if r.get("type") == "replied_to"), "")
        out.append(Comment(external_id=row["id"], author=user.get("name") or "",
                           author_handle=user.get("username") or "", body=row.get("text") or "",
                           created_at=row.get("created_at") or "", parent_id=parent,
                           url=f"https://x.com/i/web/status/{row['id']}"))
    return out


def x_reply(target: dict, text: str, parent_id: str = "") -> dict:
    from . import x
    token, account = _x(target)
    post_id = x._send(text, reply_to=parent_id or _head(target), token=token, timeout=60,
                      account=account)
    return {"id": post_id, "url": x._url(post_id)}


def x_repost(target: dict) -> dict:
    from . import x
    token, _ = _x(target)
    me = (_x_get(f"{x.API_BASE}/users/me", token).get("data") or {}).get("id")
    if not me:
        raise connectors.ConnectorError("X did not say which account this token belongs to.")
    connectors._json_request(
        f"{x.API_BASE}/users/{me}/retweets", method="POST",
        data=json.dumps({"tweet_id": _head(target)}).encode(), platform="X", timeout=60,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    return {"id": _head(target), "url": x._url(_head(target))}


# ------------------------------------------------------------------------------------ Bluesky

def _bsky(target: dict) -> dict:
    from . import bluesky
    dest = destination_of(target)
    return bluesky._session(bluesky._identifier(dest), bluesky._password(dest))


def _bsky_ref(target: dict, session: dict, uri: str = "") -> dict:
    from . import bluesky
    uri = uri or _head(target)
    data = rest.call(bluesky._xrpc("app.bsky.feed.getPosts") + "?uris="
                     + urllib.parse.quote(uri, safe=""),
                     headers={"Authorization": f"Bearer {session['jwt']}"},
                     label="Bluesky").body
    post = (data.get("posts") or [{}])[0]
    if not post.get("cid"):
        raise connectors.ConnectorError("Bluesky could not find that post.")
    record = post.get("record") or {}
    root = ((record.get("reply") or {}).get("root")) or {"uri": post["uri"], "cid": post["cid"]}
    return {"uri": post["uri"], "cid": post["cid"], "root": root}


def bluesky_comments(target: dict) -> list[Comment]:
    from . import bluesky
    session = _bsky(target)
    data = rest.call(bluesky._xrpc("app.bsky.feed.getPostThread") + "?depth=6&uri="
                     + urllib.parse.quote(_head(target), safe=""),
                     headers={"Authorization": f"Bearer {session['jwt']}"},
                     label="Bluesky").body
    out: list[Comment] = []

    def walk(node: dict, parent: str) -> None:
        for child in node.get("replies") or []:
            post = child.get("post") or {}
            author = post.get("author") or {}
            if post.get("uri") and author.get("did") != session["did"]:
                rkey = post["uri"].rsplit("/", 1)[-1]
                out.append(Comment(
                    external_id=post["uri"], author=author.get("displayName") or "",
                    author_handle=author.get("handle") or "",
                    body=(post.get("record") or {}).get("text") or "",
                    created_at=(post.get("record") or {}).get("createdAt") or "",
                    parent_id=parent,
                    url=f"https://bsky.app/profile/{author.get('handle')}/post/{rkey}"))
            walk(child, post.get("uri") or parent)

    walk(data.get("thread") or {}, _head(target))
    return out


def bluesky_reply(target: dict, text: str, parent_id: str = "") -> dict:
    from datetime import datetime, timezone

    from . import bluesky
    session = _bsky(target)
    parent = _bsky_ref(target, session, parent_id)
    record = {"$type": "app.bsky.feed.post", "text": text[:300],
              "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
              "facets": bluesky._facets(text[:300]),
              "reply": {"root": parent["root"],
                        "parent": {"uri": parent["uri"], "cid": parent["cid"]}}}
    created = rest.call(bluesky._xrpc("com.atproto.repo.createRecord"), method="POST",
                        headers={"Authorization": f"Bearer {session['jwt']}"},
                        json_body={"repo": session["did"], "collection": "app.bsky.feed.post",
                                   "record": record}, label="Bluesky").body
    uri = str(created.get("uri") or "")
    return {"id": uri,
            "url": f"https://bsky.app/profile/{session['handle']}/post/{uri.rsplit('/', 1)[-1]}"}


def bluesky_repost(target: dict) -> dict:
    from datetime import datetime, timezone

    from . import bluesky
    session = _bsky(target)
    ref = _bsky_ref(target, session)
    rest.call(bluesky._xrpc("com.atproto.repo.createRecord"), method="POST",
              headers={"Authorization": f"Bearer {session['jwt']}"},
              json_body={"repo": session["did"], "collection": "app.bsky.feed.repost",
                         "record": {"$type": "app.bsky.feed.repost",
                                    "subject": {"uri": ref["uri"], "cid": ref["cid"]},
                                    "createdAt": datetime.now(timezone.utc).isoformat()
                                    .replace("+00:00", "Z")}}, label="Bluesky")
    return {"id": ref["uri"], "url": target.get("external_url") or ""}


# ----------------------------------------------------------------------------------- Mastodon

def _masto(target: dict) -> tuple[str, dict]:
    from . import mastodon
    dest = destination_of(target)
    base = _post_meta(target).get("instance") or mastodon.base_url(dest)
    return base, mastodon._auth(mastodon._token(dest))


def mastodon_comments(target: dict) -> list[Comment]:
    base, auth = _masto(target)
    data = rest.call(f"{base}/api/v1/statuses/{_head(target)}/context", headers=auth,
                     label="Mastodon").body
    me = rest.call(f"{base}/api/v1/accounts/verify_credentials", headers=auth,
                   label="Mastodon").body.get("id")
    out = []
    for s in data.get("descendants") or []:
        account = s.get("account") or {}
        if account.get("id") == me:
            continue
        out.append(Comment(external_id=str(s["id"]), author=account.get("display_name") or "",
                           author_handle=account.get("acct") or "",
                           body=_strip_html(s.get("content") or ""),
                           created_at=s.get("created_at") or "",
                           parent_id=str(s.get("in_reply_to_id") or ""), url=s.get("url") or ""))
    return out


def mastodon_reply(target: dict, text: str, parent_id: str = "") -> dict:
    base, auth = _masto(target)
    created = rest.call(f"{base}/api/v1/statuses", method="POST", headers=auth,
                        json_body={"status": text, "in_reply_to_id": parent_id or _head(target)},
                        label="Mastodon").body
    return {"id": str(created.get("id") or ""), "url": created.get("url") or ""}


def mastodon_repost(target: dict) -> dict:
    base, auth = _masto(target)
    rest.call(f"{base}/api/v1/statuses/{_head(target)}/reblog", method="POST", headers=auth,
              json_body={}, label="Mastodon")
    return {"id": _head(target), "url": target.get("external_url") or ""}


# ------------------------------------------------------------------------------------- Reddit

def _reddit(target: dict) -> dict:
    from . import reddit
    if reddit.mode() != "api":
        raise Unsupported("Reddit is not in API mode, so nothing can be read or sent there "
                          "automatically.")
    return {"Authorization": f"Bearer {reddit._token(target.get('org_id'))}",
            "User-Agent": connectors._env("REDDIT_USER_AGENT") or "vyomquant-growth/1.0"}


def _thing(post_id: str) -> str:
    return post_id if post_id.startswith("t3_") or post_id.startswith("t1_") else f"t3_{post_id}"


def reddit_comments(target: dict) -> list[Comment]:
    headers = _reddit(target)
    article = _thing(_head(target))[3:]
    data = rest.call(f"https://oauth.reddit.com/comments/{article}?limit=200",
                     headers=headers, label="Reddit", timeout=60).body.get("data")
    me = connectors._json_request("https://oauth.reddit.com/api/v1/me", platform="Reddit",
                                  timeout=60, headers=headers).get("name")
    out: list[Comment] = []

    def walk(listing: dict) -> None:
        for child in (listing or {}).get("data", {}).get("children") or []:
            if child.get("kind") != "t1":
                continue
            d = child.get("data") or {}
            if d.get("author") != me:
                out.append(Comment(external_id=d.get("name") or "", author=d.get("author") or "",
                                   author_handle=d.get("author") or "", body=d.get("body") or "",
                                   created_at=str(d.get("created_utc") or ""),
                                   parent_id=d.get("parent_id") or "",
                                   url="https://reddit.com" + (d.get("permalink") or "")))
            if isinstance(d.get("replies"), dict):
                walk(d["replies"])

    if isinstance(data, list) and len(data) > 1:
        walk(data[1])
    return out


def reddit_reply(target: dict, text: str, parent_id: str = "") -> dict:
    headers = _reddit(target)
    parsed = connectors._json_request(
        "https://oauth.reddit.com/api/comment", method="POST", platform="Reddit", timeout=60,
        data=urllib.parse.urlencode({"api_type": "json", "text": text,
                                     "thing_id": parent_id or _thing(_head(target))}).encode(),
        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    errors = (parsed.get("json") or {}).get("errors") or []
    if errors:
        raise connectors.ConnectorError(f"Reddit refused the comment: {errors}")
    things = ((parsed.get("json") or {}).get("data") or {}).get("things") or [{}]
    data = things[0].get("data") or {}
    return {"id": data.get("name") or "", "url": "https://reddit.com" + (data.get("permalink") or "")}


# ------------------------------------------------------------------------- Facebook/Instagram

def _graph(target: dict, module: str) -> str:
    import importlib
    mod = importlib.import_module(f".{module}", __package__)
    return mod._token(destination_of(target))


def _graph_comments(target: dict, module: str, fields: str, *, host_url) -> list[Comment]:
    from . import meta
    token = _graph(target, module)
    data = meta.request(host_url(f"{_head(target)}/comments"),
                        params={"fields": fields, "limit": "100"}, token=token)
    out = []
    for c in data.get("data") or []:
        who = c.get("from") or {}
        out.append(Comment(external_id=str(c.get("id")),
                           author=who.get("name") or c.get("username") or "",
                           author_handle=c.get("username") or who.get("id") or "",
                           body=c.get("message") or c.get("text") or "",
                           created_at=c.get("created_time") or c.get("timestamp") or "",
                           url=c.get("permalink_url") or ""))
    return out


def facebook_comments(target: dict) -> list[Comment]:
    from . import meta
    return _graph_comments(target, "facebook", "id,from,message,created_time,permalink_url",
                           host_url=meta.graph_url)


def instagram_comments(target: dict) -> list[Comment]:
    from . import meta
    return _graph_comments(target, "instagram", "id,username,text,timestamp",
                           host_url=meta.graph_url)


def facebook_reply(target: dict, text: str, parent_id: str = "") -> dict:
    from . import meta
    created = meta.request(meta.graph_url(f"{parent_id or _head(target)}/comments"),
                           method="POST", form={"message": text},
                           token=_graph(target, "facebook"))
    return {"id": str(created.get("id") or ""), "url": ""}


def instagram_reply(target: dict, text: str, parent_id: str = "") -> dict:
    from . import meta
    token = _graph(target, "instagram")
    path = f"{parent_id}/replies" if parent_id else f"{_head(target)}/comments"
    created = meta.request(meta.graph_url(path), method="POST", form={"message": text},
                           token=token)
    return {"id": str(created.get("id") or ""), "url": ""}


# ------------------------------------------------------------------------------------ Threads

def threads_comments(target: dict) -> list[Comment]:
    from . import meta
    token = _graph(target, "threads")
    data = meta.request(meta.threads_url(f"{_head(target)}/replies"),
                        params={"fields": "id,text,username,timestamp,permalink,is_reply_owned_by_me"},
                        token=token)
    return [Comment(external_id=str(r.get("id")), author=r.get("username") or "",
                    author_handle=r.get("username") or "", body=r.get("text") or "",
                    created_at=r.get("timestamp") or "", url=r.get("permalink") or "")
            for r in data.get("data") or [] if not r.get("is_reply_owned_by_me")]


def _threads_user(target: dict) -> str:
    uid = _post_meta(target).get("threads_user_id")
    if uid:
        return str(uid)
    from . import meta
    return str(meta.request(meta.threads_url("me"), params={"fields": "id"},
                            token=_graph(target, "threads")).get("id") or "")


def threads_reply(target: dict, text: str, parent_id: str = "") -> dict:
    from . import meta
    token = _graph(target, "threads")
    user = _threads_user(target)
    container = meta.request(meta.threads_url(f"{user}/threads"), method="POST",
                             form={"media_type": "TEXT", "text": text,
                                   "reply_to_id": parent_id or _head(target)}, token=token)
    published = meta.request(meta.threads_url(f"{user}/threads_publish"), method="POST",
                             form={"creation_id": container.get("id")}, token=token)
    return {"id": str(published.get("id") or ""), "url": ""}


def threads_repost(target: dict) -> dict:
    from . import meta
    meta.request(meta.threads_url(f"{_head(target)}/repost"), method="POST", form={},
                 token=_graph(target, "threads"))
    return {"id": _head(target), "url": target.get("external_url") or ""}


# ------------------------------------------------------------------------------------ YouTube

YT = "https://www.googleapis.com/youtube/v3"


def _yt(target: dict) -> dict:
    from . import youtube
    return {"Authorization": f"Bearer {youtube.access_token(destination_of(target))}"}


def youtube_comments(target: dict) -> list[Comment]:
    data = rest.call(f"{YT}/commentThreads?part=snippet,replies&maxResults=100&videoId="
                     f"{urllib.parse.quote(_head(target))}", headers=_yt(target),
                     label="YouTube").body
    out = []
    for thread in data.get("items") or []:
        top = ((thread.get("snippet") or {}).get("topLevelComment") or {})
        items = [top] + list(((thread.get("replies") or {}).get("comments")) or [])
        for c in items:
            s = c.get("snippet") or {}
            if s.get("authorChannelId", {}).get("value") == s.get("channelId"):
                continue
            out.append(Comment(external_id=str(c.get("id")),
                               author=s.get("authorDisplayName") or "",
                               author_handle=s.get("authorDisplayName") or "",
                               body=s.get("textOriginal") or s.get("textDisplay") or "",
                               created_at=s.get("publishedAt") or "",
                               parent_id=s.get("parentId") or "",
                               url=f"https://www.youtube.com/watch?v={_head(target)}"
                                   f"&lc={c.get('id')}"))
    return out


def youtube_reply(target: dict, text: str, parent_id: str = "") -> dict:
    headers = _yt(target)
    if parent_id:
        body = {"snippet": {"parentId": parent_id.split(".", 1)[0], "textOriginal": text}}
        created = rest.call(f"{YT}/comments?part=snippet", method="POST", headers=headers,
                            json_body=body, label="YouTube").body
    else:
        body = {"snippet": {"videoId": _head(target),
                            "topLevelComment": {"snippet": {"textOriginal": text}}}}
        created = rest.call(f"{YT}/commentThreads?part=snippet", method="POST", headers=headers,
                            json_body=body, label="YouTube").body
    return {"id": str(created.get("id") or ""), "url": ""}


# ----------------------------------------------------------------------------------- Telegram

def telegram_reply(target: dict, text: str, parent_id: str = "") -> dict:
    from . import telegram
    dest = destination_of(target)
    account = one("SELECT * FROM social_accounts WHERE id = %s",
                  (target.get("account_id"),)) if target.get("account_id") else None
    token = telegram.resolve_token(dest, account)
    chat_id = _post_meta(target).get("chat_id") or (dest or {}).get("external_destination_id")
    sent = telegram._call(token, "sendMessage", {
        "chat_id": str(chat_id), "text": text,
        "reply_parameters": json.dumps({"message_id": int(parent_id or _head(target)),
                                        "allow_sending_without_reply": True})})
    return {"id": str((sent or {}).get("message_id") or ""), "url": ""}


# ------------------------------------------------------------------------------------- shared

def _strip_html(text: str) -> str:
    import html
    import re
    return html.unescape(re.sub(r"<[^>]+>", " ", text)).strip()


READERS = {"x": x_comments, "bluesky": bluesky_comments, "mastodon": mastodon_comments,
           "reddit": reddit_comments, "facebook": facebook_comments,
           "instagram": instagram_comments, "threads": threads_comments,
           "youtube": youtube_comments}
REPLIERS = {"x": x_reply, "bluesky": bluesky_reply, "mastodon": mastodon_reply,
            "reddit": reddit_reply, "facebook": facebook_reply, "instagram": instagram_reply,
            "threads": threads_reply, "youtube": youtube_reply, "telegram": telegram_reply}
REPOSTERS = {"x": x_repost, "bluesky": bluesky_repost, "mastodon": mastodon_repost,
             "threads": threads_repost}


def can(action: str, platform: str) -> bool:
    return platform in {"comments": READERS, "reply": REPLIERS, "repost": REPOSTERS}[action]


def _pick(table: dict, platform: str, what: str):
    fn = table.get(platform)
    if fn is None:
        raise Unsupported(f"{what} is not available on {platform} for this app.")
    return fn


def comments(target: dict) -> list[Comment]:
    return _pick(READERS, target["platform"], "Reading comments")(target)


def reply(target: dict, text: str, parent_id: str = "") -> dict:
    """Post `text` under the published post (or under a comment when `parent_id` is given).

    The text passes the same compliance gate as every other post; a refusal raises with the
    gate's reason and nothing is sent.
    """
    from .. import compliance
    text = (text or "").strip()
    if not text:
        raise connectors.ConnectorError("A reply needs some text.")
    checked = compliance.check(text, target["platform"], "content")
    if not checked.ok:
        reasons = "; ".join(f"{b.get('rule')}: {b.get('match')}" for b in checked.blocking)
        raise connectors.ConnectorError(f"The compliance check refused this reply ({reasons}).")
    return _pick(REPLIERS, target["platform"], "Replying")(target, checked.fixed_text or text,
                                                          parent_id)


def repost(target: dict) -> dict:
    return _pick(REPOSTERS, target["platform"], "Reposting")(target)
