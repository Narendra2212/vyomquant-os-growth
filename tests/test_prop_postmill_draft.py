"""Property 12: Postmill creation always produces a draft.

Feature: unified-platform-integration
Property 12: Postmill creation always produces a draft
Validates: Requirements 6.6

The one catalog action that publishes to a public channel. R6.6 forces status=draft whatever
the caller sends, so a Growth OS write cannot bypass the approval step by asking nicely.
"""
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app.integrations import _validated_payload

STATUSES = st.sampled_from(["draft", "published", "live", "scheduled", "PUBLISHED", "", "queued"])
TEXT = st.text(min_size=1, max_size=40).filter(lambda t: t.strip())


@settings(max_examples=150, deadline=None)
@given(content=TEXT, status=STATUSES)
def test_any_supplied_status_becomes_draft(content, status):
    out = _validated_payload("postmill", "create_post_draft", {"content": content, "status": status})
    assert out["status"] == "draft"


@settings(max_examples=50, deadline=None)
@given(content=TEXT)
def test_an_absent_status_becomes_draft(content):
    out = _validated_payload("postmill", "create_post_draft", {"content": content})
    assert out["status"] == "draft"


@settings(max_examples=75, deadline=None)
@given(content=TEXT, title=TEXT, status=STATUSES)
def test_the_caller_cannot_smuggle_a_publish_through_any_field(content, title, status):
    out = _validated_payload(
        "postmill",
        "create_post_draft",
        {"content": content, "title": title, "status": status, "channelIds": [1, 2]},
    )
    assert out["status"] == "draft"
    assert "published" not in str(out.get("status", "")).lower()


@settings(max_examples=50, deadline=None)
@given(content=TEXT, status=STATUSES)
def test_the_input_dict_is_not_mutated(content, status):
    payload = {"content": content, "status": status}
    _validated_payload("postmill", "create_post_draft", payload)
    assert payload["status"] == status
