# SPDX-License-Identifier: Apache-2.0
"""A shipped tax report box is the authority's return layout, reloaded on every update. An
edit to one would be silently undone by the next update, so shipped boxes are frozen
(`is_system` + `_controlled_edits`). The first test pins the arrangement itself: a shipped
box WITHOUT `is_system: true` stays editable, and nothing would say so."""
import glob
import os
import uuid

import yaml

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.testing import TestCase

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class TestStandardTaxReportBoxes(TestCase):
    async def test_every_shipped_box_is_marked_standard(self):
        unmarked = []
        for path in sorted(
            glob.glob(os.path.join(_ROOT, "modules", "*", "data", "*.yaml"))
            + glob.glob(os.path.join(_ROOT, "enterprise", "*", "data", "*.yaml"))
        ):
            with open(path) as handle:
                records = yaml.safe_load(handle)
            if not isinstance(records, list):
                continue
            unmarked += [
                f"{os.path.relpath(path, _ROOT)}: {r.get('identifier')}"
                for r in records
                if isinstance(r, dict) and r.get("data_type") == "TaxReportBox" and r.get("is_system") is not True
            ]
        self.assertEqual(unmarked, [])

    async def test_a_standard_box_cannot_be_edited_or_deleted(self):
        Box = get_model("TaxReportBox")
        module = await get_model("Module").filter(identifier="invoicing").first()
        box = (await Box.create(code=f"T{uuid.uuid4().hex[:4]}", name="Output tax",
                                localization=module.id, is_system=True))[0]
        async with self.act_as_role("invoicing_admin"):
            with self.assertRaises(FullfinityError) as edit:
                await box.update(name="Renamed")
            self.assertIn("official return layout", str(edit.exception))
            with self.assertRaises(FullfinityError):
                await Box.delete([box])
