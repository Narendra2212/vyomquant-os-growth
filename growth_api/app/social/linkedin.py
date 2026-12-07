"""LinkedIn publishing through the Posts API.

PROVENANCE. Written against Microsoft's documentation for the Posts API
(https://learn.microsoft.com/linkedin/marketing/community-management/shares/posts-api) and the
"Share on LinkedIn" product -- not adapted from any existing client.

WHAT IT TAKES TO POST, AND WHAT IT DOES NOT.

`POST https://api.linkedin.com/rest/posts` with an OAuth 2.0 member token carrying
`w_member_social` (posting as a person) or `w_organization_social` (as a Company Page). Both
need the "Share on LinkedIn" / "Community Management" product enabled on a LinkedIn developer
app, and LinkedIn issues the token through its own consent screen. This provider stores and uses
that token; it does not run the consent screen, so the setup is: authorise once, paste the token.
LinkedIn member tokens last 60 days, which is why `verify` reports an expired token as `revoked`
-- the destination page then says "reconnect" instead of "try again".

The author is a URN, not a name: `urn:li:person:<id>` or `urn:li:organization:<id>`. It is the
destination identifier, so one token can serve a person and a Page as two destinations.

THE THREE THINGS THAT PRODUCE A WRONG POST RATHER THAN AN ERROR.

**Reserved characters truncate the post.** The `commentary` field is "little text format":
`( ) [ ] { } < > @ | ~ _ * \\ #` are markup, and an unescaped one silently ends the visible text
there. `escape_commentary` backslash-escapes every one. A body like `Q3_results (final)` would
otherwise publish as `Q3`.

**The id is in a header, not the body.** A 201 has an empty body; the new post's URN is in
`x-restli-id`. A provider that reads the body finds nothing and would mark a published post
failed -- and a retry would then double-post. `rest.call` returns headers so this reads the header.

**Versioned API.** `Linkedin-Version` is a month (`YYYYMM`) and old months are sunset. It is
configuration (`LINKEDIN_API_VERSION`) rather than a constant someone has to find in source.

MEDIA IS REFUSED, NOT DROPPED. LinkedIn images need a separate register-upload-then-reference
flow that is not implemented here; a target carrying an asset is refused by name so the reviewer's
approved post is never published minus its picture.
"""
from __future__ import annotations

import logging
import re
import urllib.parse

from .. import connectors, crypto
from . import (Provider, Readiness, Verdict, destination_of, destination_secret,
               pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

TEXT_LIMIT = 3000
DEFAULT_VERSION = "202511"
API = "https://api.linkedin.com"

_RESERVED = re.compile(r"([\\(){}\[\]<>@|~_*#])")
_URN = re.compile(r"^urn:li:(person|organization):[A-Za-z0-9_\-]+$")


def enabled() -> bool:
    return connectors._flag("LINKEDIN_ENABLED", False)


def api_version() -> str:
    return connectors._env("LINKEDIN_API_VERSION") or DEFAULT_VERSION


def escape_commentary(text: str) -> str:
    """Backslash-escape LinkedIn's little-text-format reserved characters."""
    return _RESERVED.sub(r"\\\1", text)


def _author(dest: dict | None) -> str:
    raw = ""
    if dest and (dest.get("external_destination_id") or "").strip():
        raw = str(dest["external_destination_id"]).strip()
    raw = raw or connectors._env("LINKEDIN_AUTHOR_URN")
    return raw


def _token(dest: dict | None) -> str:
    if dest and dest.get("secret_ciphertext"):
        try:
            return destination_secret(dest)
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own LinkedIn token and it could not be read: "
                f"{exc}") from None
    token = connectors._env("LINKEDIN_ACCESS_TOKEN")
    if not token:
        raise connectors.ConnectorError(
            "No LinkedIn access token is available. Authorise the app once with w_member_social "
            "(or w_organization_social for a Page), then store the token against this "
            "destination or set LINKEDIN_ACCESS_TOKEN. Tokens last 60 days.")
    return token


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Linkedin-Version": api_version(),
            "X-Restli-Protocol-Version": "2.0.0"}


def readiness() -> Readiness:
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to LinkedIn is switched off. Set LINKEDIN_ENABLED=true once an "
                    "access token is configured. Approved content waits; nothing is lost."))
    if not crypto.available():
        return Readiness(ok=False, mode="",
                         detail=("LinkedIn tokens are stored encrypted and no encryption key is "
                                 "configured. " + crypto.unavailable_reason()))
    return Readiness(
        ok=True, mode="api",
        detail=(f"LinkedIn publishing is ready (API version {api_version()}). Text posts up to "
                f"{TEXT_LIMIT} characters; media is refused rather than dropped. Member tokens "
                f"expire after 60 days."))


