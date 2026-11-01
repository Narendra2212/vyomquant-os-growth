"""Unit tests for `scripts/capture_pinned_versions.py` (spec task 2.1).

The script reads a version out of each vendored tree once, and the trees cannot be
re-downloaded, so its lookup has to be right the first time. These tests exercise the four
steps, the wrapper-directory descent and the read-only guarantee against throwaway trees in
a temp directory. No vendored tree is touched.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT = os.path.join(_ROOT, "scripts", "capture_pinned_versions.py")


def _load_script():
    """Load the script by path: `scripts/` is not an importable package.

    The module has to be in `sys.modules` *before* `exec_module` runs. `@dataclass` resolves a
    class's annotations through `sys.modules[cls.__module__]`, which is `None` for an
    unregistered module, so the script's first frozen dataclass would fail to build. The entry
    is removed again once the module body has run, so loading leaks no global state; the
    returned reference keeps the module alive for the tests.
    """
    spec = importlib.util.spec_from_file_location("capture_pinned_versions", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous
    return module


cap = _load_script()


class CaptureTestCase(unittest.TestCase):
    """Builds throwaway trees under a temp root."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vq-capture-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def tree(self, name, files=None, subdir=None):
        """Create `<root>/<name>/[subdir/]` holding `files`, and return the Product."""
        base = os.path.join(self.root, name)
        target = os.path.join(base, subdir) if subdir else base
        os.makedirs(target, exist_ok=True)
        for filename, content in (files or {}).items():
            with open(os.path.join(target, filename), "w", encoding="utf-8") as handle:
                handle.write(content)
        return cap.Product(name.replace("-", "_"), name, name)

    def resolve(self, product, chatwoot_version=None):
        return cap.resolve(product, self.root, chatwoot_version)


class ProductTableTests(unittest.TestCase):
    def test_table_passes_its_own_self_check(self):
        self.assertEqual(cap.product_table_problems(), [])

    def test_nineteen_products_eighteen_trees_plus_external_chatwoot(self):
        self.assertEqual(len(cap.PRODUCTS), 19)
        trees = [p.vendored_dir for p in cap.PRODUCTS if p.vendored_dir != cap.EXTERNAL]
        self.assertEqual(len(set(trees)), 18)
        external = [p for p in cap.PRODUCTS if p.vendored_dir == cap.EXTERNAL]
        self.assertEqual([p.key for p in external], ["chatwoot"])


class ManifestStepTests(CaptureTestCase):
    def test_package_json_version_is_step_two(self):
        product = self.tree("thing-main", {"package.json": json.dumps({"version": "1.4.2"})})
        result = self.resolve(product)
        self.assertEqual(result.version, "1.4.2")
        self.assertEqual(result.step_no, 2)
        self.assertEqual(result.source, "thing-main/package.json")

    def test_pyproject_project_version(self):
        product = self.tree(
            "py-main", {"pyproject.toml": '[project]\nname = "x"\nversion = "2.0.1"\n'}
        )
        self.assertEqual(self.resolve(product).version, "2.0.1")

    def test_pyproject_poetry_version(self):
        product = self.tree(
            "poet-main", {"pyproject.toml": '[tool.poetry]\nversion = "3.1.0"\n'}
        )
        self.assertEqual(self.resolve(product).version, "3.1.0")

    def test_version_file(self):
        product = self.tree("ver-main", {"VERSION": " 25.3.1 \n"})
        result = self.resolve(product)
        self.assertEqual(result.version, "25.3.1")
        self.assertEqual(result.source, "ver-main/VERSION")

    def test_composer_json_version(self):
        product = self.tree("php-main", {"composer.json": json.dumps({"version": "7.0.3"})})
        self.assertEqual(self.resolve(product).version, "7.0.3")

    def test_setup_py_literal_is_read_without_executing_the_file(self):
        marker = os.path.join(self.root, "setup-py-executed")
        product = self.tree(
            "setup-main",
            {
                "setup.py": (
                    "import pathlib\n"
                    f"pathlib.Path(r'{marker}').write_text('executed')\n"
                    "setup(name='x', version='0.9.7')\n"
                )
            },
        )
        result = self.resolve(product)
        self.assertEqual(result.version, "0.9.7")
        self.assertFalse(os.path.exists(marker), "setup.py must never be executed")

    def test_computed_setup_py_version_is_a_miss(self):
        product = self.tree("calc-main", {"setup.py": "setup(version=get_version())\n"})
        self.assertEqual(self.resolve(product).version, cap.UNPINNED)

    def test_go_mod_major_suffix_carries_a_caution(self):
        product = self.tree("go-main", {"go.mod": "module example.com/x/v3\n\ngo 1.22\n"})
        result = self.resolve(product)
        self.assertEqual(result.version, "v3")
        self.assertIn("weak pin", result.note)

    def test_go_mod_without_major_suffix_is_a_miss_not_the_go_directive(self):
        product = self.tree("plain-go", {"go.mod": "module example.com/x\n\ngo 1.22\n"})
        result = self.resolve(product)
        self.assertEqual(result.version, cap.UNPINNED)
        self.assertNotIn("1.22", result.version)

    def test_manifest_present_without_version_falls_through_to_changelog(self):
        product = self.tree(
            "fall-main",
            {
                "package.json": json.dumps({"name": "x"}),
                "CHANGELOG.md": "# Changelog\n\n## [4.5.6] - 2024-01-01\n",
            },
        )
        result = self.resolve(product)
        self.assertEqual(result.version, "4.5.6")
        self.assertEqual(result.step_no, 3)
        self.assertIn("no version in package.json", result.note)

    def test_template_placeholder_version_is_rejected(self):
        product = self.tree("tpl-main", {"package.json": json.dumps({"version": "${VERSION}"})})
        self.assertEqual(self.resolve(product).version, cap.UNPINNED)


