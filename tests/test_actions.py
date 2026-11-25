"""Catalog partitioning, the three catalog_violations() rules, and the real catalog (task 15.6).

Two layers, and until task 15.6 only the first existed. `CatalogViolationRuleTests` covers the
mechanics against stubbed catalogs -- that READ_KEYS/WRITE_KEYS partition ACTION_KEYS by method,
and that each rule fires on a catalog that breaks it. `RealCatalogComplianceTests` asserts the
rules over the catalog the application actually ships.

That second layer is the point of task 15.6, and this docstring previously said the guard lived
"in the task 3.3 test". It did not: every other `catalog_violations()` assertion in the suite
runs against a stub or filters the result to a single entry, so nothing executed the rules over
the real nineteen entries. R6.7, R7.7 and R19.7 were therefore true by inspection rather than by
test, which is exactly the state task 15.6 exists to end.
"""
import pathlib
import unittest
from unittest.mock import patch

from growth_api.app import actions
from growth_api.app.actions import (
    ACTION_KEYS,
    ACTIONS,
    READ_KEYS,
    WRITE_KEYS,
    catalog_violations,
)


class CatalogPartitionTests(unittest.TestCase):
    def test_read_and_write_keys_partition_every_action(self):
        self.assertEqual(READ_KEYS | WRITE_KEYS, ACTION_KEYS)
        self.assertEqual(READ_KEYS & WRITE_KEYS, frozenset())
        self.assertEqual(ACTION_KEYS, frozenset(ACTIONS))

    def test_read_keys_are_exactly_the_get_entries(self):
        for key in READ_KEYS:
            self.assertEqual(ACTIONS[key][0], "GET", key)
        for key in WRITE_KEYS:
            self.assertNotEqual(ACTIONS[key][0], "GET", key)
        # Nineteen entries: twelve reads and seven writes. The Sentry pair list_issues and
        # resolve_issue joined with the registry edit that made Sentry Tier_Native; the Twenty
        # pair find_person and update_person joined with the CRM_Sync catalog work.
        self.assertEqual(len(ACTION_KEYS), 19)
        self.assertEqual(len(READ_KEYS), 12)
        self.assertEqual(len(WRITE_KEYS), 7)

    def test_module_imports_nothing_from_the_app(self):
        source = pathlib.Path(actions.__file__).read_text(encoding="utf-8")
        for line in source.splitlines():
            stripped = line.strip()
            self.assertFalse(stripped.startswith("from ."), stripped)
            self.assertFalse(stripped.startswith("from growth_api"), stripped)
            self.assertFalse(stripped.startswith("import growth_api"), stripped)


class CatalogViolationRuleTests(unittest.TestCase):
    def _with_catalog(self, catalog, exemptions):
        write_keys = frozenset(k for k, v in catalog.items() if v[0] != "GET")
        return (
            patch.object(actions, "ACTIONS", catalog),
            patch.object(actions, "WRITE_KEYS", write_keys),
            patch.object(actions, "CATALOG_EXEMPTIONS", exemptions),
        )

    def _violations(self, catalog, exemptions):
        patches = self._with_catalog(catalog, exemptions)
        for p in patches:
            p.start()
        try:
            return catalog_violations()
        finally:
            for p in patches:
                p.stop()

    def test_rule_1_rejects_a_write_name_that_is_neither_create_nor_draft(self):
        catalog = {("x", "do_thing"): ("POST", "/api/things", "none")}
        self.assertEqual(len(self._violations(catalog, {})), 1)

    def test_rule_1_is_skipped_for_an_exempt_pair(self):
        catalog = {("x", "do_thing"): ("POST", "/api/things", "none")}
        exemptions = {("x", "do_thing"): "A written reason."}
        self.assertEqual(self._violations(catalog, exemptions), [])

    def test_rule_1_accepts_create_and_draft_shapes_unexempted(self):
        catalog = {
            ("x", "create_thing"): ("POST", "/api/things", "none"),
            ("x", "thing_draft"): ("POST", "/api/things", "none"),
        }
        self.assertEqual(self._violations(catalog, {}), [])

    def test_rule_2_rejects_a_transmit_segment_on_a_well_named_write(self):
        catalog = {("x", "create_thing"): ("POST", "/api/campaigns", "none")}
        self.assertEqual(len(self._violations(catalog, {})), 1)

    def test_rule_2_still_applies_to_an_exempt_entry(self):
        catalog = {("x", "do_thing"): ("POST", "/api/messages", "none")}
        exemptions = {("x", "do_thing"): "A written reason."}
        violations = self._violations(catalog, exemptions)
        self.assertEqual(len(violations), 1)
        self.assertIn("messages", violations[0])

    def test_rule_2_ignores_read_entries(self):
        catalog = {("x", "list_campaigns"): ("GET", "/api/campaigns", "none")}
        self.assertEqual(self._violations(catalog, {}), [])

    def test_rule_2_strips_placeholders_before_matching(self):
        catalog = {("x", "create_thing"): ("POST", "/api/{send}/things", "none")}
        self.assertEqual(self._violations(catalog, {}), [])

    def test_rule_3_rejects_an_exemption_with_no_written_reason(self):
        catalog = {("x", "do_thing"): ("POST", "/api/things", "none")}
        violations = self._violations(catalog, {("x", "do_thing"): "   "})
        self.assertEqual(len(violations), 1)
        self.assertIn("no written reason", violations[0])

    def test_rule_3_rejects_an_exemption_naming_an_absent_action(self):
        catalog = {("x", "create_thing"): ("POST", "/api/things", "none")}
        violations = self._violations(catalog, {("x", "gone"): "A written reason."})
        self.assertEqual(len(violations), 1)
        self.assertIn("not a write action", violations[0])