def mode() -> str:
    return "api" if enabled() else "disabled"


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled",
                       detail="LinkedIn publishing is switched off (LINKEDIN_ENABLED).")
    author = _author(dest)
    if not _URN.match(author):
        return Verdict(
            status="needs_permission",
            detail=("The destination identifier must be a LinkedIn author URN such as "
                    "urn:li:person:AbC123 or urn:li:organization:12345."))
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    if author.startswith("urn:li:organization:"):
        # There is no cheap read that proves organisation posting rights without a post.
        try:
            rest.call(f"{API}/rest/organizationAcls?q=roleAssignee&role=ADMINISTRATOR&count=50",
                      headers=_headers(token), label="LinkedIn")
        except rest.meta.TokenExpired:
            return Verdict(status="revoked", detail=_expired())
        except rest.meta.RateLimited as exc:
            return Verdict(status="unverified", detail=str(exc))
        except connectors.ConnectorError as exc:
            return Verdict(status="needs_permission", detail=str(exc))
        return Verdict(status="active", permissions=("w_organization_social",),
                       detail=("The token is live. Organisation posting rights are proven by "
                               "the first publish."))
    try:
        info = rest.call(f"{API}/v2/userinfo", headers=_headers(token), label="LinkedIn").body
    except rest.meta.TokenExpired:
        return Verdict(status="revoked", detail=_expired())
    except rest.meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    sub = str(info.get("sub") or "")
    if sub and author != f"urn:li:person:{sub}":
        return Verdict(
            status="needs_permission",
            detail=(f"This token belongs to urn:li:person:{sub}, not {author}. Store the token "
                    f"for the member this destination names, or correct the URN."))
    return Verdict(status="active", permissions=("w_member_social",),
                   detail=f"The token resolves to {info.get('name') or author}.",
                   metadata={"name": str(info.get("name") or "")})


def _expired() -> str:
    return ("LinkedIn rejected the token. Member tokens last 60 days -- authorise the app again "
            "and store the new token.")


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": ("Publishing to LinkedIn is switched off. Set LINKEDIN_ENABLED=true. "
                          "The approval stands and this destination publishes once it is on.")}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}
    author = _author(dest)
    if not _URN.match(author):
        return {"error": ("This LinkedIn target names no valid author URN. Add the destination "
                          "with an identifier like urn:li:person:AbC123.")}
    try:
        token = _token(dest)
        text = connectors._text_of(target, "linkedin")
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}
    if not text:
        return {"error": "There is nothing to send: LinkedIn posts here are text."}
    if len(text) > TEXT_LIMIT:
        return {"error": (f"The text is {len(text)} characters and LinkedIn accepts "
                          f"{TEXT_LIMIT}. Edit this destination's text and approve it again.")}
    if connectors._asset_of(target) is not None:
        return {"error": ("This target carries media and LinkedIn image upload is not "
                          "implemented here, so it is refused rather than published without its "
                          "picture. Remove the media or publish this destination as text.")}

    reply = rest.call(
        f"{API}/rest/posts", method="POST", headers=_headers(token), label="LinkedIn",
        json_body={"author": author, "commentary": escape_commentary(text),
                   "visibility": "PUBLIC",
                   "distribution": {"feedDistribution": "MAIN_FEED",
                                    "targetEntities": [], "thirdPartyDistributionChannels": []},
                   "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False})
    urn = reply.header("x-restli-id") or str(reply.body.get("id") or "")
    if not urn:
        return {"error": ("LinkedIn accepted the request but returned no post id "
                          "(x-restli-id), so this publication cannot be confirmed.")}
    url = f"https://www.linkedin.com/feed/update/{urllib.parse.quote(urn, safe=':')}"
    record_post(target, sequence=0, provider_post_id=urn, published_url=url,
                response_metadata={"author": author})
    return {"external_post_id": urn, "external_url": url, "draft_kind": "internal"}


#: No `metrics`: reading a member post's reactions needs the restricted `r_member_social`
#: permission, which LinkedIn grants to very few apps. Reported as unavailable, never as zero.
PROVIDER = Provider(key="linkedin", label="LinkedIn", publish=publish, verify=verify,
                    readiness=readiness, metrics=None, modes=("api",), many_destinations=True)