class ChangelogStepTests(CaptureTestCase):
    def test_unreleased_section_is_skipped_for_the_newest_release(self):
        product = self.tree(
            "cl-main",
            {"CHANGELOG.md": "# Changelog\n\n## Unreleased\n- wip\n\n## v5.0.3\n- real\n"},
        )
        result = self.resolve(product)
        self.assertEqual(result.version, "v5.0.3")
        self.assertEqual(result.step_no, 3)

    def test_prose_mentioning_a_version_is_not_a_heading(self):
        product = self.tree(
            "prose-main",
            {"CHANGELOG.md": "# Changelog\n\n- Bump the thing to 9.9.9\n\n## 1.0.0\n"},
        )
        self.assertEqual(self.resolve(product).version, "1.0.0")

    def test_plain_changelog_beats_an_archived_one(self):
        product = self.tree(
            "arch-main",
            {
                "CHANGELOG-0.x.md": "## 0.1.0\n",
                "CHANGELOG.md": "## 8.2.0\n",
            },
        )
        result = self.resolve(product)
        self.assertEqual(result.version, "8.2.0")
        self.assertEqual(result.source, "arch-main/CHANGELOG.md")

    def test_changelog_with_no_release_heading_is_unpinned(self):
        product = self.tree("empty-cl", {"CHANGELOG.md": "# Changelog\n\nNothing yet.\n"})
        result = self.resolve(product)
        self.assertEqual(result.version, cap.UNPINNED)
        self.assertEqual(result.step_no, 4)
        self.assertIn("ESCALATE", result.note)


class TreeRootTests(CaptureTestCase):
    def test_descends_through_a_same_named_wrapper_directory(self):
        # The real layout of most trees here: listmonk-master/listmonk-master/go.mod
        product = self.tree(
            "wrap-main",
            {"package.json": json.dumps({"version": "6.1.0"})},
            subdir="wrap-main",
        )
        result = self.resolve(product)
        self.assertEqual(result.version, "6.1.0")
        self.assertEqual(result.source, "wrap-main/wrap-main/package.json")
        self.assertIn("one level down", result.note)

    def test_a_flat_tree_is_read_in_place(self):
        product = self.tree("flat-main", {"package.json": json.dumps({"version": "1.0.0"})})
        result = self.resolve(product)
        self.assertEqual(result.source, "flat-main/package.json")
        self.assertNotIn("one level down", result.note)

    def test_a_lone_dot_git_directory_is_never_descended_into(self):
        # `.git` is a directory and can be a tree's only entry, which is the one case the
        # single-child rule alone would get wrong: the version lives in the tree, not inside
        # `.git`. The root-marker check is what stops it.
        self.tree("bare-git", subdir=".git")
        tree = os.path.join(self.root, "bare-git")
        resolved, _listing, hops = cap._resolve_tree_root(tree, cap._list_top_level(tree))
        self.assertEqual(resolved, tree)
        self.assertEqual(hops, [])

    def test_descent_stops_at_the_depth_limit(self):
        product = self.tree(
            "deep-main",
            {"VERSION": "9.9.9\n"},
            subdir=os.path.join("a", "b", "c"),
        )
        # Three wrappers, limit is two, so the version is out of reach and the row escalates
        # rather than the script walking an arbitrarily deep tree.
        result = self.resolve(product)
        self.assertEqual(result.version, cap.UNPINNED)
        self.assertIn("ESCALATE", result.note)

    def test_absent_tree_is_unpinned_and_escalated(self):
        result = self.resolve(cap.Product("gone", "Gone", "gone-main"))
        self.assertEqual(result.version, cap.UNPINNED)
        self.assertIn("not found", result.note)
        self.assertIn("ESCALATE", result.note)

    def test_an_empty_tree_is_unpinned_not_a_crash(self):
        product = self.tree("bare-main")
        self.assertEqual(self.resolve(product).version, cap.UNPINNED)


