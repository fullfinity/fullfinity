# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The `cf_` reserved namespace for Builder custom fields.

A custom field a user adds to a base model becomes a real column on that base model's table, so
its name shares the base model's namespace. To guarantee it can never collide with a base field
— now or in a FUTURE release — every new custom field's technical name is derived with a
reserved `cf_` prefix (the field analog of `cm_` for custom models). The other half of the
guarantee is enforced here: **no first-party field may use the `cf_` prefix**, so the namespace
is genuinely reserved and not just point-in-time luck. See CustomField in custom_model.py.
"""

import json
from pathlib import Path

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model
from fullfinity.engine.exceptions import ValidationError
from fullfinity.enterprise.builder.models.custom_model import CustomField

# Shared with the Builder's live "saved as" preview (app/.../Builder/utils/customFieldName.test.js),
# so the name the form shows and the name the server saves cannot drift.
_CASES = json.loads((Path(__file__).parent / "cf_name_cases.json").read_text())["cases"]


class CustomFieldNameDerivationTest(TestCase):
    async def test_derives_cf_prefix_from_label(self):
        self.assertEqual(CustomField._derive_field_name({"label": "Priority"}), "cf_priority")
        self.assertEqual(CustomField._derive_field_name({"label": "Order Date"}), "cf_order_date")

    async def test_no_double_prefix(self):
        # An already-prefixed source must not become cf_cf_ (keeps re-derivation idempotent).
        self.assertEqual(CustomField._derive_field_name({"label": "cf_foo"}), "cf_foo")

    async def test_falls_back_to_name_when_no_label(self):
        self.assertEqual(CustomField._derive_field_name({"name": "priority"}), "cf_priority")

    async def test_typed_name_is_namespaced_not_replaced(self):
        """The name the user typed is kept and prefixed — it used to be thrown away for a slug
        of the label ("priority_level" + label "Priority" was saved as cf_priority)."""
        self.assertEqual(
            CustomField._derive_field_name({"name": "priority_level", "label": "Priority"}),
            "cf_priority_level",
        )

    async def test_resulting_name_matches_shared_cases(self):
        for case in _CASES:
            vals = {"name": case["name"], "label": case["label"],
                    "target_model": 1 if case["target_model"] else None}
            self.assertEqual(CustomField._resulting_name(vals), case["expected"], case)

    async def test_created_field_has_the_previewed_name(self):
        contact = await get_model("ModelRegistry").filter(model="Contact").first()
        field = (await get_model("CustomField").create(
            name="loyalty_tier", label="Tier", field_type="Char", target_model=contact.id,
        ))[0]
        self.assertEqual(field.name, "cf_loyalty_tier")


class SelectionOptionsTest(TestCase):
    """A dropdown custom field must be given its options — composing a Selection with none
    fails, and used to take the model's cache rebuild down with it."""

    async def _create(self, options, **extra):
        model = (await get_model("CustomModel").create(
            name=f"SelOpt{abs(hash(str(options))) % 100000}", display_name="Sel Opt"))[0]
        return await get_model("CustomField").create(
            name="stage", custom_model=model.id, label="Stage", field_type="Selection",
            selection_options=options, **extra,
        )

    async def test_options_are_required(self):
        for options in (None, []):
            with self.assertRaises(ValidationError):
                await self._create(options)

    async def test_blank_duplicate_and_identifier_options_refused(self):
        for options in (["Open", " "], ["Open", "Open"], ["Open", "in_progress"], [" Open"]):
            with self.assertRaises(ValidationError):
                await self._create(options)

    async def test_option_longer_than_column_refused(self):
        with self.assertRaises(ValidationError):
            await self._create(["Short", "x" * 30], max_length=20)

    async def test_readable_options_saved_and_composed(self):
        field = (await self._create(["Open", "In Progress", "Done"]))[0]
        self.assertEqual(field.selection_options, ["Open", "In Progress", "Done"])


class CfNamespaceReservedTest(TestCase):
    async def test_no_first_party_field_uses_cf_prefix(self):
        """The reservation: a base/first-party field starting with `cf_` would defeat the
        guarantee (a custom field could then collide with it). Every non-custom field must
        avoid the prefix. If this fails, rename the offending first-party field."""
        offenders = await get_model("Field").filter(
            name__startswith=CustomField.CUSTOM_FIELD_PREFIX, module__neq="custom"
        ).prefetch_related("model").all()
        # The reservation governs SOURCE (first-party) fields, which always carry a real
        # defining module and model. Skip null-module / model-less rows — runtime or dynamic
        # artifacts that aren't code the guarantee is about (and prefetch `model` so building
        # the report never hits an unfetched relation).
        names = sorted({f"{f.model}.{f.name}" for f in offenders if f.module and f.model})
        self.assertEqual(
            names, [],
            f"first-party field(s) use the reserved '{CustomField.CUSTOM_FIELD_PREFIX}' prefix: {names}",
        )
