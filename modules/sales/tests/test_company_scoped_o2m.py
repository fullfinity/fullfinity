# SPDX-License-Identifier: Apache-2.0
"""A ``company_scoped`` OneToMany persists its transient value-object children.

A ``company_scoped`` O2M's children are transient rows with no table of their own (the same
in-memory O2M mechanism the wizards use). Their data therefore lives ONLY in CompanyConfig:
``save_company_scoped_fields`` serializes each child to a JSON-safe dict and
``_default_get``/``load_company_scoped_fields`` rebuild them into transient children on open.
This exercises that engine round-trip end-to-end through CompanyConfig's own JSON storage,
using ``SaleReturnWizard.lines`` as a real transient-O2M child (scalars + M2O ids + a
Monetary/Decimal cell — the case that must survive ``json.dumps``).
"""

from datetime import date
from decimal import Decimal

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import (
    serialize_company_scoped_o2m,
    build_company_scoped_o2m,
    _company_o2m_json_scalar,
)


class TestCompanyScopedO2M(TestCase):
    async def test_json_safe_scalar_coercion(self):
        # date/datetime → ISO string, Decimal → float — so json.dumps never chokes.
        self.assertEqual(_company_o2m_json_scalar(date(2026, 7, 21)), "2026-07-21")
        self.assertEqual(_company_o2m_json_scalar(Decimal("9.99")), 9.99)
        self.assertIsNone(_company_o2m_json_scalar(None))
        self.assertEqual(_company_o2m_json_scalar("plain"), "plain")

    async def test_o2m_round_trips_through_company_config(self):
        Wizard = get_model("SaleReturnWizard")
        Line = get_model("SaleReturnWizardLine")
        CompanyConfig = get_model("CompanyConfig")
        field = Wizard._fields["lines"]

        children = [
            await Line.new(
                {
                    "description": "Widget A",
                    "quantity": 2.0,
                    "returnable": 5.0,
                    "unit_price": 9.99,  # Monetary → Decimal internally
                    "product_variant": 1,
                    "sale_order_line": 10,
                }
            ),
            await Line.new(
                {"description": "Gadget B", "quantity": 1.0, "returnable": 3.0, "unit_price": 19.5, "product_variant": 2}
            ),
        ]

        # SAVE path: serialize to JSON-safe dicts, then store exactly as
        # save_company_scoped_fields would (CompanyConfig.set_value → json.dumps).
        rows = serialize_company_scoped_o2m(field, children)

        # No framework-managed / back-reference fields leak into storage.
        for row in rows:
            self.assertNotIn("wizard", row)  # back-ref to parent
            for sys_field in ("id", "identifier", "created_date", "created_by", "active"):
                self.assertNotIn(sys_field, row)

        await CompanyConfig.set_value("test_scoped_o2m", rows)

        # LOAD path: read back (json.loads) and rebuild transient children, as
        # _default_get / load_company_scoped_fields would.
        stored = await CompanyConfig.get_value("test_scoped_o2m")
        rebuilt = await build_company_scoped_o2m(field, stored)

        self.assertEqual(len(rebuilt), 2)
        r0, r1 = rebuilt

        self.assertEqual(r0.description, "Widget A")
        self.assertEqual(r0.quantity, 2.0)
        self.assertEqual(r0.returnable, 5.0)
        self.assertEqual(float(r0.unit_price), 9.99)  # Decimal survived json round-trip
        self.assertEqual(r0.product_variant_id, 1)  # M2O stored/restored as id
        self.assertEqual(r0.sale_order_line_id, 10)

        self.assertEqual(r1.description, "Gadget B")
        self.assertEqual(r1.product_variant_id, 2)
        self.assertIsNone(r1.sale_order_line_id)  # unset M2O stays unset

        await CompanyConfig.delete_value("test_scoped_o2m")

    async def test_empty_o2m_serializes_empty(self):
        Wizard = get_model("SaleReturnWizard")
        field = Wizard._fields["lines"]
        self.assertEqual(serialize_company_scoped_o2m(field, None), [])
        self.assertEqual(serialize_company_scoped_o2m(field, []), [])
        self.assertEqual(await build_company_scoped_o2m(field, None), [])
        self.assertEqual(await build_company_scoped_o2m(field, []), [])
