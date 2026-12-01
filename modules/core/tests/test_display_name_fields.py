# SPDX-License-Identifier: Apache-2.0
"""A computed display name must survive a narrow fetch.

`with_fields` selects only what was asked for, so a `get_display_name` override that reads
anything beyond `_name_field` would compute its label from values that were never loaded.
Sequence renders the shape of the numbers it produces, and a list view that didn't happen to
include the padding width took the whole screen down with it — the failure lands in the
record query, so nothing on the page renders, not just the label.

`_display_name_fields` is how a model declares that dependency.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestDisplayNameFields(TestCase):
    async def test_sequence_renders_from_a_narrow_field_list(self):
        Sequence = get_model("Sequence")
        ModelRegistry = get_model("ModelRegistry")
        model = await ModelRegistry.filter().first()
        await Sequence.create(
            name="Display Name Probe",
            model=model,
            prefix="DNP-",
            suffix="",
            size=5,
            reset_frequency="Never",
        )

        # The field list a list view composes: no size, no padding width, no next number.
        rows = await Sequence.filter(name="Display Name Probe").with_fields("name", "prefix").all()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].display_name, "DNP-#####")

    async def test_declared_fields_are_loaded_not_just_tolerated(self):
        """The declaration pulls the values in — the label is right, not merely non-crashing."""
        Sequence = get_model("Sequence")
        ModelRegistry = get_model("ModelRegistry")
        model = await ModelRegistry.filter().first()
        await Sequence.create(
            name="Display Name Probe 2",
            model=model,
            prefix="A-",
            suffix="-Z",
            size=3,
            reset_frequency="Never",
        )

        row = await Sequence.filter(name="Display Name Probe 2").with_fields("name").first()
        self.assertEqual(row.display_name, "A-###-Z")
