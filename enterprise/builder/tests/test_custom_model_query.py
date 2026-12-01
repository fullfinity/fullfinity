# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A custom model can be QUERIED. It is archivable by default, so every read adds
`active = TRUE` — and the loader never declared the `active` field its table has, so any
filtered read raised "Column 'active' does not exist": its list could not load at all."""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCustomModelQuery(TestCase):
    async def test_query_a_custom_model(self):
        model = (await get_model("CustomModel").create(name="ProbeActiveA", display_name="Probe A"))[0]
        await get_model("ProbeActiveA").create(name="x")
        self.assertIsNotNone(await get_model("ProbeActiveA").filter(name="x").first())

    async def test_query_after_adding_a_field(self):
        model = (await get_model("CustomModel").create(name="ProbeActiveB", display_name="Probe B"))[0]
        await get_model("CustomField").create(name="colour", custom_model=model.id, label="Colour", field_type="Char")
        await get_model("ProbeActiveB").create(name="x")
        self.assertIsNotNone(await get_model("ProbeActiveB").filter(name="x").first())
