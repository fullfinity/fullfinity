# SPDX-License-Identifier: Apache-2.0
"""Help screenshots are reported when the screen they show changes after they were taken.

A picture keeps showing the old screen with nothing to say so; the fingerprint stamped when it
is taken is the only thing that can. Each part is pinned by changing a small fixture module the
one way that part exists for — and the parts a picture does NOT show (a tab it never opens, a
choice of a field not on it) are pinned the other way, because a report that flags correct
pictures is a report nobody reads.
"""

import os
import shutil
import tempfile

import yaml

from fullfinity.engine.help_gate import check_help
from fullfinity.engine.help_shots import Screens, stale_shots, write_stamps
from fullfinity.engine.testing import TestCase

_MODEL = '''from fullfinity.engine.base import *

KINDS = ["Small", "Large"]


class Widget(Model):
    _verbose_name = "Widget"
    name = Char(max_length=100, description="Widget Name")
    qty = Integer(description="Quantity On Hand")
    kind = Selection(choices=KINDS, description="Kind")
    note = Selection(choices=["Plain", "Fancy"], description="Note Style")
'''


def _form(main_tab_fields, other_tab_fields):
    return {"content": [{"type": "tabs", "content": [
        {"type": "tab", "title": "Main", "anchor": "main",
         "content": [{"type": "field", "name": n} for n in main_tab_fields]},
        {"type": "tab", "title": "Other", "anchor": "other",
         "content": [{"type": "field", "name": n} for n in other_tab_fields]},
    ]}]}


