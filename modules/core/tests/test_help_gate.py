# SPDX-License-Identifier: Apache-2.0
"""The help-article gate — a shipped help article must keep describing the real screens.

An article is rendered and published whether or not the button it tells you to click still
exists, so nothing but this gate ever says it went stale. Each rule is pinned by breaking a
small fixture module the one way that rule exists for: a green run means nothing unless the
gate is seen failing.
"""

import os
import shutil
import tempfile

import yaml

from fullfinity.engine import help_gate
from fullfinity.engine.help_gate import check_help
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
)

_MODEL = '''from fullfinity.engine.base import *


class Widget(Model):
    _verbose_name = "Widget"
    name = Char(max_length=100, description="Widget Name")
    qty = Integer(description="Quantity On Hand")


class Gadget(Model):
    _verbose_name = "Gadget"
    colour = Char(max_length=20, description="Paint Colour")
'''

_VIEWS = [
    {"data_type": "UiMenu", "name": "Widgets", "identifier": "fx_root_menu"},
    {"data_type": "UiMenu", "name": "Stockroom", "identifier": "fx_stock_menu", "parent": "fx_root_menu"},
    {"data_type": "WindowAction", "name": "All Widgets", "identifier": "fx_widget_action",
     "model": "Widget", "modes": "Form"},
    {"data_type": "UiMenu", "name": "All Widgets", "identifier": "fx_widget_menu",
     "parent": "fx_stock_menu", "action": "fx_widget_action"},
    {"data_type": "UiView", "name": "fx_widget_form", "identifier": "fx_widget_form",
     "type": "Form", "model": "Widget",
     "arch": {"content": [{"type": "actionButton", "properties": {"method": "action_ship"}},
                          {"type": "field", "name": "qty"}]}},
    {"data_type": "UiView", "name": "fx_gadget_form", "identifier": "fx_gadget_form",
     "type": "Form", "model": "Gadget", "arch": {"content": [{"type": "field", "name": "colour"}]}},
]

_CONTENT = (
    '<p>Open <strong>Widgets → Stockroom → All Widgets</strong>, set <strong>Quantity On Hand</strong> '
    'and click <strong>Ship</strong>. That is <em>all</em>.</p>'
    '<p><img src="/fx_help/static/images/shot.png" alt=""></p>'
)


