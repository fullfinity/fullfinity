# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ProductStripeTax(Model):
    __inherit__ = "Product"

    stripe_tax_code = ManyToOne(
        "StripeTaxCode",
        related_name="products",
        on_delete="SET NULL",
        description="Stripe Tax Code",
        hint="What kind of product this is, for Stripe Tax — it decides how each state taxes "
             "it. Leave blank to use the integration's default.",
    )


class ProductVariantStripeTax(Model):
    """The template's tax code, shown and edited on the variant — the way its taxes are. A
    variant is what a line sells, so its form is where people look; edits write back to the
    template, which all its variants share."""

    __inherit__ = "ProductVariant"

    stripe_tax_code = ManyToOne(
        "StripeTaxCode",
        related_name="product_variants",
        on_delete="SET NULL",
        description="Stripe Tax Code",
        related_field="product__stripe_tax_code",
        store=False,
        readonly=False,
        hint="What kind of product this is, for Stripe Tax — it decides how each state taxes "
             "it. Leave blank to use the integration's default.",
    )


class ContactStripeTax(Model):
    __inherit__ = "Contact"

    stripe_tax_exempt = Boolean(
        default=False,
        description="Exempt From Sales Tax",
        hint="The customer holds an exemption — a resale certificate, or an exempt "
             "organisation. Stripe Tax then charges them no tax. Keep the certificate on file.",
    )
