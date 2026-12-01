# SPDX-License-Identifier: Apache-2.0
"""Anything drawn inside the themed website takes its colour scheme from the PAGE, never the OS.

The base web template decides a page's scheme once — light, or dark only when the theme supports
it — and states it as `data-theme` on the root, flipping the `--theme-*` roles to match. A
stylesheet that keys on `@media (prefers-color-scheme: dark)` instead asks the visitor's computer,
and renders without complaint: the App Store painted near-black cards, search box and sort menu
onto a light theme for anyone whose OS was in dark mode, with its filter labels light-on-light; the
shared toasts and the marketing phone mock-up did the same. Use the theme roles (which already
follow the page) or `:root[data-theme="dark"]`.

Scope: module static assets (islands, theme CSS) and templates rendered into the themed shell.
A template that is its own document (`<html`) has no website theme to follow, so the OS is the
only signal it has — those are exempt. Scanning stays in sync with the tree by construction; the
synthetic cases below pin that the scanner can actually see the pattern.
"""

import os
import re
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")
_PATTERN = re.compile(r"@media\s*\(\s*prefers-color-scheme", re.IGNORECASE)
_SKIP_DIRS = {"node_modules", "__pycache__", "tests", "dist"}


def find_os_scheme_styles(root):
    """`path:line` of every OS-keyed scheme rule in a themed-site asset under `root`."""
    found = []
    for base in SCAN_ROOTS:
        for dirpath, dirnames, filenames in os.walk(os.path.join(root, base)):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            parts = dirpath.replace(os.sep, "/").split("/")
            for name in filenames:
                if name.endswith((".css", ".js")) and "static" in parts:
                    pass
                elif name.endswith(".jinja") and "templates" in parts:
                    pass
                else:
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                if name.endswith(".jinja") and re.search(r"<html[\s>]", text, re.IGNORECASE):
                    continue  # its own document — no site theme to follow
                for lineno, line in enumerate(text.splitlines(), 1):
                    if _PATTERN.search(line):
                        found.append(f"{os.path.relpath(path, root)}:{lineno}")
    return found


class TestSiteSchemeGate(TestCase):
    async def test_tree_is_clean(self):
        self.assertEqual(find_os_scheme_styles(REPO_ROOT), [])

    def _scan(self, rel, content):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as fh:
                fh.write(content)
            return find_os_scheme_styles(root)

    async def test_flags_os_keyed_rule_in_island_css_and_fragment(self):
        rule = ".x{color:#000}\n@media (prefers-color-scheme:dark){.x{color:#fff}}\n"
        self.assertEqual(len(self._scan("custom/m/static/src/js/components.js", rule)), 1)
        self.assertEqual(len(self._scan("fullfinity/modules/m/static/css/main.css", rule)), 1)
        self.assertEqual(len(self._scan("fullfinity/enterprise/m/templates/part.jinja", rule)), 1)

    async def test_allows_page_keyed_rules_and_standalone_documents(self):
        self.assertEqual(self._scan(
            "custom/m/static/css/main.css", ':root[data-theme="dark"] .x{color:#fff}\n'), [])
        # The scheme DECIDER reads the OS through matchMedia — that is the one legitimate reader.
        self.assertEqual(self._scan(
            "custom/m/static/src/js/a.js", 'matchMedia("(prefers-color-scheme: dark)")\n'), [])
        self.assertEqual(self._scan(
            "custom/m/templates/page.jinja",
            "<!doctype html><html><style>@media (prefers-color-scheme:dark){}</style></html>"), [])
