# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FkWebsiteSelectablePricelist(Model):
    """Junction table for Website <-> Pricelist (the storefront's offered pricelists)."""

    _verbose_name = "Storefront Pricelist Link"

    website = ManyToOne(
        "Website",
        related_name="selectable_pricelist_links",
        required=True,
        on_delete="CASCADE",
    )
    pricelist = ManyToOne(
        "Pricelist",
        related_name="selectable_website_links",
        required=True,
        on_delete="CASCADE",
    )


class WebsiteEcommerce(Model):
    """Extends Website with ecommerce settings."""

    __inherit__ = "Website"

    shop_enabled = Boolean(
        default=True,
        description="Shop Enabled",
    )
    shop_pricelist = ManyToOne(
        "Pricelist",
        related_name="ecommerce_websites",
        description="Default Shop Pricelist",
        hint="Storefront default — used for guests and customers without their own (or their company's) pricelist",
        on_delete="SET NULL",
    )
    shop_selectable_pricelists = ManyToMany(
        "Pricelist",
        through="FkWebsiteSelectablePricelist",
        related_name="selectable_websites",
        description="Shopper-Selectable Pricelists",
        hint=(
            "Pricelists a visitor may switch between in the site header. Each carries its "
            "own currency, so this is also how a shopper picks the currency they buy in. "
            "Leave empty and no selector is shown — the storefront prices everything on the "
            "one pricelist it resolves. A customer with their own negotiated pricelist keeps "
            "it as their starting point, and may still switch to any listed here."
        ),
    )
    shop_currency = ManyToOne(
        "Currency",
        related_name="ecommerce_websites",
        description="Shop Currency",
        hint="Fallback display currency, used only when nothing resolves a pricelist to take it from",
        on_delete="SET NULL",
    )
    shop_salesperson = ManyToOne(
        "User",
        related_name="ecommerce_websites",
        description="Shop Salesperson",
        hint=(
            "Who storefront orders are credited to when the customer has no account owner. "
            "An order's salesperson otherwise defaults to whoever is logged in, which on a "
            "storefront is the shopper themselves."
        ),
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    products_per_page = Integer(
        default=12,
        description="Products Per Page",
    )
    show_product_ratings = Boolean(
        default=True,
        description="Show Product Ratings",
    )
    review_moderation = Boolean(
        default=True,
        description="Moderate Reviews",
        hint="Reviews require approval before being published",
    )
    guest_checkout = Boolean(
        default=True,
        description="Allow Guest Checkout",
        hint="Allow customers to checkout without creating an account",
    )
    prices_require_login = Boolean(
        default=False,
        description="Sign In to See Prices",
        hint=(
            "Hide every price, and the Add to Cart button, from visitors who are not "
            "signed in. Products stay browsable; buying is gated behind sign-in"
        ),
    )
    abandoned_cart_delay = Integer(
        default=60,
        description="Abandoned Cart Delay (minutes)",
        hint="Minutes of inactivity before cart is considered abandoned",
    )
    abandoned_cart_recovery = Boolean(
        default=False,
        description="Enable Abandoned Cart Recovery Emails",
    )
    recovery_email_template = ManyToOne(
        "EmailTemplate",
        related_name="recovery_websites",
        on_delete="SET NULL",
        description="Recovery Email Template",
        hint="Email sent to recover abandoned carts. Defaults to the built-in Abandoned Cart Recovery template.",
        # A recovery email renders against the abandoned cart — a SaleOrder — so a template
        # written for any other model fails on its first placeholder. Unscoped, the picker
        # offered every template in the system: customer statements, payment links,
        # financial documents, none of which this feature can send.
        filter="Q(model__model='SaleOrder')",
    )

    async def _collect_translatable_strings(self) -> dict:
        """The site's own text, plus the catalogue's.

        A translated storefront whose product names and blurbs stay in English is a
        half-translated storefront — and those are the words a shopper reads most. They go
        through the same source-keyed pipeline as everything else, so the templates render
        them with `t()` and this is what fills the table those calls read.

        Only what the storefront actually PUBLISHES: an unpublished product is not on the
        site, and paying to translate it is paying for text nobody will see.
        """
        strings = await super()._collect_translatable_strings()
        if not self.shop_enabled:
            return strings

        from fullfinity.modules.website.translatable_text import collect_text_values

        Product = get_model("Product")
        for product in await Product.filter(
            website_published=True, active=True, sale_allowed=True
        ).all():
            collect_text_values(strings, product.name)
            collect_text_values(strings, product.website_short_description)

        EcommerceCategory = get_model("EcommerceCategory")
        for category in await EcommerceCategory.filter(
            EcommerceCategory.shown_on(self.id), published=True, active=True
        ).all():
            collect_text_values(strings, category.name)
            collect_text_values(strings, category.description)

        # Attribute names and values ("Colour", "Red") are the shop's filter sidebar and its
        # variant pickers — the words a shopper uses to NAVIGATE, so leaving them in English
        # strands them mid-purchase. Taken wholesale rather than narrowed to published
        # products: it is a small table, and the alternative is walking every variant to
        # discover which values are on show.
        ProductAttribute = get_model("ProductAttribute")
        for attribute in await ProductAttribute.filter(active=True).all():
            collect_text_values(strings, attribute.name)

        ProductAttributeValue = get_model("ProductAttributeValue")
        for value in await ProductAttributeValue.filter(attribute__active=True).all():
            collect_text_values(strings, value.name)

        return strings
