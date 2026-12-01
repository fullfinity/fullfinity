# SPDX-License-Identifier: Apache-2.0
"""One default-widget table, and every widget it names is real.

The answer to "what does a field with no `widget:` look like" was written seven times and
three copies named widgets that do not exist (`FileUpload`, `Textarea`, `JsonInput`), so a
File field on a form, a Text field the Builder placed, and a JSON field in its views were
drawn as nothing. Now there is one table (`engine/default_widgets.py`); this pins that every
name in it is registered with the client and that the browser reads this same table.
"""

import json
import os
import re

from fullfinity.engine import default_widgets
from fullfinity.engine.testing import TestCase

_CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(_CORE)))


class DefaultWidgetTableTest(TestCase):
    def _registered(self):
        with open(os.path.join(_CORE, "models", "_field_widgets.json")) as fh:
            return set(json.load(fh)["widgets"])

    def test_every_default_widget_is_registered(self):
        named = (
            set(default_widgets.FORM.values())
            | set(default_widgets.LIST_DISPLAY.values())
            | set(default_widgets.LIST_EDIT.values())
            | {default_widgets.PHONE, default_widgets.AVATAR, default_widgets.URL, default_widgets.FORM_FALLBACK}
        )
        self.assertEqual(
            sorted(named - self._registered()),
            [],
            "A default widget the client does not register draws the field as NOTHING.",
        )

    def test_the_browser_reads_this_table(self):
        path = os.path.join(_REPO, "app", "src", "utils", "sharedVocabulary.generated.js")
        if not os.path.exists(path):
            self.skipTest("frontend source not shipped in this tree")
        with open(path) as fh:
            source = fh.read()
        match = re.search(r"export const DEFAULT_WIDGETS = (\{.*?\n\});", source, re.S)
        self.assertIsNotNone(match, "sharedVocabulary.generated.js carries no DEFAULT_WIDGETS — rebuild")
        generated = json.loads(match.group(1))
        self.assertEqual(
            generated,
            {
                "form": default_widgets.FORM,
                "formFallback": default_widgets.FORM_FALLBACK,
                "listDisplay": default_widgets.LIST_DISPLAY,
                "listEdit": default_widgets.LIST_EDIT,
                "phone": default_widgets.PHONE,
                "avatar": default_widgets.AVATAR,
                "url": default_widgets.URL,
            },
            "The browser's default widgets differ from engine/default_widgets.py — rebuild.",
        )

    def test_a_list_widget_is_redundant_only_when_both_modes_agree(self):
        selection = {"type": "Selection"}
        # Badge is the read-only default but not the editable one: keeping it is a choice.
        self.assertFalse(default_widgets.redundant_widget("Badge", selection, "list"))
        self.assertTrue(default_widgets.redundant_widget("Checkbox", {"type": "Boolean"}, "list"))
        self.assertTrue(default_widgets.redundant_widget("Switch", {"type": "Boolean"}, "form"))
        self.assertFalse(default_widgets.redundant_widget("Checkbox", {"type": "Boolean"}, "form"))
        self.assertEqual(default_widgets.form_widget({"type": "Char", "phone": True}), "Phone")

    def test_a_relation_to_a_person_is_drawn_with_their_face(self):
        """`_avatar_field` on the related model reaches the relation as `avatar_field`, and
        that ROLE wins over the type on every surface — a salesperson looked like a face on
        one screen and a plain dropdown on the next because each view decided for itself."""
        person = {"type": "ManyToOne", "avatar_field": "image"}
        self.assertEqual(default_widgets.form_widget(person), "AvatarCombo")
        self.assertEqual(default_widgets.list_widget(person), "AvatarCombo")
        self.assertEqual(default_widgets.list_widget(person, editable=True), "AvatarCombo")
        self.assertTrue(default_widgets.redundant_widget("AvatarCombo", person, "form"))
        # Not a person: the type decides, and an authored AvatarCombo is a deliberate choice.
        thing = {"type": "ManyToOne"}
        self.assertEqual(default_widgets.form_widget(thing), "DataCombo")
        self.assertFalse(default_widgets.redundant_widget("AvatarCombo", thing, "form"))
        # A collection of people is not a single face.
        self.assertEqual(default_widgets.form_widget({"type": "ManyToMany", "avatar_field": "image"}), "MultiCombo")

    async def test_the_people_models_declare_their_picture(self):
        from fullfinity.engine.base import get_model

        for model in ("User", "Contact"):
            self.assertEqual(get_model(model)._avatar_field, "image", model)
        # ...and the registry carries it onto every relation pointing at one of them.
        from fullfinity.engine.middleware import get_registry

        self.assertEqual(get_registry("Contact")["parent"]["avatar_field"], "image")
        self.assertIsNone(get_registry("Contact")["company"]["avatar_field"])

    def test_a_web_address_is_a_link_on_every_surface(self):
        """`Char(url=True)` is a ROLE, like `phone=True`: drawn as a link, with an open icon
        while editing — on forms, list cells and kanban cards alike, without the view saying so."""
        url = {"type": "Char", "url": True}
        self.assertEqual(default_widgets.form_widget(url), "Url")
        self.assertEqual(default_widgets.list_widget(url), "Url")
        self.assertEqual(default_widgets.list_widget(url, editable=True), "Url")
        self.assertTrue(default_widgets.redundant_widget("Url", url, "form"))
        # A plain Char stays a text box, and an authored Url on one is a deliberate choice.
        self.assertEqual(default_widgets.form_widget({"type": "Char"}), "TextInput")
        self.assertFalse(default_widgets.redundant_widget("Url", {"type": "Char"}, "form"))