class RealCatalogScopeTests(unittest.TestCase):
    """Rule 2 is scoped to writes, asserted against the real catalog rather than a stub."""

    def test_read_entry_on_a_transmit_path_is_not_flagged(self):
        # `GET /api/campaigns` lists campaigns, it does not send one, so the read entry must
        # not be reported even though `campaigns` is in TRANSMIT_VOCABULARY. This is the one
        # false positive a vocabulary check over the whole catalog would produce.
        key = ("listmonk", "list_campaigns")
        self.assertEqual(ACTIONS[key], ("GET", "/api/campaigns", "none"))
        self.assertIn(key, READ_KEYS)
        self.assertNotIn(key, WRITE_KEYS)
        self.assertIn("campaigns", actions.TRANSMIT_VOCABULARY)
        self.assertEqual([v for v in catalog_violations() if "list_campaigns" in v], [])


class RealCatalogComplianceTests(unittest.TestCase):
    """The three rules over the shipped catalog (task 15.6; R6.7, R7.7, R19.7).

    The CRM_Sync pair is what prompted this: `twenty/update_person` matches neither `create_*`
    nor `*_draft`, so it needs a `CATALOG_EXEMPTIONS` entry, and an exemption is the one thing
    that can quietly turn R19.7 from a guarantee into a sentence somebody wrote. Rule 2 stays
    unexempted, so the assertions below check the exemption's *claim* -- that the path carries no
    transmit segment -- rather than taking the reason's word for it.
    """

    #: The two writes CRM_Sync and the Error_Bridge added, and the one that predates them.
    #: Enumerated so that a fourth exemption cannot arrive without this test being edited, which
    #: is the review an exemption is supposed to get.
    EXPECTED_EXEMPTIONS = {
        ("posthog", "capture_event"),
        ("sentry", "resolve_issue"),
        ("twenty", "update_person"),
    }

    def test_the_shipped_catalog_reports_no_violations(self):
        """R6.7, R7.7, R19.7. The headline: the rules run over the real entries, not a stub."""
        self.assertEqual(catalog_violations(), [])

    def test_the_exemption_list_is_exactly_the_reviewed_pairs(self):
        self.assertEqual(set(actions.CATALOG_EXEMPTIONS), self.EXPECTED_EXEMPTIONS)

    def test_every_exemption_names_a_real_write_and_carries_a_written_reason(self):
        """Rule 3, over the real list. An exemption that outlives its action is a hole that
        reads as a reviewed decision."""
        for pair in actions.CATALOG_EXEMPTIONS:
            self.assertIn(pair, WRITE_KEYS, pair)
            reason = actions.CATALOG_EXEMPTIONS[pair]
            self.assertTrue(reason.strip(), pair)
            # Long enough to be an argument rather than a label. The three real reasons run to
            # several sentences; a bare "needed" would pass rule 3 and tell a reader nothing.
            self.assertGreater(len(reason.strip()), 80, pair)

    def test_no_write_action_path_carries_a_transmit_segment(self):
        """Rule 2, asserted per entry rather than only through the aggregate.

        This is what makes R19.7 ("send no message to any person, write only record fields")
        checkable: every write the application can perform is listed here, and none of their
        paths names a send, a publish or a campaign.
        """
        for pair in sorted(WRITE_KEYS):
            _method, path_template, _mode = ACTIONS[pair]
            offending = [s for s in actions._path_segments(path_template)
                         if s in actions.TRANSMIT_VOCABULARY]
            self.assertEqual(offending, [], (pair, path_template))

    def test_the_two_crm_sync_actions_are_catalogued_as_the_design_specifies(self):
        """R19.7, and the shapes `crmsync.py` builds its calls against."""
        self.assertEqual(
            ACTIONS[("twenty", "update_person")],
            ("PATCH", "/rest/people/{person_id}", "twenty_person_update"))
        self.assertIn(("twenty", "update_person"), WRITE_KEYS)
        self.assertIn(("twenty", "update_person"), actions.CATALOG_EXEMPTIONS)

        # The filtered read needs no exemption, because rule 1 applies to writes only. Asserted
        # so that a later change of method -- which would silently pull it under rule 1 -- fails
        # here rather than at the next catalog review.
        self.assertEqual(
            ACTIONS[("twenty", "find_person")],
            ("GET", "/rest/people?filter=emails.primaryEmail[eq]:{email}&limit=1", "none"))
        self.assertIn(("twenty", "find_person"), READ_KEYS)
        self.assertNotIn(("twenty", "find_person"), actions.CATALOG_EXEMPTIONS)

    def test_the_three_actions_crm_sync_uses_are_all_catalogued(self):
        """`call_action` refuses any pair absent from ACTIONS, so this is what keeps
        `crmsync.py`'s three calls from being 404s at runtime."""
        for action in ("find_person", "create_person", "update_person"):
            self.assertIn(("twenty", action), ACTION_KEYS, action)


if __name__ == "__main__":
    unittest.main()
