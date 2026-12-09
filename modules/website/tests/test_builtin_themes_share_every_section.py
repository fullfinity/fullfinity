# SPDX-License-Identifier: Apache-2.0
"""The built-in themes are interchangeable: each draws every section, and none has a section of its own.

A page stores its sections by identifier, and a site switches theme at will. A section only one
theme defines renders, under any other theme, with that theme's markup and none of its styles —
or, once the theme is uninstalled, not at all. Nothing raises; the page just looks broken. The
redesign of the five built-ins first shipped 27 such sections, so the rule is pinned rather than
remembered: a new concept goes into the base module's shared vocabulary, and every built-in theme
draws it.

The other half is the reason the redesign happened: a built-in theme that leaves a base section
undrawn makes it fall back to the plain base markup mid-page, which is how the old themes came to
look alike.

Paid and third-party themes live outside `fullfinity/modules` and are not bound by this: they may
add sections of their own, which their buyers know they are choosing.

Run: ./fullfinity-server -c config.yaml test --module website -k share_every_section
"""

import os

import yaml

from fullfinity.engine.testing import TestCase

_MODULES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _identifiers(module: str) -> set:
    path = os.path.join(_MODULES, module, "templates", "section_templates.yaml")
    with open(path, encoding="utf-8") as fh:
        records = yaml.safe_load(fh) or []
    return {r["identifier"] for r in records if r.get("data_type") == "WebsiteSectionTemplate"}


def _builtin_themes() -> list:
    found = []
    for name in sorted(os.listdir(_MODULES)):
        manifest = os.path.join(_MODULES, name, "manifest.yaml")
        if not os.path.isfile(manifest):
            continue
        with open(manifest, encoding="utf-8") as fh:
            if (yaml.safe_load(fh) or {}).get("category") == "module_category_themes":
                found.append(name)
    return found


class TestBuiltinThemesShareEverySection(TestCase):
    async def test_the_builtin_themes_are_found(self):
        self.assertGreaterEqual(len(_builtin_themes()), 5, "the built-in themes were not found")

    async def test_no_builtin_theme_has_a_section_of_its_own(self):
        base = _identifiers("website")
        own = {
            theme: sorted(_identifiers(theme) - base)
            for theme in _builtin_themes()
            if _identifiers(theme) - base
        }
        self.assertEqual(
            own, {},
            "these sections exist in one theme only, so a page using one breaks when its site "
            "switches theme. Define the section in the website module's section_templates.yaml "
            "and draw it in every built-in theme.",
        )

    async def test_every_builtin_theme_draws_every_base_section(self):
        base = _identifiers("website")
        missing = {
            theme: sorted(base - _identifiers(theme))
            for theme in _builtin_themes()
            if base - _identifiers(theme)
        }
        self.assertEqual(
            missing, {},
            "these base sections fall back to the plain base markup in a built-in theme",
        )
