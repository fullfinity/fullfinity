# SPDX-License-Identifier: Apache-2.0
"""A Form status bar on a field the model's board drags must be editable.

The task and applicant forms showed their stage read-only while their boards let the same
stage be dragged; nothing raised, so every move meant going back to the board. Gated by
`check --only views` (`check_draggable_statusbars`).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k draggable_statusbar_gate
"""
import os
import tempfile

import yaml

from fullfinity.engine.list_container_gate import check_draggable_statusbars
from fullfinity.engine.testing import TestCase


class TestDraggableStatusbarGate(TestCase):
    def test_the_shipped_tree_is_clean(self):
        violations = check_draggable_statusbars(".")
        self.assertEqual(violations, [], "\n".join(violations))

    def _found(self, statusbar_properties):
        with tempfile.TemporaryDirectory() as root:
            views = os.path.join(root, "fullfinity", "modules", "probe", "views")
            os.makedirs(views)
            statusbar = {"type": "statusbar", "name": "stage"}
            if statusbar_properties:
                statusbar["properties"] = statusbar_properties
            with open(os.path.join(views, "probe_views.yaml"), "w") as handle:
                yaml.safe_dump(
                    [
                        {"data_type": "UiView", "identifier": "probe_kanban", "type": "Kanban",
                         "model": "Probe", "arch": [{"drag_fields": ["stage"], "content": []}]},
                        {"data_type": "UiView", "identifier": "probe_form", "type": "Form",
                         "model": "Probe", "arch": [statusbar]},
                    ],
                    handle,
                )
            return check_draggable_statusbars(root)

    def test_a_read_only_bar_on_a_dragged_field_is_reported(self):
        found = self._found(None)
        self.assertEqual(len(found), 1, found)
        self.assertIn("probe_form", found[0])

    def test_an_editable_bar_passes(self):
        self.assertEqual(self._found({"editable": True}), [])
