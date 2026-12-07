# SPDX-License-Identifier: Apache-2.0
"""The static build-time gate over `depends:` file references (engine/seed_depends_gate.py).

`depends:` on a seed record names a FILE relative to the declaring one — never a record
identifier. Writing an identifier there is the natural mistake, because "this view depends on
that view" reads perfectly in YAML and resolves to nothing.

Nothing used to catch it. `import_view` opens the path literally, so the failure surfaced as a
bare `FileNotFoundError` inside `create_database` → `import_views`: the install dies, and
because the test runner creates its own database, the whole suite dies with it before a single
test runs. A one-line YAML typo presented as "the entire suite is unrunnable", with no line
number and nothing pointing at the file that caused it.

What matters in the tests below is that the gate resolves paths EXACTLY as `import_view` does.
A gate that is stricter blocks working YAML (relative parent paths, bare names taking any of
three extensions); one that is looser misses the breakage it exists to catch. Each resolution
rule is therefore its own case, alongside the three diagnostics — same-file identifier,
cross-file identifier, and a name that is nothing at all — since the whole point of the gate
is telling the author which of those they did.

Runs against a synthetic tree in a temp directory: a gate asserted only against current source
proves nothing once the source is fixed, and mutating real module files to test it is how you
break someone else's running upgrade.
"""

import os
import tempfile

from fullfinity.engine.seed_depends_gate import check_seed_depends
from fullfinity.engine.testing import TestCase


def _write(root, module, subdir, filename, body):
    directory = os.path.join(root, "fullfinity", "modules", module, subdir)
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, filename), "w") as handle:
        handle.write(body)


def _view(identifier, depends=None):
    entry = "- "
    if depends is not None:
        entry += f"depends: {depends}\n  "
    return (
        f"{entry}data_type: UiView\n  identifier: {identifier}\n"
        f"  type: Form\n  model: Thing\n  arch: []\n"
    )


