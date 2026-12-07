"""Communities: find the places you belong to, and choose which ones to post in.

    Reddit    the subreddits the connected account has joined (`/subreddits/mine/subscriber`,
              needs the `mysubreddits` scope; reconnect Reddit once if it was connected before)
    Discord   every text and announcement channel in the servers the bot has been added to,
              plus the invite link to send a server's admins so they can add it
    X         Communities by link (x.com/i/communities/<id>); X's API has no "my communities"
              list, so you paste the ones you are in

Nothing here posts anything. Each community you tick becomes an ordinary destination: it is
verified, needs a manager's posting confirmation, and follows the destination's rules.

WHY THERE IS NO "POST TO ALL MY COMMUNITIES" BUTTON.

Reddit's spam policy suspends accounts that put the same post in many subreddits, so a Reddit
item is capped at REDDIT_MAX_SUBREDDITS_PER_POST (3) per 24 hours (see reddit.fan_out_block).
Discord forbids automating a personal account ("self-bots"), so a Discord server is reachable
only once its admins add the bot or give you a channel webhook. Choosing communities one by one
is what keeps the account that posts alive.
"""
from __future__ import annotations

import re
import urllib.parse

from .. import connectors
from ..db import q

DISCORD_API = "https://discord.com/api/v10"
#: View Channel, Send Messages, Embed Links, Attach Files, Read Message History.
DISCORD_PERMISSIONS = 1024 + 2048 + 16384 + 32768 + 65536


def existing(org_id: int, platform: str) -> set[str]:
    return {str(r["external_destination_id"]).lower() for r in q(
        "SELECT external_destination_id FROM social_destinations WHERE org_id = %s "
        "AND platform = %s", (org_id, platform))}


# ------------------------------------------------------------------------------------- Reddit

def reddit_joined(org_id: int, limit: int = 300) -> list[dict]:
    from . import reddit
    try:
        token = reddit._token(org_id)
    except connectors.ConnectorError as exc:
        raise connectors.ConnectorError(
            f"Reddit is not connected ({exc}). Connect it on Setup → Reddit first.") from None
    headers = {"Authorization": f"Bearer {token}",
               "User-Agent": connectors._env("REDDIT_USER_AGENT") or "vyomquant-growth/1.0"}
    out, after = [], ""
    while len(out) < limit:
        url = "https://oauth.reddit.com/subreddits/mine/subscriber?limit=100" + (
            f"&after={urllib.parse.quote(after)}" if after else "")
        try:
            data = connectors._json_request(url, platform="Reddit", timeout=60, headers=headers)
        except connectors.ConnectorError as exc:
            raise connectors.ConnectorError(
                f"Reddit would not list your communities ({exc}). If Reddit was connected "
                "before this feature, press Reconnect on Setup → Reddit to grant the "
                "'mysubreddits' permission.") from None
        listing = data.get("data") or {}
        for child in listing.get("children") or []:
            d = child.get("data") or {}
            if d.get("subreddit_type") == "user":
                continue
            out.append({"identifier": d.get("display_name") or "",
                        "name": d.get("display_name_prefixed") or "",
                        "members": int(d.get("subscribers") or 0),
                        "detail": (d.get("public_description") or "")[:160],
                        "nsfw": bool(d.get("over18")),
                        "submission_type": d.get("submission_type") or ""})
        after = listing.get("after") or ""
        if not after:
            break
    return sorted(out, key=lambda r: -r["members"])


# ------------------------------------------------------------------------------------ Discord

def _discord(path: str) -> object:
    token = connectors._env("DISCORD_BOT_TOKEN")
    if not token:
        raise connectors.ConnectorError(
            "No Discord bot is configured. Create one at discord.com/developers → Applications "
            "→ Bot, and save its token as DISCORD_BOT_TOKEN on Setup → Discord.")
    from . import rest
    body = rest.call(f"{DISCORD_API}{path}", headers={"Authorization": f"Bot {token}"},
                     label="Discord", timeout=30).body
    # rest.call wraps a JSON array as {"data": [...]}; an object comes back as itself.
    return body["data"] if set(body) == {"data"} and isinstance(body["data"], list) else body


def discord_invite_url() -> str:
    app = _discord("/oauth2/applications/@me")
    app_id = (app or {}).get("id") if isinstance(app, dict) else None
    if not app_id:
        raise connectors.ConnectorError("Discord did not return the bot's application id.")
    return ("https://discord.com/oauth2/authorize?" + urllib.parse.urlencode(
        {"client_id": app_id, "scope": "bot", "permissions": str(DISCORD_PERMISSIONS)}))


def discord_channels() -> list[dict]:
    out = []
    for guild in _discord("/users/@me/guilds") or []:
        try:
            channels = _discord(f"/guilds/{guild['id']}/channels") or []
        except connectors.ConnectorError:
            continue
        for ch in channels:
            if ch.get("type") not in (0, 5):          # text, announcement
                continue
            out.append({"identifier": str(ch["id"]),
                        "name": f"{guild.get('name')} › #{ch.get('name')}",
                        "members": 0,
                        "detail": "announcement channel" if ch.get("type") == 5 else "",
                        "guild": guild.get("name") or ""})
    return out


# ------------------------------------------------------------------------------------------ X

_X_ID = re.compile(r"(?:communities/)?(\d{5,25})")


def x_communities_from_text(text: str) -> list[dict]:
    """Community ids from pasted links or ids, one per line."""
    seen, out = set(), []
    for line in (text or "").splitlines():
        m = _X_ID.search(line.strip())
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append({"identifier": m.group(1), "name": f"X Community {m.group(1)}",
                        "members": 0, "detail": line.strip()[:160]})
    return out


def x_community_name(org_id: int, community_id: str) -> str:
    from . import x
    try:
        token = connectors._x_token(org_id)
        data = connectors._json_request(
            f"{x.API_BASE}/communities/{community_id}?community.fields=name,member_count",
            platform="X", timeout=30, headers={"Authorization": f"Bearer {token}"})
        return str((data.get("data") or {}).get("name") or "")
    except connectors.ConnectorError:
        return ""


# ------------------------------------------------------------------------------------- import

#: platform -> (destination type, connection mode)
KINDS = {"reddit": ("subreddit", "api"), "discord": ("channel", "bot"), "x": ("group", "api")}


def add(org_id: int, user, platform: str, chosen: list[tuple[str, str]], *,
        confirm: bool) -> list[str]:
    """Turn ticked communities into destinations. Returns one outcome line per community."""
    from .. import pipeline
    if platform not in KINDS:
        raise ValueError("Unknown platform.")
    kind, mode = KINDS[platform]
    have = existing(org_id, platform)
    lines = []
    for identifier, name in chosen[:50]:
        if identifier.lower() in have:
            lines.append(f"{name}: already a destination.")
            continue
        if platform == "x" and (not name or name.startswith("X Community ")):
            name = x_community_name(org_id, identifier) or name
        try:
            outcome = pipeline.add_destination(
                org_id, user, platform, place=identifier, name=name, kind=kind, mode=mode,
                confirm=confirm, source="communities import",
                metadata={"community_id": identifier} if platform == "x" else None)
        except Exception as exc:  # noqa: BLE001 - one bad community must not stop the rest
            outcome = f"could not be added: {exc}"
        lines.append(f"{name}: {outcome}")
    return lines
