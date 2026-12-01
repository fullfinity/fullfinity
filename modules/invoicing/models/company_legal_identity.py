# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CompanyLegalIdentity(Model):
    """The seller details some countries require on every invoice, beyond the Tax ID and
    Company Registry every company has.

    They are invoicing's because the invoice is the only thing that reads them: each one is
    printed in the seller block when filled in. Which of them a company is ASKED for is its
    country's invoicing regime — the `asks_*` flags below project that answer onto the
    company so the form can show only what applies (a `visible:` rule is answered in the
    browser, which cannot look the regime up itself).
    """

    __inherit__ = "Company"

    legal_form = Char(
        max_length=100,
        description="Legal Form",
        hint="As registered, e.g. SAS, GmbH, Lda.",
    )
    share_capital = Monetary(
        description="Share Capital",
        currency_field="currency",
        # Blank is a fact here, not zero: a sole trader has no share capital to state.
        nullable=True,
        hint="Stated on invoices where the law asks for it.",
    )
    registry_authority = Char(
        max_length=255,
        description="Registered At",
        hint="The registry that holds the Company Registry number, e.g. RCS Paris, Amtsgericht München.",
    )
    managing_directors = Char(
        max_length=255,
        description="Managing Directors",
        hint="Named on invoices where the law asks for it (Geschäftsführer, Vorstand).",
    )
    local_tax_number = Char(
        max_length=50,
        description="Local Tax Number",
        hint="A second registration some countries print beside the Tax ID — the German "
        "Steuernummer, the Québec QST number, the Brazilian state registration (IE).",
    )

    asks_legal_form = Boolean(calculate="calc_asks_legal_identity", store=False, description="Asks for Legal Form")
    asks_share_capital = Boolean(calculate="calc_asks_legal_identity", store=False, description="Asks for Share Capital")
    asks_registry_authority = Boolean(
        calculate="calc_asks_legal_identity", store=False, description="Asks for Registered At"
    )
    asks_managing_directors = Boolean(
        calculate="calc_asks_legal_identity", store=False, description="Asks for Managing Directors"
    )
    asks_local_tax_number = Boolean(
        calculate="calc_asks_legal_identity", store=False, description="Asks for Local Tax Number"
    )

    @Model.calculate("country")
    async def calc_asks_legal_identity(self):
        # Elevated: whoever may edit a company may learn what its country asks for, without
        # holding an Invoicing role (the regime is read by invoicing users only).
        with elevate():
            regimes = await get_model("InvoiceRegime").for_countries([record.country_id for record in self])
        for record in self:
            regime = regimes.get(record.country_id)
            record.asks_legal_form = bool(regime and regime.show_legal_form)
            record.asks_share_capital = bool(regime and regime.show_share_capital)
            record.asks_registry_authority = bool(regime and regime.show_registry_authority)
            record.asks_managing_directors = bool(regime and regime.show_managing_directors)
            # A country that names a second tax registration has one to ask for.
            record.asks_local_tax_number = bool(regime and regime.local_tax_id_label)
