# SPDX-License-Identifier: Apache-2.0
"""Guard: the configured default tax REACHES the product, it doesn't just show on the form.

`Product._default_get` seeded `defaults["sale_taxes"] = [tax]` — a bare list of records on a
ManyToMany. Relational values are command notation, so that was evaluated, set on the
in-memory record, rendered on the new-product form, and dropped on save: the company's
configured default sale tax never reached the join table, and nothing reported it. The form
showed a value the database never had.

This pins the outcome rather than the shape — a product created while a default tax is
configured must come back FROM THE DATABASE carrying it.

Run: ./fullfinity-server -c config.yaml test --module invoicing -k DefaultTaxActuallyApplies
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class DefaultTaxActuallyAppliesTest(TestCase):
    async def _configure(self, key, tax_id):
        CompanyConfig = get_model("CompanyConfig")
        env = self.env
        await CompanyConfig.set_value(key, tax_id, env.default_company_id)

    async def test_a_configured_default_sale_tax_lands_on_a_new_product(self):
        Tax = get_model("Tax")
        Product = get_model("Product")

        tax = (await Tax.create(name="Default Sale Tax Probe", rate=7.5, applies_on="Sale"))[0]
        await self._configure("default_sale_tax", tax.id)

        defaults = await Product._default_get({})
        self.assertIn("sale_taxes", defaults, "the default was not offered at all")

        product = (await Product.create(name="Probe Product", **{"sale_taxes": defaults["sale_taxes"]}))[0]

        # From the DATABASE, not the in-memory record — the whole failure was that these differed.
        fresh = await Product.filter(id=product.id).first()
        await fresh.fetch_related("sale_taxes")
        self.assertIn(
            tax.id,
            [t.id for t in (fresh.sale_taxes or [])],
            "the configured default tax did not reach the join table",
        )

    async def test_the_default_is_command_notation(self):
        """The shape itself, so a future edit back to a bare list fails here first."""
        Tax = get_model("Tax")
        Product = get_model("Product")

        tax = (await Tax.create(name="Shape Probe Tax", rate=3.0, applies_on="Sale"))[0]
        await self._configure("default_sale_tax", tax.id)

        defaults = await Product._default_get({})
        value = defaults["sale_taxes"]
        self.assertTrue(
            isinstance(value, list) and value and isinstance(value[0], list) and value[0][0] == "link",
            f"a relational default must be command notation, got {value!r}",
        )
