"""The Product_Action_Catalog. A leaf module so registry.py can validate against it.

This module imports nothing from the application package. ``registry.py`` validates each of its
nineteen product entries against ``ACTION_KEYS`` and ``READ_KEYS``, while ``integrations.py`` needs
``registry`` for rendering; keeping the catalog here breaks what would otherwise be a
``registry`` <-> ``integrations`` import cycle. Standard library only.

``catalog_violations()`` is the machine-checkable form of R6.7 ("write actions limited to
record creation and draft creation") and R7.7 (the same limit wherever a product can deliver
messages to people).
"""
from __future__ import annotations

import re

# (provider, action) -> (HTTP method, path template, payload mode)
ACTIONS: dict[tuple[str, str], tuple[str, str, str]] = {
    ("postmill", "list_posts"): ("GET", "/public/v1/posts", "none"),
    ("postmill", "create_post_draft"): ("POST", "/public/v1/posts", "postmill_post"),
    ("twenty", "list_people"): ("GET", "/rest/people", "none"),
    # Filtered read, used by CRM_Sync to decide create-versus-update. The filter names the
    # email field, so the query string carries a `{email}` placeholder rather than a path
    # segment; `_path_segments` strips placeholders and compares whole segments, so nothing
    # here reads as transmit vocabulary.
    ("twenty", "find_person"): (
        "GET", "/rest/people?filter=emails.primaryEmail[eq]:{email}&limit=1", "none"),
    ("twenty", "create_person"): ("POST", "/rest/people", "twenty_person"),
    ("twenty", "update_person"): ("PATCH", "/rest/people/{person_id}", "twenty_person_update"),
    ("twenty", "list_companies"): ("GET", "/rest/companies", "none"),
    ("chatwoot", "list_conversations"): ("GET", "/api/v1/accounts/{account_id}/conversations", "none"),
    ("chatwoot", "list_inboxes"): ("GET", "/api/v1/accounts/{account_id}/inboxes", "none"),
    ("posthog", "capture_event"): ("POST", "/i/v0/e", "posthog_event"),
    ("listmonk", "list_subscribers"): ("GET", "/api/subscribers", "none"),
    ("listmonk", "create_subscriber"): ("POST", "/api/subscribers", "listmonk_subscriber"),
    ("listmonk", "list_campaigns"): ("GET", "/api/campaigns", "none"),
    ("mautic", "list_contacts"): ("GET", "/api/contacts", "none"),
    ("mautic", "create_contact"): ("POST", "/api/contacts/new", "mautic_contact"),
    ("n8n", "list_workflows"): ("GET", "/api/v1/workflows", "none"),
    ("n8n", "list_executions"): ("GET", "/api/v1/executions", "none"),
    # Sentry's two actions land with the registry edit that makes Sentry Tier_Native, not after
    # it: validation rule 5 checks every read_action against READ_KEYS and every write_action
    # against ACTION_KEYS, so the registry cannot declare them before the catalog holds them.
    # The rest of the catalog work stays where the plan put it: the two Twenty pairs, the
    # `_validated_payload` branch in integrations.py for the resolve body, and the allow-list
    # that test_prop_action_payloads.py mirrors.
    ("sentry", "list_issues"): ("GET", "/api/0/organizations/{org_slug}/issues/", "none"),
    ("sentry", "resolve_issue"): ("PUT", "/api/0/issues/{issue_id}/", "sentry_issue_status"),
}

ACTION_KEYS: frozenset[tuple[str, str]] = frozenset(ACTIONS)
READ_KEYS: frozenset[tuple[str, str]] = frozenset(k for k, v in ACTIONS.items() if v[0] == "GET")
WRITE_KEYS: frozenset[tuple[str, str]] = frozenset(k for k, v in ACTIONS.items() if v[0] != "GET")

#: Path segments and verbs that would transmit to a person or publish publicly.
TRANSMIT_VOCABULARY: frozenset[str] = frozenset({
    "send", "publish", "broadcast", "deliver", "campaigns", "emails", "messages",
    "notify", "blast", "schedule", "post_now", "transactional", "sms", "push",
})