class TestHelpGate(TestCase):
    async def setUp(self):
        await super().setUp()
        self.root = tempfile.mkdtemp(prefix="help_gate_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.mod = os.path.join(self.root, "custom", "fx_help")
        for sub in ("models", "views", "data", "static/images"):
            os.makedirs(os.path.join(self.mod, sub))
        self._write("manifest.yaml", {"name": "Fx Help", "identifier": "fx_help"})
        with open(os.path.join(self.mod, "models", "widget.py"), "w") as fh:
            fh.write(_MODEL)
        self._write("views/views.yaml", _VIEWS)
        open(os.path.join(self.mod, "static/images/shot.png"), "wb").close()
        self.article = {"data_type": "KbArticle", "identifier": "fx_ship_a_widget",
                        "title": "How do I ship a widget?", "content": _CONTENT}
        self.coverage = {"fx_ship_a_widget": {"actions": ["fx_widget_action"],
                                              "menus": ["fx_widget_menu"],
                                              "buttons": ["Widget.action_ship"],
                                              "fields": ["Widget.qty"]}}

    def _write(self, rel, data):
        with open(os.path.join(self.mod, rel), "w") as fh:
            yaml.safe_dump(data, fh, sort_keys=False, allow_unicode=True)

    def _check(self):
        self._write("data/help.yaml", [self.article])
        self._write("help_coverage.yaml", {"articles": self.coverage})
        violations, _report = check_help(self.root, only_module="fx_help")
        return violations

    def _assert_flags(self, rule, needle):
        found = [v for v in self._check() if f"({rule})" in v]
        self.assertTrue(any(needle in v for v in found), f"{rule} not raised for {needle!r}: {found}")

    async def test_the_tree_is_clean(self):
        violations, _report = check_help(REPO_ROOT)
        self.assertEqual(violations, [], "a help article no longer matches its screens:\n  "
                         + "\n  ".join(violations))

    async def test_the_fixture_is_clean(self):
        self.assertEqual(self._check(), [])

    async def test_h1_an_article_needs_an_entry(self):
        self.coverage = {}
        self._assert_flags("H1", "fx_ship_a_widget")

    async def test_h1_an_entry_needs_an_article(self):
        self.coverage["fx_gone"] = {}
        self._assert_flags("H1", "fx_gone")

    async def test_h1_an_article_covered_twice(self):
        """Coverage may be split per app under help_coverage/, so the same article can be
        named in two files — the second would silently win."""
        os.makedirs(os.path.join(self.mod, "help_coverage"))
        with open(os.path.join(self.mod, "help_coverage", "more.yaml"), "w") as fh:
            yaml.safe_dump({"articles": {"fx_ship_a_widget": self.coverage["fx_ship_a_widget"]}}, fh)
        self._assert_flags("H1", "more than one coverage entry")

    async def test_h2_a_covered_action_is_gone(self):
        self.coverage["fx_ship_a_widget"]["actions"] = ["fx_renamed_action"]
        self._assert_flags("H2", "fx_renamed_action")

    async def test_h3_a_covered_button_is_gone(self):
        self.coverage["fx_ship_a_widget"]["buttons"] = ["Widget.action_dispatch"]
        self._assert_flags("H3", "Widget.action_dispatch")

    async def test_h3_a_covered_field_is_gone(self):
        self.coverage["fx_ship_a_widget"]["fields"] = ["Widget.quantity"]
        self._assert_flags("H3", "Widget.quantity")

    async def test_h4_a_quoted_label_is_on_no_screen(self):
        self.article["content"] = _CONTENT.replace("<strong>Ship</strong>", "<strong>Dispatch</strong>")
        self._assert_flags("H4", "Dispatch")

    async def test_h4_a_label_from_another_screen_does_not_count(self):
        """The case that scoped the check: "Paint Colour" is a real label, but on the Gadget
        form — an article about widgets that quotes it is describing a screen it does not
        cover (a setup article kept an "Income Account" setting that way)."""
        self.article["content"] = _CONTENT + "<p>Then set <strong>Paint Colour</strong>.</p>"
        self._assert_flags("H4", "Paint Colour")

    async def test_h4_a_field_label_not_on_the_view_does_not_count(self):
        """"Widget Name" is a field of Widget, but no Widget view shows it."""
        self.article["content"] = _CONTENT + "<p>Type a <strong>Widget Name</strong>.</p>"
        self._assert_flags("H4", "Widget Name")

    async def test_h4_a_menu_path_is_not_a_chain(self):
        self.article["content"] = _CONTENT.replace(
            "Widgets → Stockroom → All Widgets", "Widgets → All Widgets")
        self._assert_flags("H4", "Widgets → All Widgets")

    async def test_h4_emphasis_is_not_checked(self):
        self.article["content"] = _CONTENT + "<p><em>Nothing on screen says this.</em></p>"
        self.assertEqual(self._check(), [])

    async def test_h5_an_image_is_missing(self):
        os.remove(os.path.join(self.mod, "static/images/shot.png"))
        self._assert_flags("H5", "shot.png")

    async def test_h6_a_link_to_no_article(self):
        self.article["slug"] = "ship-a-widget"
        self.article["content"] = _CONTENT + (
            '<p>See <a href="/help/article/ship-a-widget">this</a> and '
            '<a href="/help/article/pack-a-widget">that</a>.</p>')
        found = [v for v in self._check() if "(H6)" in v]
        self.assertEqual(len(found), 1, found)
        self.assertIn("pack-a-widget", found[0])

    async def test_h7_a_panel_placed_by_its_side(self):
        """"In the panel on the right" sent readers to the wrong side of three forms: the
        details panel is on the left of most of them, and every side mirrors in Arabic."""
        self.article["content"] = _CONTENT + (
            "<p>In the panel on <em>the right</em>, check the <em>left-hand</em> panel.</p>")
        found = [v for v in self._check() if "(H7)" in v]
        self.assertEqual(len(found), 2, found)

    async def test_h7_naming_the_panel_passes(self):
        self.article["content"] = _CONTENT + "<p>In the details panel, check the date.</p>"
        self.assertEqual(self._check(), [])

    async def test_wizard_footer_buttons_and_row_actions_count(self):
        """A wizard footer's `buttons:` and a list's `rowActions:` are untyped entries carrying
        `method` themselves — still buttons the reader clicks."""
        views = [dict(v) for v in _VIEWS] + [{
            "data_type": "UiView", "name": "fx_wizard", "identifier": "fx_wizard", "type": "Wizard",
            "model": "Widget", "arch": {"content": [
                {"type": "footer", "buttons": [{"label": "Pack Now", "method": "action_pack"}]},
                {"type": "field", "name": "qty", "properties": {
                    "rowActions": [{"icon": "X", "method": "action_unpack", "tooltip": "Unpack"}]}},
            ]}}]
        self._write("views/views.yaml", views)
        self.coverage["fx_ship_a_widget"]["buttons"] = ["Widget.action_pack", "Widget.action_unpack"]
        self.article["content"] = _CONTENT + "<p>Click <strong>Pack Now</strong> or <strong>Unpack</strong>.</p>"
        self.assertEqual(self._check(), [])

    async def test_site_pages_count_their_template_and_island_text(self):
        os.makedirs(os.path.join(self.mod, "templates"))
        with open(os.path.join(self.mod, "templates", "shop.jinja"), "w") as fh:
            fh.write('<button>{{ t("Add to Basket") }}</button>')
        self.article["content"] = _CONTENT + "<p>Click <strong>Add to Basket</strong>.</p>"
        self._assert_flags("H4", "Add to Basket")          # not covered yet
        self.coverage["fx_ship_a_widget"]["site"] = ["fx_help"]
        self.assertEqual(self._check(), [])

    async def test_derived_button_label_counts(self):
        """`action_ship` has no `label:`, so the screen shows "Ship" — the article may quote it."""
        self.assertNotIn("Ship", str(_VIEWS))
        self.assertEqual(self._check(), [])

    async def test_uncovered_buttons_are_reported_not_failed(self):
        views = [dict(v) for v in _VIEWS]
        form = next(i for i, v in enumerate(views) if v["identifier"] == "fx_widget_form")
        views[form] = {**views[form], "arch": {"content": [
            {"type": "actionButton", "properties": {"method": "action_ship"}},
            {"type": "actionButton", "properties": {"method": "action_scrap"}},
            {"type": "field", "name": "qty"}]}}
        self._write("views/views.yaml", views)
        self._write("data/help.yaml", [self.article])
        self._write("help_coverage.yaml", {"articles": self.coverage})
        violations, report = check_help(self.root, only_module="fx_help")
        self.assertEqual(violations, [])
        self.assertTrue(any("action_scrap" in line for line in report), report)

    # H9: an article with no image says why, so "screenshots later" cannot ship silently.

    async def test_h9_an_article_without_images_must_say_why(self):
        self.article["content"] = "<p>Set <strong>Quantity On Hand</strong>.</p>"
        self._assert_flags("H9", "does not say why")

    async def test_h9_a_reason_is_enough(self):
        self.article["content"] = "<p>Set <strong>Quantity On Hand</strong>.</p>"
        self.coverage["fx_ship_a_widget"]["no_images"] = "A troubleshooting checklist."
        self.assertEqual([v for v in self._check() if "(H9)" in v], [])

    async def test_h9_an_article_with_images_declares_none(self):
        self.coverage["fx_ship_a_widget"]["no_images"] = "A troubleshooting checklist."
        self._assert_flags("H9", "still declared as having none")
