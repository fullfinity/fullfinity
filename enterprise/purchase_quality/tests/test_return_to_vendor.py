# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Return to Vendor as a quality disposition.

The bridge contributes the choice and routes it to the purchase order the goods arrived
on. It opens that order's Return Items screen rather than minting the return, because a
vendor return issues a debit note — an accounting effect the user commits, not a side
effect of a quality decision.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_quality
"""

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


class TestReturnToVendorDisposition(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        QualityControlPoint = get_model("QualityControlPoint")

        self.quality_location = await Location.create(
            name="PQ Quality", location_type="Storage"
        )
        self.product = await Product.create(name="PQ Product", track_inventory=True)
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.point = await QualityControlPoint.create(
            name="PQ Inspect",
            control_location=self.quality_location,
            check_type="Pass-Fail",
            frequency="Every",
            is_mandatory=True,
            gate_policy="Block",
        )

    async def test_disposition_choice_is_contributed(self):
        """The bridge adds the choice to the base Selection."""
        QualityCheck = get_model("QualityCheck")
        choices = QualityCheck._fields["disposition"].choices
        self.assertIn("Return to Vendor", choices)
        # ...without displacing the ones base ships.
        self.assertIn("Scrap", choices)
        self.assertIn("Accept with Deviation", choices)

    async def test_check_with_no_purchase_order_says_so(self):
        """A check on goods that never came from a PO has no vendor to return to — say
        that, and name the alternative, rather than failing obscurely."""
        QualityCheck = get_model("QualityCheck")
        check = await QualityCheck.create(
            control_point=self.point.id,
            product=self.product.id,
            product_variant=self.variant.id,
            location=self.quality_location.id,
            state="Fail",
            disposition="Return to Vendor",
        )

        with self.assertRaises(UserError) as caught:
            await check.action_apply_disposition()
        self.assertIn("purchase order", str(caught.exception).lower())

    async def test_other_dispositions_still_route_to_base(self):
        """The override must not swallow the dispositions base owns."""
        QualityCheck = get_model("QualityCheck")
        check = await QualityCheck.create(
            control_point=self.point.id,
            product=self.product.id,
            product_variant=self.variant.id,
            location=self.quality_location.id,
            state="Fail",
            disposition="Accept",
        )

        await check.action_apply_disposition()
        self.assertEqual((await QualityCheck.filter(id=check.id).first()).state, "Pass")
