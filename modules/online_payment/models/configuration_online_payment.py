# SPDX-License-Identifier: Apache-2.0
"""The company-level half of "can this invoice be paid online".

A gateway being configured is a technical fact; whether *invoices* should carry a pay-now
button is a commercial decision, and they are not the same question. A business can run a
gateway for its online store and still bill its trade accounts on terms, where a card
button invites a fee it never agreed to absorb.

This is the invoice-side twin of `offer_online_payment_on_quotes` (the sales bridge). Two
switches rather than one shared setting, because the two are genuinely different decisions —
prepaying a quotation converts it, paying an invoice settles it — and because the quotes
switch lives in a bridge that needs `sales`, while invoicing runs perfectly well without it.
"""

from fullfinity.engine.base import *


class ConfigurationOnlinePayment(Model):
    """Extends Configuration with the online-payment-on-invoices master switch."""

    __inherit__ = "Configuration"

    # Company-scoped rather than global: a group can run one entity that collects by card
    # and another that invoices on account, and each should answer this for itself.
    offer_online_payment_on_invoices = Boolean(
        default=True,
        description="Online Payment on Invoices",
        hint="Offer customers a pay-now button on invoices in the portal. Turn it off to "
        "collect on account or by transfer; individual invoices can still opt out on their own.",
        company_scoped=True,
        groups=["invoicing_admin"],
    )
