"""The VyomQuant website blog as a publishing destination.

Publishing hands the approved article to the website through the public feed; see `app/blog.py`
for how it gets from there to the site. No request is made and no credential exists, so there is
nothing here that can half-succeed.
"""
from __future__ import annotations

from .. import blog
from . import Provider, Readiness, Verdict, destination_of, pre_publish_block, record_post


def readiness() -> Readiness:
    if not blog.enabled():
        return Readiness(ok=False, mode="",
                         detail=("Publishing to the website blog is switched off. Set "
                                 "BLOG_ENABLED=true. Approved articles wait; nothing is lost."))
    return Readiness(ok=True, mode="api",
                     detail=("Website blog publishing is ready. The website collects approved "
                             "articles from the public feed and checks each one again."))


def _refusal(org_id: int) -> str:
    if not blog.enabled():
        return "Publishing to the website blog is switched off (BLOG_ENABLED)."
    if org_id != blog.org_id():
        return "This workspace does not publish to the VyomQuant website."
    return ""


def verify(dest: dict) -> Verdict:
    refusal = _refusal(dest["org_id"])
    if refusal:
        return Verdict(status="disabled", detail=refusal)
    host = blog.SITE.removeprefix("https://")
    named = str(dest.get("external_destination_id") or "").strip().lower()
    if named.removeprefix("https://").rstrip("/") != host:
        return Verdict(status="needs_permission", detail=f"The website is {host}.")
    return Verdict(status="active",
                   detail=f"Approved articles are offered to {host} in the public feed.")


def publish(target: dict, dest: dict | None = None) -> dict:
    refusal = _refusal(target["org_id"])
    if refusal:
        return {"error": refusal, "blocked": True}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        held = pre_publish_block(target, dest)
        if held:
            return {"error": held, "blocked": True}
    found = blog.target_problems(target)
    if found:
        return {"error": " ".join(found), "blocked": True}
    slug, revision = blog.article_of(target)["slug"], blog.revision_of(target)
    # One id is one post, so each later version of an article has its own.
    post_id = slug if revision == 1 else f"{slug}@{revision}"
    record_post(target, sequence=0, provider_post_id=post_id, published_url=blog.url_of(slug))
    return {"external_post_id": post_id, "external_url": blog.url_of(slug)}


PROVIDER = Provider(key="blog", label="VyomQuant blog", publish=publish, verify=verify,
                    readiness=readiness, metrics=None, modes=("api",), many_destinations=False)
