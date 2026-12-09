# SPDX-License-Identifier: Apache-2.0
"""A theme's header bar can be pinned: nothing in the theme's CSS takes `position` away from it.

A theme that draws its own header pins its bar with Bootstrap's classes on its own wrapper —
`fixed-top` for the transparent header that floats over the hero, `sticky-top` for the Sticky
setting. Four shipped themes also wrote `.xx-header { position: relative; }` for the bar's
stacking, which outranked both (same specificity, later stylesheet): the transparent header sat
in the page as an ordinary bar wearing its over-the-hero white text, unreadable on a light page,
and Sticky did nothing. Nothing errors; it was found by switching a site to Obsidian.

So for every theme whose header template puts its pin on a wrapper class, no rule whose selector
is that class alone may declare `position`. Scope it to the unpinned bar instead:
`.xx-header:not(.fixed-top):not(.sticky-top) { position: relative; }`.

Run: ./fullfinity-server -c config.yaml test --module website -k header_can_pin
"""

import pathlib
import re

from fullfinity.engine.testing import TestCase

#: `<div class="ob-header ob-header--{{ layout }} {{ pin }}">` — the wrapper the pin lands on.
_PINNED_WRAPPER = re.compile(r'class="([\w-]+)[^"]*\{\{\s*pin\s*\}\}')
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _repo_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[4]


def _theme_dirs():
    root = _repo_root()
    for base in (root / "fullfinity" / "modules", root / "custom"):
        for header in sorted(base.glob("*/templates/header.jinja")):
            yield header.parent.parent


class TestThemeHeaderCanPin(TestCase):
    def test_no_theme_unpins_its_own_header(self):
        checked, offenders = 0, []
        for module in _theme_dirs():
            match = _PINNED_WRAPPER.search((module / "templates" / "header.jinja").read_text())
            if not match:
                continue
            wrapper = "." + match.group(1)
            checked += 1
            for css_path in sorted((module / "static").rglob("*.css")):
                css = re.sub(r"/\*.*?\*/", "", css_path.read_text(), flags=re.S)
                for selectors, body in _RULE.findall(css):
                    names = [s.strip() for s in selectors.split(",")]
                    if wrapper in names and re.search(r"(^|;)\s*position\s*:", body):
                        offenders.append(f"{css_path.relative_to(_repo_root())}: {wrapper} sets position")

        self.assertGreater(checked, 3, "too few themes pin a header wrapper — the check is passing vacuously")
        self.assertEqual(
            offenders,
            [],
            "A theme sets `position` on the wrapper its header template pins with fixed-top/"
            "sticky-top, so the transparent header never floats and Sticky never sticks. Scope "
            "it to the unpinned bar: `.xx-header:not(.fixed-top):not(.sticky-top) { position: "
            "relative; }`:\n  " + "\n  ".join(offenders),
        )
