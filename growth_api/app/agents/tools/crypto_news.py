"""The existing crypto intelligence database, with provenance. No second ingestor."""
from __future__ import annotations

from ...crypto_news import service
from ...crypto_news.clustering import story_provenance
from ..schemas import i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from .common import plain

_FIELDS = ("id", "primary_title", "summary", "category", "primary_asset", "event_type", "sentiment",
           "first_seen_at", "latest_seen_at", "article_count", "independent_source_count",
           "trend_score", "relevance_score", "confidence_score", "breaking", "verified",
           "verification_status")


def _list(ctx: Context, args: dict) -> dict:
    rows, total = service.list_stories(ctx.org_id, category=args.get("category", ""),
                                       asset=args.get("asset", ""), search=args.get("text", ""),
                                       limit=args.get("limit", 15))
    return {"stories": plain([{k: r.get(k) for k in _FIELDS} for r in rows]), "total": total,
            "gap": "" if rows else "No stories match. Ingestion may be off."}


def _read(ctx: Context, args: dict) -> dict:
    story = service.story_detail(args["story_id"], ctx.org_id)
    if story is None:
        raise ToolFailure("not_found", "No such story.")
    sources = story_provenance(args["story_id"], ctx.org_id)
    return {"story": plain({**{k: story.get(k) for k in _FIELDS},
                            "supporting_claims": story.get("supporting_claims"),
                            "contradictory_claims": story.get("contradictory_claims"),
                            "evidence_urls": story.get("evidence_urls")}),
            "sources": plain(sources[:25]),
            "basis": "verified" if story.get("verified") else
                     "unverified: report as an allegation and attribute it"}


register(Tool("crypto.list_stories", "Trending crypto stories with source counts and verification.",
              obj((), category=s(max=40), asset=s(max=15), text=s(max=100),
                  limit=i(low=1, high=40)), {"stories": "array", "total": "integer",
                                             "gap": "string"}, _list, "marketing", untrusted=True,
              data_class="public"))
register(Tool("crypto.read_story", "One story with every source, publication time and claim.",
              obj(("story_id",), story_id=i(low=1)), {"story": "object", "sources": "array",
                                                      "basis": "string"}, _read, "marketing",
              untrusted=True, data_class="public"))
