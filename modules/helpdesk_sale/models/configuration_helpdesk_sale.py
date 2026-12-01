# SPDX-License-Identifier: Apache-2.0
"""Billing defaults for support — so an agent never has to configure a ticket to invoice it.

Deliberately ONE setting. The hourly rate is not here: a support product already carries a
sales price, and that price IS the rate. A second rate on this screen would be a second answer
to one question, and the two would disagree the day someone edits the product.
"""

from fullfinity.engine.base import *


class ConfigurationHelpdeskSale(Model):
    __inherit__ = "Configuration"

    helpdesk_service_product = ManyToOne(
        "ProductVariant",
        related_name="helpdesk_service_configs",
        on_delete="SET NULL",
        description="Support Product",
        hint="The product a support invoice is billed against, and whose sales price is "
        "charged per hour. Leave empty to use the shipped Support Services product.",
        filter="Q(sale_allowed=True)",
        company_scoped=True,
        groups=["helpdesk_manager_group"],
        # A RESOLVER, not a stored default: blank means "the product we ship", so a fresh
        # database can invoice without anyone opening Settings, the form shows WHICH product
        # that is, and clearing the picker goes back to it instead of to nothing. `get_config`
        # evaluates it on every read, which is why no consumption site hand-writes a fallback.
        default=lambda self: self._resolve_support_product(),
    )

    async def _resolve_support_product(self):
        """The support product every invoice falls back to — shipped in `data/`, so it exists.

        By identifier, never "the first sellable variant": an unconstrained first-of-type
        would bill support against whatever product happened to sort first, which is the
        failure a blank setting exists to prevent, not to cause.
        """
        product = await get_model("Product").filter(identifier="helpdesk_service_product").first()
        if not product:
            return None
        return await get_model("ProductVariant").filter(product=product.id).first()
