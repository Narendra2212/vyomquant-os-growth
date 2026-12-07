"""WhatsApp Channels and TradingView Ideas: generated, approved, and posted by a person.

WHY THESE TWO ARE MANUAL, STATED PLAINLY SO NOBODY BUILDS A WORKAROUND.

**WhatsApp Channels have no publishing API.** The WhatsApp Business Platform (Cloud API) sends
*messages to people who opted in*; it cannot post an update to a Channel. Automating a Channel
means driving WhatsApp Web with a headless browser or an unofficial library, which breaches
WhatsApp's terms and gets the number banned -- the number the company's support also runs on.

**TradingView has no public API for publishing Ideas.** Its documented APIs are the charting
library, broker integration and webhooks *out of* alerts. Posting an Idea by browser automation
breaches its house rules, and TradingView moderates Ideas by hand: an account that looks
automated loses the ability to publish at all.

So both are destinations whose content is generated, compliance-checked and approved like any
other, and whose last step is a person pasting a prepared pack. The provider is registered so the
dashboard can say exactly this, and its `readiness()` is false so `social.register()` keeps it out
of `publishing.CONNECTORS` -- the same rule that keeps Reddit's manual mode from ever being
automated. `/admin/social/export/<target>` renders the pack.
"""
from __future__ import annotations

from .. import connectors
from . import Provider, Readiness, Verdict, pre_publish_block

WHATSAPP_NOTE = ("WhatsApp Channels have no publishing API (the Cloud API messages opted-in "
                 "people; it cannot post to a Channel), and browser automation breaches "
                 "WhatsApp's terms. Content is generated and approved here, then posted by hand "
                 "from the manual export.")
TRADINGVIEW_NOTE = ("TradingView has no public API for publishing Ideas, and automated posting "
                    "breaches its house rules. Ideas are generated and approved here, then "
                    "posted by hand from the manual export with a chart attached.")


def _readiness(note: str):
    return lambda: Readiness(ok=False, mode="manual", detail=note)


def _refuse(note: str):
    def publish(target: dict, dest: dict | None = None) -> dict:
        return {"error": f"{note} Open /admin/social/export/{target['id']}."}
    return publish


def _verify(note: str):
    def verify(dest: dict) -> Verdict:
        # There is no credential to check. The destination is "active" in the sense the gate
        # needs -- a person has confirmed it is ours -- and the detail says how it is posted.
        return Verdict(status="active", detail=note, permissions=("manual",))
    return verify


def _pack(platform: str, submit_url: str, note: str):
    def pack(target: dict, dest: dict | None) -> dict:
        warnings = [note]
        if dest is not None:
            blocked = pre_publish_block(target, dest)
            if blocked:
                warnings.append(blocked)
        asset = connectors._asset_of(target)
        url = submit_url
        if platform == "whatsapp" and dest and dest.get("external_destination_id"):
            ident = str(dest["external_destination_id"]).strip()
            url = ident if ident.startswith("https://") else url
        return {
            "mode": "manual", "subreddit": (dest or {}).get("destination_name") or platform,
            "submit_url": url, "title": (target.get("title") or "").strip(),
            "body": (target.get("body") or "").strip(),
            "media": ({"filename": asset["filename"], "kind": asset["kind"],
                       "bytes": asset.get("bytes")} if asset else None),
            "rules_url": (dest or {}).get("rules_url") or "",
            "guidelines": (dest or {}).get("guidelines") or "",
            "promotional_allowed": bool((dest or {}).get("promotional_allowed")),
            "requires_moderator_approval": bool((dest or {}).get("requires_moderator_approval")),
            "min_hours_between_posts": int((dest or {}).get("min_hours_between_posts") or 0),
            "last_posted_at": (dest or {}).get("last_posted_at"),
            "warnings": warnings,
        }
    return pack


whatsapp_pack = _pack("whatsapp", "https://web.whatsapp.com/", WHATSAPP_NOTE)
tradingview_pack = _pack("tradingview", "https://www.tradingview.com/chart/", TRADINGVIEW_NOTE)

WHATSAPP = Provider(key="whatsapp", label="WhatsApp Channel", publish=_refuse(WHATSAPP_NOTE),
                    verify=_verify(WHATSAPP_NOTE), readiness=_readiness(WHATSAPP_NOTE),
                    metrics=None, modes=("manual",), many_destinations=True)
TRADINGVIEW = Provider(key="tradingview", label="TradingView Ideas",
                       publish=_refuse(TRADINGVIEW_NOTE), verify=_verify(TRADINGVIEW_NOTE),
                       readiness=_readiness(TRADINGVIEW_NOTE), metrics=None, modes=("manual",),
                       many_destinations=True)