class SeedDependsGateTest(TestCase):
    def _root(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, directory, ignore_errors=True)
        return directory

    # --- resolution: what must NOT be reported -------------------------------------------

    async def test_bare_name_resolving_to_a_sibling_yaml_is_clean(self):
        root = self._root()
        _write(root, "shop", "views", "base_views.yaml", _view("base_view"))
        _write(root, "shop", "views", "extra_views.yaml", _view("extra_view", "base_views"))

        self.assertEqual([], check_seed_depends(root))

    async def test_an_explicit_extension_is_used_as_written(self):
        root = self._root()
        _write(root, "shop", "views", "base_views.yaml", _view("base_view"))
        _write(root, "shop", "views", "extra_views.yaml", _view("extra_view", "base_views.yaml"))

        self.assertEqual([], check_seed_depends(root))

    async def test_a_relative_path_out_of_the_views_dir_is_clean(self):
        """`../security/security.yaml` is the single commonest real usage."""
        root = self._root()
        _write(root, "shop", "security", "security.yaml", "- data_type: Group\n  identifier: g\n")
        _write(root, "shop", "views", "v.yaml", _view("v", "../security/security.yaml"))

        self.assertEqual([], check_seed_depends(root))

    async def test_a_bare_name_also_resolves_to_yml_and_json(self):
        """`import_view` probes .yaml, .yml then .json — the gate must accept all three."""
        for extension in ("yml", "json"):
            root = self._root()
            _write(root, "shop", "views", f"base_views.{extension}", "[]")
            _write(root, "shop", "views", "v.yaml", _view("v", "base_views"))

            self.assertEqual([], check_seed_depends(root), f"a .{extension} dependency")

    async def test_a_list_of_valid_dependencies_is_clean(self):
        root = self._root()
        _write(root, "shop", "views", "a.yaml", _view("a"))
        _write(root, "shop", "views", "b.yaml", _view("b"))
        _write(root, "shop", "views", "v.yaml", _view("v", "[a, b]"))

        self.assertEqual([], check_seed_depends(root))

    async def test_a_record_with_no_depends_is_clean(self):
        root = self._root()
        _write(root, "shop", "views", "v.yaml", _view("v"))

        self.assertEqual([], check_seed_depends(root))

    # --- diagnostics: the three ways it goes wrong ----------------------------------------

    async def test_an_identifier_from_the_same_file_names_that_confusion(self):
        """The most confusing form: the name IS declared — right there — just not as a file."""
        root = self._root()
        _write(
            root, "shop", "views", "wizard_views.yaml",
            _view("line_list_view") + _view("wizard_view", "line_list_view"),
        )

        violations = check_seed_depends(root)

        self.assertEqual(1, len(violations))
        self.assertIn("THIS SAME FILE", violations[0])
        self.assertIn("declaration order", violations[0])

    async def test_an_identifier_from_another_file_suggests_the_right_value(self):
        root = self._root()
        _write(root, "shop", "views", "base_views.yaml", _view("base_view"))
        _write(root, "shop", "views", "v.yaml", _view("v", "base_view"))

        violations = check_seed_depends(root)

        self.assertEqual(1, len(violations))
        self.assertIn("record identifier, not a file", violations[0])
        # The fix, spelled out — the file that actually defines it, minus its extension.
        self.assertIn("write `depends: base_views`", violations[0])

    async def test_a_name_that_is_neither_a_file_nor_an_identifier_is_reported_plainly(self):
        root = self._root()
        _write(root, "shop", "views", "v.yaml", _view("v", "no_such_thing"))

        violations = check_seed_depends(root)

        self.assertEqual(1, len(violations))
        self.assertIn("resolves to no file", violations[0])

    async def test_every_bad_entry_in_a_list_is_reported(self):
        """One report per broken reference, so a fix pass isn't a game of whack-a-mole."""
        root = self._root()
        _write(root, "shop", "views", "v.yaml", _view("v", "[missing_one, missing_two]"))

        self.assertEqual(2, len(check_seed_depends(root)))

    async def test_a_non_string_depends_is_reported_rather_than_crashing(self):
        root = self._root()
        _write(root, "shop", "views", "v.yaml", _view("v", "12"))

        violations = check_seed_depends(root)

        self.assertEqual(1, len(violations))
        self.assertIn("is not a string", violations[0])

    # --- coverage --------------------------------------------------------------------------

    async def test_seed_dirs_other_than_views_are_covered(self):
        """`depends:` is a seed-record property; data/security/templates/demo carry it too."""
        for subdir in ("data", "security", "templates", "demo"):
            root = self._root()
            _write(root, "shop", subdir, "s.yaml", _view("s", "missing_file"))

            self.assertEqual(1, len(check_seed_depends(root)), f"a broken depends in {subdir}/")

    async def test_a_file_outside_the_import_subdirs_is_ignored(self):
        """`import_views` never reads it, so a `depends:` there cannot break an install."""
        root = self._root()
        _write(root, "shop", "tests", "fixture.yaml", _view("f", "missing_file"))

        self.assertEqual([], check_seed_depends(root))

    async def test_only_module_scopes_the_scan(self):
        root = self._root()
        _write(root, "shop", "views", "v.yaml", _view("v", "missing_file"))
        _write(root, "other", "views", "v.yaml", _view("w", "missing_file"))

        self.assertEqual(2, len(check_seed_depends(root)))
        self.assertEqual(1, len(check_seed_depends(root, only_module="shop")))

    async def test_enterprise_and_custom_areas_are_scanned(self):
        for area in ("enterprise", "custom"):
            root = self._root()
            # Where each root really is: `fullfinity/enterprise`, and `custom/` at the top.
            base = [area] if area == "custom" else ["fullfinity", area]
            directory = os.path.join(root, *base, "app", "views")
            os.makedirs(directory)
            with open(os.path.join(directory, "v.yaml"), "w") as handle:
                handle.write(_view("v", "missing_file"))

            self.assertEqual(1, len(check_seed_depends(root)), f"a broken depends under {area}/")

    async def test_the_shipped_tree_has_no_unresolvable_depends(self):
        """The gate must be clean on real source, or it gets switched off."""
        repo_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
        )
        self.assertEqual([], check_seed_depends(repo_root))
