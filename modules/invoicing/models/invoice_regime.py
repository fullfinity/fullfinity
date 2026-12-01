# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class InvoiceRegime(Model):
    """What a country's law requires of the invoices a company established there issues.

    One record per country, shipped by that country's localization pack and editable in
    Setup. It is the ONE answer to "what must this invoice say?" — the printed invoice reads
    it to choose its title, the names of the tax identifiers and which statements to make,
    and posting reads the same record to refuse an invoice that would be unlawful to issue.
    A company in a country with no regime prints the plain international invoice and is
    never blocked.

    The regime follows the SELLER: it is resolved from the issuing company's country, because
    invoicing rules are those of the jurisdiction the seller is registered in. A buyer's
    country only decides what their own tax identifier is called.
    """

    _verbose_name = "Invoicing Regime"
    _name_field = "country"
    _order_by = ["country ASC"]

    country = ManyToOne(
        "Country",
        related_name="invoice_regimes",
        description="Country",
        required=True,
        unique=True,
        on_delete="CASCADE",
    )

    # Headings. Shipped vocabulary a reader only reads, so translated per record.
    invoice_title = Char(
        max_length=100,
        description="Invoice Title",
        translate=True,
        hint="The heading of customer invoices, e.g. Tax Invoice. Leave blank to print Invoice.",
    )
    credit_note_title = Char(
        max_length=100,
        description="Credit Note Title",
        translate=True,
        hint="The heading of credit notes, e.g. Tax Credit Note. Leave blank to print Credit Note.",
    )

    second_language = ManyToOne(
        "Language",
        related_name="invoice_regimes",
        description="Also Print In",
        hint="Print every heading and label of the invoices and credit notes you issue in this "
        "language too, beneath the document's own — Saudi invoices must be in Arabic, UAE "
        "invoices commonly are. Not repeated on a document already in this language.",
        on_delete="SET NULL",
    )

    # What the identifiers are called here. Legal names, never translated.
    tax_id_label = Char(
        max_length=50,
        description="Tax ID Label",
        hint="What the tax registration number is called, e.g. GSTIN, TRN, ABN, USt-IdNr. "
        "Leave blank to print Tax ID.",
    )
    local_tax_id_label = Char(
        max_length=50,
        description="Local Tax Number Label",
        hint="What a company's Local Tax Number is called, e.g. Steuernummer, QST No.",
    )
    registry_label = Char(
        max_length=50,
        description="Company Registry Label",
        hint="What the Company Registry number is called, e.g. SIREN, CR No., Company No.",
    )

    # Statements the invoice makes.
    show_supply_date = Boolean(
        default=False,
        description="Always State the Supply Date",
        hint="Print the date of supply on every invoice — the invoice date when no other is "
        "entered. When off, it is printed only when it differs from the invoice date.",
    )
    show_place_of_supply = Boolean(
        default=False,
        description="State the Place of Supply",
        hint="Print the state the supply is made in, under its tax code (India: 27-Maharashtra), "
        "and refuse to post an invoice to a customer in this country whose state is unknown — "
        "it decides which taxes apply.",
    )
    place_of_supply_by_delivery = Boolean(
        default=False,
        description="Goods Taxed Where Delivered",
        hint="A supply of goods is made in the state or province they are delivered to, even "
        "to a registered business with an address elsewhere — as in Canada. When off, a "
        "registered business is supplied where it is registered, as in India.",
    )
    foreign_place_of_supply = Char(
        max_length=64,
        description="Place of Supply Abroad",
        hint="What the invoice states as the place of supply for a customer in another country, "
        "e.g. 96-Other Country. Leave blank to print the customer's country.",
    )
    show_reverse_charge = Boolean(
        default=False,
        description="State Whether Reverse Charge Applies",
        hint="Print \"Reverse Charge: Yes\" or \"No\" on every customer invoice, as Indian GST "
        "invoices must.",
    )
    # How much of a foreign-currency invoice the law wants restated in the company's own
    # currency. One scale, because each step includes the one before it — the UK asks only
    # for the VAT in sterling, Singapore for the totals and the GST in dollars, Bahrain and
    # the UAE for every amount down to the unit price.
    company_currency_amounts = Selection(
        choices=["Not Stated", "Tax", "Totals", "Every Amount"],
        default="Not Stated",
        description="Amounts in Company Currency",
        hint="What an invoice in another currency also states in the company's own currency, "
        "with the exchange rate used: Tax — the tax alone (UK, Australia); Totals — the total "
        "before tax, the tax and the total with it (Singapore); Every Amount — each line's "
        "unit price and amount too (Bahrain, UAE).",
    )
    credit_note_cites_invoice = Boolean(
        default=False,
        description="Credit Notes Cite the Invoice",
        hint="A credit note states the number and date of the invoice it corrects. Posting "
        "refuses one without its original invoice.",
    )
    credit_note_states_reason = Boolean(
        default=False,
        description="Credit Notes State the Reason",
        hint="A credit note says why it is issued, as an Australian adjustment note must. "
        "Posting refuses one without a reason.",
    )
    credit_note_states_correction = Boolean(
        default=False,
        description="Credit Notes State the Correction",
        hint="A credit note states the value on the invoice it corrects, the correct value, the "
        "difference and the tax on it — as the UAE requires. It also cites the invoice and "
        "states the reason, so posting refuses one without either.",
    )
    hs_code_on_lines = Selection(
        choices=["Not Shown", "Shown", "Required"],
        default="Not Shown",
        description="HS Code on Lines",
        hint="Print each product's HS code on its invoice line. Required also refuses to post "
        "an invoice with a product that has none.",
    )
    hs_code_label = Char(
        max_length=50,
        description="HS Code Label",
        hint="The column heading for the HS code, e.g. HSN/SAC. Leave blank to print HS Code.",
    )
    legal_notice = Text(
        description="Legal Notice",
        hint="Printed at the foot of every customer invoice, in the language the law requires "
        "— e.g. the late-payment penalties French invoices must state.",
    )
    # Indian invoices are issued in marked copies (CGST Rules, rule 48: "ORIGINAL FOR
    # RECIPIENT", "DUPLICATE FOR SUPPLIER") and signed by the supplier or an authorised
    # representative (rule 46(q)). Shipped words a reader only reads, so translated.
    copy_label = Char(
        max_length=100,
        description="Copy Marking",
        translate=True,
        hint="Printed above the heading of the customer's copy, e.g. Original for Recipient. "
        "Leave blank to print none.",
    )
    show_signatory = Boolean(
        default=False,
        description="Signature Block",
        hint="Print a space for the signature of the company's authorised signatory at the "
        "foot of every customer invoice and credit note, as Indian GST invoices need.",
    )

    # The seller details beyond the Tax ID and Company Registry that the law here asks every
    # invoice to state. Each is printed whenever the company has filled it in, in any country;
    # these decide which ones the company form ASKS for (Company.asks_*), so a company is shown
    # what its own country requires and nothing else. A Local Tax Number is asked for wherever
    # the regime names one (local_tax_id_label). Posting checks the two a company always
    # has when they apply (FinancialDocument._validate_regime_for_posting).
    show_legal_form = Boolean(
        default=False,
        description="Legal Form",
        hint="Invoices state the company's legal form (SAS, GmbH, Lda.), and posting refuses an "
        "invoice while the company has none.",
    )
    show_share_capital = Boolean(
        default=False,
        description="Share Capital",
        hint="Invoices state the company's share capital.",
    )
    show_registry_authority = Boolean(
        default=False,
        description="Registered At",
        hint="Invoices name the registry that holds the Company Registry number (RCS Paris, "
        "Amtsgericht München), and posting refuses an invoice that states the number without it.",
    )
    show_managing_directors = Boolean(
        default=False,
        description="Managing Directors",
        hint="Invoices name the company's managing directors.",
    )

    # What posting refuses.
    require_seller_tax_id = Boolean(
        default=False,
        description="Tax ID Required to Charge Tax",
        hint="Refuse to post an invoice that charges tax while the company has no Tax ID.",
    )
    require_company_registry = Boolean(
        default=False,
        description="Company Registry Required",
        hint="Refuse to post a customer invoice while the company has no Company Registry number.",
    )

    async def create(cls, records):
        result = await super().create(records)
        await cls._enable_second_languages([record.id for record in result])
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if vals.get("second_language"):
            await cls._enable_second_languages([record.id for record in records])
        return result

    async def _enable_second_languages(cls, regime_ids):
        """Enable each regime's second language. Its labels are read from the language's
        translations, which exist only once it is enabled — left disabled, every label it
        should print would be missing, and an invoice the law requires in Arabic would print
        in English alone without a word said."""
        Language = get_model("Language")
        with elevate():
            regimes = await cls.filter(id__in=regime_ids, second_language__isnull=False).all()
            language_ids = {regime.second_language_id for regime in regimes}
            if not language_ids:
                return
            for language in await Language.filter(id__in=list(language_ids)).include_archived().all():
                if not language.active:
                    await language.update(active=True)

    async def apply_shipped_seller_details(cls, module_identifier):
        """Bring an existing database's copy of a localization's regime up to the seller
        details (`show_legal_form`, …) its `data/invoice_regime.yaml` now ships.

        The regime is seeded `apply_once`, so a value added to the file later never reaches a
        database that already has it. This is how a pack's migration delivers it — from the
        SAME file a fresh install loads, so the two cannot disagree. Only ever turns a flag
        ON, so it runs once by ledger and a flag somebody later switched off stays off.
        Elevated (a migration). Idempotent.
        """
        import os
        import yaml as _yaml

        module = await get_model("Module").filter(identifier=module_identifier).first()
        if not module or not module.path:
            return
        path = os.path.join(module.path, "data", "invoice_regime.yaml")
        if not os.path.exists(path):
            return
        with open(path) as f:
            entries = _yaml.safe_load(f) or []
        flags = ("show_legal_form", "show_share_capital", "show_registry_authority", "show_managing_directors")
        with elevate():
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("data_type") != "InvoiceRegime":
                    continue
                shipped = {flag: True for flag in flags if entry.get(flag)}
                if not shipped or not entry.get("identifier"):
                    continue
                regime = await cls.filter(identifier=entry["identifier"]).first()
                if regime:
                    await regime.update(**shipped)

    async def for_countries(cls, country_ids) -> dict:
        """{country id: regime} for the given countries — one query for any number of them.
        A country with no regime is simply absent."""
        ids = {cid for cid in country_ids if cid}
        if not ids:
            return {}
        regimes = await cls.filter(country__in=list(ids)).all()
        return {regime.country_id: regime for regime in regimes}
