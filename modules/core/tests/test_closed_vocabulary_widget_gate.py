# SPDX-License-Identifier: Apache-2.0
"""The static build-time gate over free-text widgets on closed vocabularies
(engine/closed_vocabulary_widget_gate.py).

A `TextInput` on a `Selection`, a `TextInput`/`NumberInput` on a colour, and a `ColorInput`
on an `Integer` all render without complaint — the first two just ask the user to do the
picker's job (type "America/New York" exactly; type "#2563EB"; type a palette index), and
the third cannot save at all. Eight forms shipped that way. This pins each shape, the
exemption for a genuinely free-text colour, and that display widgets are left alone.

Exercised against a synthetic module tree in a temp directory rather than the real repo: a
gate asserted only against current source proves nothing once the source is fixed. The
real tree is asserted clean at the end, so a regression anywhere fails here as well as in
`check --only views`.
"""

import os
import tempfile

from fullfinity.engine.closed_vocabulary_widget_gate import (
    _FREE_TEXT_COLOUR_FIELDS,
    check_closed_vocabulary_widgets,
)
from fullfinity.engine.testing import TestCase

MODEL_SRC = '''
from fullfinity.engine.base import *


class Service(Model):
    _verbose_name = "Service"
    name = Char(max_length=64, description="Name")
    timezone = Selection(choices=["UTC", "Europe/London"], description="Timezone")
    color = Char(max_length=7, description="Colour")
    cover_color = Char(max_length=7, description="Cover Colour")
    rank = Integer(description="Rank")


class Equipment(Model):
    _verbose_name = "Equipment"
    name = Char(max_length=64, description="Name")
    color = Char(max_length=32, description="Colour")


class ServiceExtension(Model):
    __inherit__ = "Service"
    legacy_color = Integer(description="Legacy Colour")
'''


def _module(root, name, model_src, views):
    d = os.path.join(root, "fullfinity", "modules", name)
    os.makedirs(os.path.join(d, "models"), exist_ok=True)
    os.makedirs(os.path.join(d, "views"), exist_ok=True)
    with open(os.path.join(d, "manifest.yaml"), "w") as fh:
        fh.write(f"name: {name}\nidentifier: {name}\ncategory: module_category_tools\n"
                 f"publisher: t\nrequires_engine: 1\nversion: '1.0'\ndependencies: []\n")
    with open(os.path.join(d, "models", "m.py"), "w") as fh:
        fh.write(model_src)
    with open(os.path.join(d, "views", "v.yaml"), "w") as fh:
        fh.write(views)


def _form(model, field, widget, identifier="probe_form_view"):
    return (f"- data_type: UiView\n  identifier: {identifier}\n  type: Form\n"
            f"  model: {model}\n  arch:\n"
            f"  - type: field\n    name: {field}\n    properties:\n      widget: {widget}\n")


class ClosedVocabularyWidgetGateTest(TestCase):
    def _run(self, views):
        with tempfile.TemporaryDirectory() as root:
            _module(root, "probe_mod", MODEL_SRC, views)
            return check_closed_vocabulary_widgets(root)

    async def test_a_selection_drawn_as_free_text_is_flagged(self):
        found = self._run(_form("Service", "timezone", "TextInput"))
        self.assertEqual(len(found), 1, found)
        self.assertIn("Selection drawn with TextInput", found[0])

    async def test_a_selection_drawn_with_a_choice_widget_is_clean(self):
        self.assertEqual(self._run(_form("Service", "timezone", "SelectCombo")), [])

    async def test_a_colour_drawn_as_free_text_is_flagged(self):
        for widget in ("TextInput", "NumberInput", "Textarea"):
            found = self._run(_form("Service", "color", widget))
            self.assertEqual(len(found), 1, (widget, found))
            self.assertIn("colour drawn with", found[0])

    async def test_a_prefixed_colour_name_counts(self):
        found = self._run(_form("Service", "cover_color", "TextInput"))
        self.assertEqual(len(found), 1, found)

    async def test_a_colour_drawn_with_color_input_is_clean(self):
        self.assertEqual(self._run(_form("Service", "color", "ColorInput")), [])

    async def test_color_input_on_a_number_is_flagged(self):
        # Bound through the __inherit__ fragment, which is how the real field types reach a
        # view that names only the base model.
        found = self._run(_form("Service", "legacy_color", "ColorInput"))
        self.assertEqual(len(found), 1, found)
        self.assertIn("Integer drawn with ColorInput", found[0])

    async def test_a_display_widget_on_a_colour_is_not_an_editor(self):
        self.assertEqual(self._run(_form("Service", "color", "Text")), [])
        self.assertEqual(self._run(_form("Service", "timezone", "Badge")), [])

    async def test_a_field_without_colour_in_its_name_is_left_alone(self):
        self.assertEqual(self._run(_form("Service", "rank", "NumberInput")), [])
        self.assertEqual(self._run(_form("Service", "name", "TextInput")), [])

    async def test_the_free_text_colour_exemption_is_by_model_and_field(self):
        self.assertIn("Equipment.color", _FREE_TEXT_COLOUR_FIELDS)
        self.assertEqual(self._run(_form("Equipment", "color", "TextInput")), [])

    async def test_the_real_tree_is_clean(self):
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
        self.assertEqual(check_closed_vocabulary_widgets(repo), [])
