# SPDX-License-Identifier: Apache-2.0
"""The variants toggle lives on the product module's Configuration now."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestProductConfiguration(TestCase):
    async def test_variants_toggle_relocated_to_product(self):
        Configuration = get_model("Configuration")

        # The toggle now lives in the product module's config...
        self.assertIn("product_use_variants", Configuration._fields)
        # ...and the old inventory-owned name is gone.
        self.assertNotIn("inventory_use_variants", Configuration._fields)

        # It is a global (Params-backed) boolean, not company-scoped.
        field = Configuration._fields["product_use_variants"]
        self.assertFalse(getattr(field, "company_scoped", False))

    async def test_variants_toggle_defaults_off(self):
        Configuration = get_model("Configuration")
        # Unset → reads as falsy (None default for an unset global param).
        value = await Configuration.get_config("product_use_variants")
        self.assertFalse(bool(value))