class TestHelpShots(TestCase):
    async def setUp(self):
        await super().setUp()
        self.root = tempfile.mkdtemp(prefix="help_shots_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.mod = os.path.join(self.root, "custom", "fx_shots")
        for sub in ("models", "views", "data", "static/images/help", "pipeline/shots"):
            os.makedirs(os.path.join(self.mod, sub))
        self._write("manifest.yaml", {"name": "Fx Shots", "identifier": "fx_shots"})
        self.model = _MODEL
        self.views = [
            {"data_type": "UiMenu", "name": "Widgets", "identifier": "fx_root_menu"},
            {"data_type": "WindowAction", "name": "All Widgets", "identifier": "fx_widget_action",
             "model": "Widget", "modes": "List, Form"},
            {"data_type": "UiMenu", "name": "All Widgets", "identifier": "fx_widget_menu",
             "parent": "fx_root_menu", "action": "fx_widget_action"},
            {"data_type": "UiView", "identifier": "fx_widget_form", "type": "Form", "model": "Widget",
             "arch": _form(["qty", "kind"], ["name"])},
            {"data_type": "UiView", "identifier": "fx_widget_list", "type": "List", "model": "Widget",
             "arch": {"content": [{"type": "field", "name": "name"}]}},
        ]
        self.shots = [
            {"slug": "widget-form", "app": "fx_root_menu", "action": "fx_widget_action",
             "record": "new", "highlight": [{"field": "qty"}]},
            {"slug": "widget-list", "app": "fx_root_menu", "action": "fx_widget_action"},
            {"slug": "widget-till", "path": "/app/till"},
        ]
        self._save()
        for shot in self.shots:
            open(os.path.join(self.mod, "static/images/help", f"{shot['slug']}.png"), "wb").close()
        write_stamps(self.mod, {s: p for s, p in Screens(self.root).fingerprints(self.mod).items() if p})

    def _write(self, rel, data):
        with open(os.path.join(self.mod, rel), "w") as fh:
            yaml.safe_dump(data, fh, sort_keys=False, allow_unicode=True)

    def _save(self):
        with open(os.path.join(self.mod, "models", "widget.py"), "w") as fh:
            fh.write(self.model)
        self._write("views/views.yaml", self.views)
        self._write("pipeline/shots/widgets.yaml", self.shots)

    def _stale(self):
        self._save()
        stale, untracked = stale_shots(Screens(self.root), self.mod)
        self.assertEqual(untracked, ["widget-till"], "a client route has no view to fingerprint")
        return dict(stale)

    def _view(self, ident):
        return next(v for v in self.views if v.get("identifier") == ident)

    async def test_nothing_changed_nothing_is_stale(self):
        self.assertEqual(self._stale(), {})

    async def test_a_relabelled_field_on_the_screen(self):
        self.model = self.model.replace('"Quantity On Hand"', '"On Hand"')
        self.assertEqual(self._stale(), {"widget-form": ["field labels on it"]})

    async def test_a_field_moved_in_the_shown_tab(self):
        self._view("fx_widget_form")["arch"] = _form(["kind", "qty"], ["name"])
        self.assertEqual(self._stale(), {"widget-form": ["view fx_widget_form"]})

    async def test_a_tab_the_picture_never_opens_is_not_on_it(self):
        self._view("fx_widget_form")["arch"] = _form(["qty", "kind"], ["name", "note"])
        self.assertEqual(self._stale(), {}, "the Other tab's content is not in the picture")

    async def test_a_shot_that_opens_that_tab_sees_it(self):
        self.shots[0]["tab"] = "Other"
        self._save()
        write_stamps(self.mod, {s: p for s, p in Screens(self.root).fingerprints(self.mod).items() if p})
        self._view("fx_widget_form")["arch"] = _form(["qty", "kind"], ["name", "note"])
        self.assertIn("view fx_widget_form", self._stale()["widget-form"])

    async def test_another_modules_inheritance_is_composed_in(self):
        other = os.path.join(self.root, "custom", "fx_shots_extra")
        os.makedirs(os.path.join(other, "views"))
        with open(os.path.join(other, "manifest.yaml"), "w") as fh:
            yaml.safe_dump({"name": "Fx Extra", "identifier": "fx_shots_extra", "depends": ["fx_shots"]}, fh)
        with open(os.path.join(other, "views", "inherit.yaml"), "w") as fh:
            yaml.safe_dump([{"data_type": "UiView", "identifier": "fx_widget_form_extra",
                             "inherited_view": "fx_widget_form", "model": "Widget",
                             "arch": {"operations": [{"action": "add", "target": {"field": "qty"},
                                                      "position": "after",
                                                      "value": {"type": "field", "name": "note"}}]}}], fh)
        self.assertEqual(self._stale(), {"widget-form": ["field labels on it", "view fx_widget_form"]})

    async def test_choices_count_only_for_a_field_on_the_screen(self):
        self.model = self.model.replace('["Plain", "Fancy"]', '["Plain", "Fancy", "Bold"]')
        self.assertEqual(self._stale(), {}, "Note Style is on no screenshot")
        self.model = self.model.replace('KINDS = ["Small", "Large"]', 'KINDS = ["Small", "Medium", "Large"]')
        self.assertEqual(self._stale(), {"widget-form": ["field labels on it"]})

    async def test_a_renamed_menu_is_in_every_picture_of_the_app(self):
        self._view("fx_widget_menu")["name"] = "Every Widget"
        self.assertEqual(self._stale(), {"widget-form": ["the fx_root_menu menus"],
                                         "widget-list": ["the fx_root_menu menus"]})

    async def test_a_list_shot_shows_the_list_not_the_form(self):
        self._view("fx_widget_list")["arch"] = {"content": [{"type": "field", "name": "qty"}]}
        self.assertEqual(self._stale(), {"widget-list": ["field labels on it", "view fx_widget_list"]})

    async def test_a_changed_shot_entry_and_an_unstamped_shot(self):
        self.shots[1]["highlight"] = [{"text": "New"}]
        self.shots.append({"slug": "widget-new", "app": "fx_root_menu", "action": "fx_widget_action"})
        open(os.path.join(self.mod, "static/images/help/widget-new.png"), "wb").close()
        self.assertEqual(self._stale(), {"widget-list": ["its shot entry"],
                                         "widget-new": ["it was never stamped"]})

    async def test_the_help_check_fails_on_it(self):
        """H8: a report is what a session reads past — 115 images went out of date while
        every check stayed green. A changed screen fails until its picture is retaken or
        looked at and stamped."""
        self.model = self.model.replace('"Quantity On Hand"', '"On Hand"')
        self._save()
        self._write("data/help.yaml", [{"data_type": "KbArticle", "identifier": "fx_a", "title": "A",
                                        "content": "<p>Set <strong>On Hand</strong>.</p>"
                                                   '<p><img src="/fx_shots/static/images/help/widget-form.png" alt=""></p>'}])
        self._write("help_coverage.yaml", {"articles": {"fx_a": {"actions": ["fx_widget_action"]}}})
        violations, _report = check_help(self.root, only_module="fx_shots")
        self.assertTrue(any("widget-form.png" in v and "field labels on it" in v and "(H8)" in v
                            for v in violations), violations)

        # Stamping it — "I looked, it still matches" — clears it.
        write_stamps(self.mod, {s: p for s, p in Screens(self.root).fingerprints(self.mod).items() if p})
        violations, _report = check_help(self.root, only_module="fx_shots")
        self.assertEqual([v for v in violations if "(H8)" in v], [])
