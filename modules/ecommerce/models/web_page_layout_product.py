# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WebPageLayoutProduct(Model):
    """Lets a page section belong to ONE product instead of the shared product layout.

    A product page is drawn from the shared ``__product__`` template page, and that is right
    for its structure: Details, Description, Reviews, Related are the same five bands on
    every product, and changing them is a storefront-wide decision.

    What that alone cannot express is the ordinary case of a single product needing
    something of its own — a size chart on one garment, care instructions on one fabric, an
    installation video on one appliance. Without an owner for it, the merchant's only routes
    were to add the section to EVERY product page or to paste markup into the description
    field. So a section may now name a product, exactly as it may name a blog post or a
    lesson, and the product page renders the shared layout and that product's own sections
    merged in ``order``.

    Removing or reordering the shared bands stays shared — a product-owned section is an
    ADDITION, never an override of the template.
    """

    __inherit__ = "WebPageLayout"

    product = ManyToOne(
        "Product",
        related_name="page_sections",
        on_delete="CASCADE",
        description="Product (if the section belongs to one product)",
        hint="Set when this section appears on a single product's page instead of on every product.",
    )

    async def _resolve_website(self):
        """Extend to resolve the website from the owning product."""
        website = await super()._resolve_website()
        if website:
            return website
        await self.fetch_related("product")
        if self.product:
            Website = get_model("Website")
            return (
                await Website.filter(is_default=True).first()
                or await Website.filter().order_by("id ASC").first()
            )
        return None
