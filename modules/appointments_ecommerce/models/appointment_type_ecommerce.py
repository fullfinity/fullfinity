# SPDX-License-Identifier: Apache-2.0
"""Attach a sellable service Product to an Appointment Type.

The product is auto-managed: created on demand the first time a paid booking needs
it, seeded as a non-stockable service at the type's price with the company's
default sale tax — so charging "just works" from the type's Price field, with no
separate product to hand-maintain (an improvement over linking one by hand).
"""

from fullfinity.engine.base import *


class AppointmentTypeEcommerce(Model):
    __inherit__ = "AppointmentType"

    product = ManyToOne(
        "Product", related_name="appointment_types", on_delete="SET NULL",
        description="Service Product",
        hint="Auto-managed product used to charge for this service.",
    )

    async def _ensure_product(self):
        """Return the service Product for this type, creating/syncing it as needed."""
        if self.product_id:
            await self.fetch_related("product")
            if self.product:
                if (self.product.sale_price) != (self.price):
                    await self.product.update(sale_price=self.price)
                return self.product
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        category = (
            await ProductCategory.filter(identifier="all_product_category").first()
            or await ProductCategory.filter().order_by("id ASC").first()
        )
        vals = {
            "name": self.name,
            "default_code": f"APPT-{self.id}",
            "track_inventory": False,
            "supply_type": "Services",
            "sale_allowed": True,
            "purchase_allowed": False,
            "sale_price": self.price,
        }
        if category:
            vals["category"] = category.id
        default_tax_id = await get_model("CompanyConfig").get_value("default_sale_tax", self.company_id)
        if default_tax_id:
            vals["sale_taxes"] = [["set", [default_tax_id]]]
        product = (await Product.create([vals]))[0]
        await self.update(product=product.id)
        return product
