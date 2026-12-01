# SPDX-License-Identifier: Apache-2.0
"""A count shown as text says its noun through `countLabel`, never a fixed plural suffix.

`suffix: ' Tasks'` read "1 Tasks" on a project card, and it could not be translated at all:
one stored word is wrong for most counts in a language with more plural forms. It rendered
without complaint, so the views check refuses it, and `countLabel: {one, other}` takes its
place — chosen per count in the reader's language, and extracted as a plural catalogue entry.

Run: ./fullfinity-server -c config.yaml test --module core -k test_count_label_prop
"""

import os
import tempfile

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.translation import extract_strings_from_yaml, extract_yaml_plural_pairs
from fullfinity.engine.view_prop_schema import validate_properties

TASKS = {"one": "{count} task", "other": "{count} tasks"}


class CountLabelPropTest(TestCase):
    async def test_a_plural_suffix_on_a_count_is_refused(self):
        for suffix in (" Tasks", " replies", " days"):
            with self.assertRaises(UserError):
                validate_properties({"widget": "Text", "suffix": suffix}, element_type="field")

    async def test_units_and_input_captions_still_pass(self):
        for suffix in (" h", " km", " min", " registered", " enrolled"):
            validate_properties({"widget": "Text", "suffix": suffix}, element_type="field")
        # Beside an input box a unit is a caption, not a count.
        validate_properties({"suffix": " days"}, element_type="field")

    async def test_count_label_is_accepted_and_checked(self):
        validate_properties({"widget": "Text", "countLabel": TASKS}, element_type="field")
        for bad in ({"one": "{count} task"}, {"one": "task", "other": "tasks"},
                    {**TASKS, "few": "{count} tasks"}):
            with self.assertRaises(UserError):
                validate_properties({"widget": "Text", "countLabel": bad}, element_type="field")

    async def test_extracted_as_a_plural_pair_not_two_strings(self):
        view = (
            "- data_type: UiView\n  identifier: x\n  arch:\n  - type: field\n    name: task_count\n"
            "    properties:\n      widget: Text\n      countLabel: {one: '{count} task', other: '{count} tasks'}\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(view)
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(extract_yaml_plural_pairs(f.name), {"{count} tasks": "{count} task"})
        loose = [text for text, _ in extract_strings_from_yaml(f.name, [])]
        self.assertNotIn("{count} task", loose)
        self.assertNotIn("{count} tasks", loose)
