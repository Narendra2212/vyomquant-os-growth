"""Public privacy policy, terms of service and data-deletion pages.

Every platform whose API this application posts through asks for these URLs when its developer
app is registered or reviewed: Google (YouTube), TikTok, Pinterest, Meta (Facebook, Instagram,
Threads) and LinkedIn. They describe what *this* application does with a connected account:
post approved content to it, read basic profile information and post statistics, and store the
access token encrypted. They are a starting text for the organisation to review, not legal
advice; the operator name and contact address come from the environment so no personal detail is
hard-coded.

Public on purpose (no sign-in): a reviewer must be able to open them.
"""
from __future__ import annotations

import html
import os

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["legal"])


def _operator() -> str:
    return os.getenv("LEGAL_OPERATOR_NAME", "").strip() or "VyomQuant"


def _contact() -> str:
    return (os.getenv("LEGAL_CONTACT_EMAIL", "").strip() or os.getenv("SMTP_FROM", "").strip()
            or "support@vyomquant.in")


def _updated() -> str:
    return os.getenv("LEGAL_UPDATED", "").strip() or "7 December 2026"


def _page(title: str, body: str) -> HTMLResponse:
    name = html.escape(_operator())
    return HTMLResponse(f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · {name} Growth</title>
<style>body{{font:16px/1.6 system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;
color:#1f2937}}h1{{font-size:28px}}h2{{font-size:19px;margin-top:28px}}
nav a{{margin-right:14px}}.muted{{color:#6b7280}}</style></head><body>
<nav><a href="/legal/privacy">Privacy</a><a href="/legal/terms">Terms</a>
<a href="/legal/data-deletion">Data deletion</a></nav>
<h1>{html.escape(title)}</h1><p class=muted>{name} Growth · last updated {html.escape(_updated())}</p>
{body}</body></html>""")


PLATFORMS = ("YouTube (Google), TikTok, Pinterest, Facebook, Instagram, Threads, LinkedIn, X, "
             "Reddit, Bluesky, Mastodon, Telegram, Discord and Dev.to")


@router.get("/legal/privacy", response_class=HTMLResponse)
def privacy() -> HTMLResponse:
    name, contact = html.escape(_operator()), html.escape(_contact())
    return _page("Privacy policy", f"""
<p>{name} Growth is an internal content tool operated by {name}. It lets the {name} team write,
review and publish posts to social media accounts that {name} owns or manages. It is not offered
to the public, and it does not collect data about people who view those posts.</p>
<h2>What we access when an account is connected</h2>
<ul>
<li>Basic profile information the platform returns on sign-in (account id, display name or
username), so we know which account a token belongs to.</li>
<li>Permission to publish content to that account ({PLATFORMS}), used only to publish posts a
member of our team has approved.</li>
<li>Statistics about posts we published (for example views, likes, comments), where the platform
provides them, to report how our own content performs.</li>
</ul>
<h2>What we store and how</h2>
<p>Access and refresh tokens are stored encrypted (Fernet / AES) in our database and are never
shown in the interface or written to logs. Posts, media and post statistics are stored in our own
database and private cloud storage. We do not sell, rent or share this data, and we do not use it
for advertising or to train models.</p>
<h2>Google user data</h2>
<p>{name} Growth's use and transfer of information received from Google APIs adheres to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services
User Data Policy</a>, including the Limited Use requirements. YouTube data is accessed only to
upload videos we approved and read their statistics; see also the
<a href="https://www.youtube.com/t/terms">YouTube Terms of Service</a> and
<a href="https://policies.google.com/privacy">Google Privacy Policy</a>.</p>
<h2>Retention and deletion</h2>
<p>Tokens are kept until the account is disconnected, at which point they are deleted. You can
revoke access at any time from the platform's own settings, and ask us to delete everything we
hold for an account as described on the <a href="/legal/data-deletion">data deletion page</a>.</p>
<h2>Contact</h2><p>{contact}</p>""")


@router.get("/legal/terms", response_class=HTMLResponse)
def terms() -> HTMLResponse:
    name, contact = html.escape(_operator()), html.escape(_contact())
    return _page("Terms of service", f"""
<p>These terms govern use of {name} Growth, an internal tool operated by {name} for publishing
content to social media accounts {name} owns or manages.</p>
<h2>Use</h2>
<p>Only members of the {name} team with an invitation may sign in. Every post passes a compliance
check and a human approval before it is published. Users must follow each platform's own terms
and community rules, including {PLATFORMS}.</p>
<h2>Connected accounts</h2>
<p>By connecting an account you authorise {name} Growth to publish approved content to it and to
read basic profile information and post statistics. You can disconnect it here or revoke access
from the platform at any time.</p>
<h2>No warranty</h2>
<p>The service is provided as is. Platforms may change or limit their APIs, and a post may fail
or be delayed for reasons outside our control.</p>
<h2>Contact</h2><p>{contact}</p>""")


@router.get("/legal/data-deletion", response_class=HTMLResponse)
def data_deletion() -> HTMLResponse:
    name, contact = html.escape(_operator()), html.escape(_contact())
    return _page("Data deletion", f"""
<p>To remove the data {name} Growth holds for a connected social media account:</p>
<ol>
<li><b>Disconnect it yourself:</b> an administrator can press Disconnect on the account in
Content pipeline → Setup. The stored token is deleted immediately.</li>
<li><b>Revoke it on the platform:</b> remove the app's access from the platform's settings (for
example Facebook → Settings → Apps and websites; Google → Security → Third-party access;
TikTok → Settings → Security → Manage app permissions).</li>
<li><b>Ask us:</b> email {contact} with the account name. We delete the token, the account
record and any stored statistics within 30 days and confirm by email. Posts already published on
a platform stay there unless you delete them on that platform.</li>
</ol>""")
