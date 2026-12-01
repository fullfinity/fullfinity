# SPDX-License-Identifier: Apache-2.0
"""The company-level half of "can this quote be paid online".

Whether a gateway is configured is a technical fact; whether quotations should carry a
pay-now button is a commercial decision, and they are not the same question. A wholesaler
can run Stripe for its online store and still never want a card button on a trade quote.
Without this, installing a gateway for one channel silently changed how every quotation
behaved — with the only remedy being to untick each quote by hand.
"""

from fullfinity.engine.base import *


class ConfigurationSaleOnlinePayment(Model):
    """Extends Configuration with the online-payment-on-quotes master switch."""

    __inherit__ = "Configuration"

    # Company-scoped rather than global: a group can run one entity that sells online and
    # another that invoices on account, and each should answer this for itself.
    offer_online_payment_on_quotes = Boolean(
        default=True,
        description="Online Payment on Quotes",
        hint="Offer customers a pay-now button on quotations in the portal. Turn it off to "
        "collect on account or by transfer; individual quotes can still opt out on their own.",
        company_scoped=True,
        groups=["sales_manager_group"],
    )
