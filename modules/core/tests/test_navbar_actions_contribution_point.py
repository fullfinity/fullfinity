# SPDX-License-Identifier: Apache-2.0
"""There is ONE place a module contributes a header control, and it contributes DATA.

Two failures shaped this, in order.

The first was reach. The base template's navigation bar is a fallback — it renders only for a site
that has chosen no header style — so a module that patched it shipped a control that existed on an
unconfigured site and silently nowhere else. The shop's cart was lost that way on every real
storefront.

The second was ownership. The fix for the first was a Jinja block every header pasted in, which
meant modules contributed finished markup: `<li class="nav-item ms-2">` with `nav-link` inside.
Those are Bootstrap classes that only lay out inside `ul.navbar-nav`, so a theme whose header is
not a Bootstrap navbar had to build a list it did not want and then write CSS to undo the spacing
and type it had been handed. Every such theme undid it differently — the cart looked like a
different control in each one — and a theme author who did not know to do it got bullet points
floating over their header. Nothing reported any of it.

So a module now contributes a DESCRIPTOR (`WebController.navbar_actions`): what the control is, not
how it looks. Each header renders the same list in its own markup. These tests keep both failures
from returning — the markup channel from coming back, and any header from quietly not drawing.

Run: ./fullfinity-server -c config.yaml test --module core -k navbar_actions
"""

import glob
import os

from fullfinity.engine.testing import TestCase

_MODULES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SHELL = os.path.join(_MODULES_DIR, "core", "templates", "web_base_template.jinja")
_WEB_CONTROLLER = os.path.join(_MODULES_DIR, "core", "routes", "web.py")


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class TestNavbarActionsContributionPoint(TestCase):
    def test_the_contribution_point_is_a_controller_method(self):
        self.assertIn(
            "async def navbar_actions(self",
            _read(_WEB_CONTROLLER),
            "there is no `navbar_actions` hook on the web controller, so a module has nowhere "
            "to contribute a header control that every header will draw",
        )

    def test_the_built_in_bar_renders_the_contributions(self):
        shell = _read(_SHELL)
        self.assertIn(
            "for action in navbar_actions",
            shell,
            "the built-in navigation bar no longer draws the contributed controls, so a site "
            "with no chosen header style loses its cart",
        )
        self.assertIn(
            "data-component=\"{{ action.component }}\"",
            shell,
            "the built-in bar draws the link but never mounts the island over it, so the cart "
            "renders as a plain link with no count and no mini-cart",
        )

    def test_the_markup_channel_is_gone(self):
        """The block, its anchor and its composer must all be absent together.

        Leaving any one of them is worse than leaving all three: a module would find a
        contribution point that still exists, contribute markup to it, and no header would draw
        it — the original failure, reintroduced by a half-removal.
        """
        self.assertFalse(
            os.path.exists(os.path.join(_MODULES_DIR, "core", "templates", "navbar_actions.jinja")),
            "the navbar_actions markup block is back; a module contributing to it would be "
            "contributing Bootstrap markup that no theme asked for",
        )
        self.assertNotIn(
            'data-anchor="navbar-actions"',
            _read(_SHELL),
            "the base template carries the navbar-actions anchor again — an invitation to patch "
            "the FALLBACK bar, which is how the cart went missing from every configured site",
        )
        self.assertNotIn(
            "get_navbar_actions_template",
            _read(_WEB_CONTROLLER),
            "the composer for the retired markup block is back",
        )

    def test_no_module_contributes_navbar_markup(self):
        offenders = []
        for path in sorted(glob.glob(os.path.join(_MODULES_DIR, "*", "templates", "*_ext.jinja"))):
            if "navbar-actions" in _read(path) or "navbar_actions" in _read(path):
                offenders.append(os.path.relpath(path, _MODULES_DIR))
        self.assertFalse(
            offenders,
            f"{len(offenders)} module(s) still contribute navbar markup through a template "
            f"extension: {offenders}. Contribute a descriptor from `navbar_actions` instead — "
            "markup carries this module's Bootstrap classes into every theme that receives it.",
        )