#: Closed, enumerated exemptions from the write-action naming rule (rule 1 below).
#: (provider, action) -> the written reason the entry is exempt. Never a pattern, never a prefix.
#: An exemption excuses the naming shape only; rule 2 still applies to every exempt entry.
CATALOG_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("posthog", "capture_event"): (
        "A PostHog analytics event is neither a message delivered to a person nor a public "
        "publication, so it falls outside the transmit prohibition rule 1 exists to enforce. "
        "The call creates an event record in PostHog's own event store, which is the record "
        "creation R6.7 permits, and PostHog records can_message_people=False, so R7.7's "
        "precondition does not hold for it."
    ),
    ("twenty", "update_person"): (
        "Updating a person sets name, email and subscription-state fields on a CRM record in "
        "the Twenty instance, which is the record write R6.7 permits. It delivers nothing to "
        "any person: Twenty records can_message_people=False, so the precondition of R7.7 does "
        "not hold for it, and the body carries only record fields, which is what R19.7 "
        "requires. Rule 2 stays unexempted, which is what confirms the path carries no "
        "transmit segment."
    ),
    ("sentry", "resolve_issue"): (
        "Resolving an issue sets a status field on an error record in Sentry's own issue "
        "store, which is the record write R6.7 permits. It delivers nothing to any person: "
        "Sentry owns its own alerting and this call does not configure or trigger it, and "
        "Sentry records can_message_people=False, so R7.7's precondition does not hold for "
        "it. Rule 2 stays unexempted, which is what confirms the path carries no transmit "
        "segment."
    ),
}

#: Rule 1: a write action creates a record (``create_*``) or creates a draft (``*_draft``).
_RECORD_CREATION = re.compile(r"^create_[a-z0-9_]+$")
_DRAFT_CREATION = re.compile(r"^[a-z0-9_]+_draft$")

#: Rule 2: ``{account_id}`` and friends are caller-supplied identifiers, not route vocabulary.
_PLACEHOLDER = re.compile(r"\{[^}]*\}")


def _path_segments(path_template: str) -> list[str]:
    """Lowercased path segments with ``{...}`` placeholders stripped out."""
    return [
        segment
        for raw in path_template.split("/")
        if (segment := _PLACEHOLDER.sub("", raw).strip().lower())
    ]


def catalog_violations() -> list[str]:
    """Return a reason string per catalog entry that could transmit or publish. Empty list == compliant."""
    violations: list[str] = []

    for provider, action in sorted(WRITE_KEYS):
        method, path_template, _payload_mode = ACTIONS[(provider, action)]
        exempt = (provider, action) in CATALOG_EXEMPTIONS

        # Rule 1 - naming. Skipped only for an explicitly exempt pair, and only rule 1.
        if not exempt and not (_RECORD_CREATION.match(action) or _DRAFT_CREATION.match(action)):
            violations.append(
                f"{provider}/{action}: write action name is neither record creation "
                f"(create_*) nor draft creation (*_draft), and the pair is not listed in "
                f"CATALOG_EXEMPTIONS."
            )

        # Rule 2 - transmit path. Applied to exempt and unexempt entries alike: an exemption
        # excuses a naming shape, never a transmitting path. One reason per entry, however many
        # of its segments offend.
        transmitting = [s for s in _path_segments(path_template) if s in TRANSMIT_VOCABULARY]
        if transmitting:
            named = ", ".join(repr(s) for s in transmitting)
            violations.append(
                f"{provider}/{action}: {method} path template {path_template!r} contains "
                f"transmit segment(s) {named}, which would deliver to a person or publish "
                f"publicly."
            )

    # Rule 3 - exemption hygiene. The list cannot carry a bare key, and it cannot outlive the
    # action it names.
    for pair in sorted(CATALOG_EXEMPTIONS):
        provider, action = pair
        reason = CATALOG_EXEMPTIONS[pair]
        if not reason or not reason.strip():
            violations.append(
                f"{provider}/{action}: CATALOG_EXEMPTIONS entry carries no written reason."
            )
        if pair not in WRITE_KEYS:
            violations.append(
                f"{provider}/{action}: CATALOG_EXEMPTIONS names a pair that is not a write "
                f"action in the catalog."
            )

    return violations
