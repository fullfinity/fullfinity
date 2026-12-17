# SPDX-License-Identifier: Apache-2.0
"""A form island shows its shape before its script has run, and its scripts are requested at once.

The place a form island goes used to be empty until its script loaded — on fullfinity.com/try the
card held nothing but its footnote — and the script was requested only after the framework had
started. `engine/island_placeholders.py` fixes both on the finished page. What is pinned here:

* the rows the server draws for each case in every module's `tests/island_placeholder_cases.json`
  (this module's holds the product's; the browser half,
  that each island draws those controls, is `app/src/utils/islandPlaceholders.test.js`);
* every declared shape has a case, and belongs to an island its module registers;
* no island name is registered by two modules — a page loads every script registering the name
  it draws and the last one wins, so a shop's product page could draw the app store's review
  form (both called it `ReviewForm`);
* where the placeholder and the preloads land in a page.
"""
import collections
import glob
import json
import os
import re

from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.island_placeholders import ROW_CONTROLS, finish_page, load_shapes, rows
from fullfinity.engine.island_scripts import ISLAND
from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
# Each module's cases sit in its own tests/ folder (this one holds the product's), so a checkout
# carrying only some of the modules checks the ones it has.
CASE_FILES = ("fullfinity/modules/*/tests/island_placeholder_cases.json",
              "fullfinity/enterprise/*/tests/island_placeholder_cases.json",
              "custom/*/tests/island_placeholder_cases.json")


def _module_scripts():
    for pattern in ("fullfinity/modules/*/static/src/js/components.js",
                    "fullfinity/enterprise/*/static/src/js/components.js",
                    "custom/*/static/src/js/components.js"):
        yield from glob.glob(os.path.join(ROOT, pattern))


class TestIslandPlaceholders(TestCase):
    async def setUp(self):
        self.cases = []
        for pattern in CASE_FILES:
            for path in sorted(glob.glob(os.path.join(ROOT, pattern))):
                with open(path, encoding="utf-8") as handle:
                    self.cases += json.load(handle)

    def test_each_case_draws_its_rows(self):
        for case in self.cases:
            shapes = load_shapes([os.path.join(ROOT, case["module"])])
            self.assertIn(case["island"], shapes)
            drawn = rows(shapes[case["island"]], case["props"], frozenset(case.get("islands", [])))
            self.assertEqual(drawn, case["rows"], f"{case['island']} with {case['props']}")

    def test_every_shape_has_a_case_and_a_registered_island(self):
        covered = {(case["module"], case["island"]) for case in self.cases}
        for path in glob.glob(os.path.join(ROOT, "*", "*", "static", "src", "js", "placeholders.json")) + \
                glob.glob(os.path.join(ROOT, "fullfinity", "*", "*", "static", "src", "js", "placeholders.json")):
            module_dir = path[: -len("/static/src/js/placeholders.json")]
            module = os.path.relpath(module_dir, ROOT)
            with open(os.path.join(module_dir, "static", "src", "js", "components.js"), encoding="utf-8") as handle:
                registered = set(ISLAND.findall(handle.read()))
            for island in load_shapes([module_dir]):
                self.assertIn(island, registered,
                              f"{module}/placeholders.json shapes {island}, which its components.js does not register")
                self.assertIn((module, island), covered,
                              f"add a case for {island} to {module}/tests/island_placeholder_cases.json")

    def test_no_island_name_is_registered_by_two_modules(self):
        owners = collections.defaultdict(set)
        for path in _module_scripts():
            module = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(path)))))
            with open(path, encoding="utf-8") as handle:
                for island in ISLAND.findall(handle.read()):
                    owners[island].add(module)
        shared = {island: sorted(modules) for island, modules in owners.items() if len(modules) > 1}
        self.assertEqual(shared, {}, "rename one of each pair: a page loads every script registering the "
                                     "name it draws, and whichever registers last is what it shows")

    def test_an_unknown_row_raises(self):
        from fullfinity.engine.island_placeholders import _validate

        for bad in (["feild"], [{"if": "open", "then": ["buton"]}], [{"each": "fields", "type": {"x": "check"}}], "field"):
            with self.assertRaises(ConfigurationError):
                _validate("X", bad, "test")
        self.assertEqual(set(ROW_CONTROLS), {"field", "pair", "inline", "textarea", "check", "button", "stars"})

    def test_the_finished_page(self):
        shapes = {"Signup": [{"if": "open", "then": ["field", "button"]}]}
        manifest = [
            {"url": "/site/components.js?v=1", "islands": ["Signup"], "hosts": [], "uses": ["Extra"]},
            {"url": "/extra/components.js?v=2", "islands": ["Extra"], "hosts": [], "uses": []},
            {"url": "/unused/components.js?v=3", "islands": ["Other"], "hosts": [], "uses": []},
        ]
        page = (
            '<html><head></head><body>'
            '<div class="card" data-component="Signup" data-props=\'{"open": true}\'><p>note</p></div>'
            '<div data-component="Signup" data-props=\'{"open": false}\'></div>'
            '<div data-component="Unshaped"></div>'
            '<script>const s = \'<div data-component="Signup">\';</script>'
            '<script type="importmap">{"imports": {}}</script>'
            '<script type="module" src="/core/framework.js"></script></body></html>'
        )
        html = finish_page(page, shapes, frozenset(), manifest, "/core/vendor.bundle.js?v=9")

        # Inside the mount, ahead of what the template put there (the island clears both).
        opened = 'data-props=\'{"open": true}\'><div class="ff-island-placeholder" aria-hidden="true">'
        self.assertIn(opened, html)
        self.assertIn('<span class="ff-skeleton ff-ph-button"></span></div></div><p>note</p>', html)
        self.assertEqual(html.count('class="ff-island-placeholder"'), 1)   # `open` false draws no rows
        self.assertIn('<div data-component="Unshaped"></div>', html)
        self.assertIn("const s = '<div data-component=\"Signup\">';", html)  # script text untouched

        # After the import map, the bundle first, then the island's script and what it looks up.
        preloads = re.findall(r'<link rel="modulepreload" href="([^"]+)">', html)
        self.assertEqual(preloads, ["/core/vendor.bundle.js?v=9", "/site/components.js?v=1", "/extra/components.js?v=2"])
        self.assertLess(html.index("importmap"), html.index("modulepreload"))

    def test_a_page_with_no_island_gets_no_preload(self):
        page = '<html><body><script type="importmap">{}</script></body></html>'
        self.assertEqual(finish_page(page, {}, frozenset(), [], "/b.js"), page)

    def test_a_shape_declared_twice_raises(self):
        with self.assertRaises(ConfigurationError):
            load_shapes([os.path.join(ROOT, "fullfinity/modules/core"), os.path.join(ROOT, "fullfinity/modules/core")])
