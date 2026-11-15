"""Catalog partitioning and the three catalog_violations() rules.

The authoritative compliance guard over the real catalog lives in the task 3.3 test; this file
covers the mechanics -- that READ_KEYS/WRITE_KEYS partition ACTION_KEYS by method, and that each
rule fires on a catalog that breaks it.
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


if __name__ == "__main__":
    unittest.main()
