"""Property 11: action payload validation rejects everything outside the allow-list.

Feature: unified-platform-integration
Property 11: Action payload validation rejects everything outside the allow-list
Validates: Requirements 6.2, 6.3, 6.4, 6.5

Exercised at _validated_payload, which is the allow-list itself. The surrounding HTTP mapping
is covered by example tests; what matters here is that no generated extra field survives.
"""
import pytest
from fastapi import HTTPException
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app.actions import ACTIONS, READ_KEYS, WRITE_KEYS
from growth_api.app.integrations import _validated_payload

#: The allow-list each write action enforces, mirrored from _validated_payload.
ALLOWED = {
    ("postmill", "create_post_draft"): {"title", "content", "channelIds", "scheduledAt", "status"},
    ("twenty", "create_person"): {"name", "email", "jobTitle", "companyId"},
    ("twenty", "update_person"): {"name", "email", "subscriptionState"},
    ("posthog", "capture_event"): {"event", "distinct_id", "properties", "timestamp"},
    ("listmonk", "create_subscriber"): {"email", "name", "status", "lists", "attribs"},
    ("mautic", "create_contact"): {"firstname", "lastname", "email", "company", "tags"},
    ("sentry", "resolve_issue"): {"status"},
}

#: A minimal payload each write action accepts.
MINIMAL = {
    ("postmill", "create_post_draft"): {"content": "a body"},
    ("twenty", "create_person"): {"name": "Asha"},
    ("twenty", "update_person"): {"name": "Asha"},
    ("posthog", "capture_event"): {"event": "e", "distinct_id": "d"},
    ("listmonk", "create_subscriber"): {"email": "a@b.co"},
    ("mautic", "create_contact"): {"email": "a@b.co"},
    ("sentry", "resolve_issue"): {"status": "resolved"},
}

PAIRS = sorted(ALLOWED)
EXTRA_KEYS = st.text(alphabet="abcdefg_", min_size=3, max_size=8)


def test_the_mirrored_allow_list_covers_every_write_action():
    """If a write action is added without updating this test, say so loudly."""
    assert set(ALLOWED) == set(WRITE_KEYS), set(WRITE_KEYS) ^ set(ALLOWED)


@settings(max_examples=100, deadline=None)
@given(pair=st.sampled_from(PAIRS), extra=EXTRA_KEYS)
def test_an_unknown_field_is_rejected(pair, extra):
    """R6.4. Generated keys that happen to be allowed are skipped, not silently passed."""
    if extra in ALLOWED[pair]:
        return
    payload = dict(MINIMAL[pair])
    payload[extra] = "x"
    with pytest.raises(HTTPException) as exc:
        _validated_payload(pair[0], pair[1], payload)
    assert exc.value.status_code == 422


@settings(max_examples=50, deadline=None)
@given(pair=st.sampled_from(PAIRS))
def test_the_minimal_payload_is_accepted(pair):
    """Guards against a vacuous property: the baseline must really pass."""
    assert _validated_payload(pair[0], pair[1], dict(MINIMAL[pair])) is not None


@settings(max_examples=50, deadline=None)
@given(pair=st.sampled_from(PAIRS))
def test_an_empty_payload_is_rejected(pair):
    """R6.5: every write action has at least one required field."""
    with pytest.raises(HTTPException) as exc:
        _validated_payload(pair[0], pair[1], {})
    assert exc.value.status_code == 422


@settings(max_examples=75, deadline=None)
@given(pair=st.sampled_from(sorted(READ_KEYS)), key=EXTRA_KEYS)
def test_a_read_action_accepts_no_body(pair, key):
    """R6.5: a payload sent to a read-only action is unprocessable, not merely ignored."""
    with pytest.raises(HTTPException) as exc:
        _validated_payload(pair[0], pair[1], {key: "x"})
    assert exc.value.status_code == 422


@settings(max_examples=50, deadline=None)
@given(bad=st.text(alphabet="abc", min_size=1, max_size=5))
def test_an_unknown_pair_accepts_no_body(bad):
    """R6.3: an action absent from the catalog has no payload contract at all."""
    assert (bad, bad) not in ACTIONS
    with pytest.raises(HTTPException):
        _validated_payload(bad, bad, {"x": 1})


@settings(max_examples=75, deadline=None)
@given(email=st.text(alphabet="abcXYZ.", min_size=1, max_size=12))
def test_listmonk_requires_a_plausible_email(email):
    """R6.5: a required field that is present but malformed is still a rejection."""
    if "@" in email:
        return
    with pytest.raises(HTTPException) as exc:
        _validated_payload("listmonk", "create_subscriber", {"email": email})
    assert exc.value.status_code == 422