class GitStepTests(CaptureTestCase):
    @unittest.skipIf(shutil.which("git") is None, "git is not on PATH")
    def test_git_head_wins_over_a_manifest(self):
        product = self.tree("git-main", {"package.json": json.dumps({"version": "1.0.0"})})
        tree = os.path.join(self.root, "git-main")
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        for argv in (
            ["git", "init", "-q", "."],
            ["git", "add", "package.json"],
            ["git", "commit", "-q", "-m", "t"],
        ):
            subprocess.run(argv, cwd=tree, env=env, capture_output=True, check=True, timeout=60)

        result = self.resolve(product)
        self.assertEqual(result.step_no, 1)
        self.assertRegex(result.version, r"^[0-9a-f]{40}([0-9a-f]{24})?$")
        self.assertEqual(result.source, "git -C git-main rev-parse HEAD")

    def test_a_tree_without_git_records_the_miss(self):
        product = self.tree("nogit-main", {"VERSION": "1.2.3\n"})
        self.assertIn("step 1: no .git in the tree", self.resolve(product).note)


class ExternalProductTests(CaptureTestCase):
    def setUp(self):
        super().setUp()
        self.chatwoot = cap.Product("chatwoot", "Chatwoot", cap.EXTERNAL)

    def test_chatwoot_is_unpinned_when_no_version_is_supplied(self):
        result = self.resolve(self.chatwoot)
        self.assertEqual(result.version, cap.UNPINNED)
        self.assertEqual(result.product.vendored_dir, "external")
        self.assertIn("ESCALATE", result.note)

    def test_chatwoot_records_a_supplied_upstream_version(self):
        result = self.resolve(self.chatwoot, chatwoot_version=" v3.16.0 ")
        self.assertEqual(result.version, "v3.16.0")
        self.assertEqual(result.step_name, "supplied")
        self.assertIn("--chatwoot-version", result.source)


class ReadOnlyTests(CaptureTestCase):
    def test_resolving_a_tree_changes_nothing_on_disk(self):
        product = self.tree(
            "ro-main",
            {
                "package.json": json.dumps({"name": "x"}),
                "CHANGELOG.md": "## 1.1.1\n",
                ".env": "SECRET=must-not-be-read\n",
            },
        )
        tree = os.path.join(self.root, "ro-main")

        def snapshot():
            return {
                name: (os.stat(os.path.join(tree, name)).st_size,
                       os.stat(os.path.join(tree, name)).st_mtime_ns)
                for name in sorted(os.listdir(tree))
            }

        before = snapshot()
        result = self.resolve(product)
        self.assertEqual(result.version, "1.1.1")
        self.assertEqual(before, snapshot())

    def test_no_env_value_reaches_the_report(self):
        product = self.tree("env-main", {".env": "SECRET=must-not-be-read\n"})
        result = self.resolve(product)
        report = cap.render([result], self.root)
        self.assertNotIn("must-not-be-read", report)
        self.assertNotIn("SECRET", report)


class ReportTests(CaptureTestCase):
    def _results(self):
        pinned = self.tree("ok-main", {"VERSION": "1.0.0\n"})
        return [
            self.resolve(pinned),
            self.resolve(cap.Product("chatwoot", "Chatwoot", cap.EXTERNAL)),
        ]

    def test_unpinned_rows_raise_a_banner_above_the_table(self):
        report = cap.render(self._results(), self.root)
        banner = report.index("ESCALATE: 1 of 2 products are `UNPINNED`")
        self.assertLess(banner, report.index("| Key |"))
        self.assertIn("`chatwoot`", report)

    def test_every_row_names_its_version_step_and_source(self):
        report = cap.render(self._results(), self.root)
        self.assertIn("| `ok_main` |", report)
        self.assertIn("`1.0.0`", report)
        self.assertIn("2 manifest", report)
        self.assertIn("ok-main/VERSION", report)
        # The plain `key -> version` block, with the step and source alongside.
        self.assertRegex(
            report, r"ok_main\s+-> 1\.0\.0\s+\(step 2 manifest; ok-main/VERSION\)"
        )

    def test_summary_counts_and_names_the_unresolved(self):
        summary = cap.summary_line(self._results())
        self.assertIn("2 products: 1 resolved, 1 UNPINNED.", summary)
        self.assertIn("chatwoot", summary)

    def test_summary_is_quiet_when_everything_resolves(self):
        pinned = self.resolve(self.tree("all-ok", {"VERSION": "1.0.0\n"}))
        self.assertEqual(
            cap.summary_line([pinned]), "1 products: 1 resolved, 0 UNPINNED."
        )


if __name__ == "__main__":
    unittest.main()
