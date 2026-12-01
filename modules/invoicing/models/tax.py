# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, spread_rounded
from fullfinity.engine.template_compiler import currency_display_dict

from ._ledger import KEPT_STATES, kept_by_the_books


class Tax(Model):
    _verbose_name = "Tax"
    _track = True
    name = Char(
        max_length=255,
        description="Tax Name",
        required=True,
    )
    rate = Float(
        description="Tax Rate",
        required=True,
    )
    computation_method = Selection(
        choices=["Inclusive", "Exclusive"],
        description="Tax Computation Method",
        required=True,
        default="Exclusive",
    )
    sequence = Integer(
        description="Tax Computation Sequence",
        default=10,
    )
    applies_on = Selection(
        choices=["Sale", "Purchase", "Both"],
        description="Applicable On",
        required=True,
        default="Both",
    )
    # A COMPOUND tax: this tax is levied on the net plus the taxes before it in sequence.
    # The flag sits on the tax that compounds, and every computation reads it that way
    # (`compute_tax`, the till's taxMath.js). It used to be labelled "Include Tax in Base for
    # Subsequent Taxes" — the opposite reading — so a user who followed the label switched
    # it on the FIRST tax, where it changes nothing, and the second was under-charged.
    affect_subsequent_taxes = Boolean(
        description="Charged on Earlier Taxes",
        hint="A compound tax: charged on the price plus the taxes applied before it on the "
        "same line — e.g. a VAT charged on top of an excise duty. Switch it on for the "
        "later tax.",
        default=False,
    )
    # HOW the tax treats a supply — charged at a rate, zero-rated, exempt, reverse-charged.
    # One answer for every document that states it: the printed invoice names the exemption
    # or reverse charge from here, and the e-invoice maps the readable label to its UNCL5305
    # code (S/Z/E/AE/K/G/O) only at the wire boundary.
    vat_category = Selection(
        choices=[
            "Standard Rate",
            "Zero Rated",
            "Exempt",
            "Reverse Charge",
            "Intra-Community Supply",
            "Export (Outside EU)",
            "Outside Scope",
        ],
        default="Standard Rate",
        max_length=32,
        description="Tax Treatment",
        hint="How this tax treats the supply. Anything but Standard Rate is stated on the "
        "invoice with its exemption reason.",
    )
    exemption_reason = Char(
        max_length=255,
        description="Exemption Reason",
        hint="The legal wording printed on invoices that use this tax, in the language the "
        "law requires — e.g. 'Autoliquidation', 'Steuerschuldnerschaft des Leistungsempfängers'.",
    )
    # The coded form of the same reason (BT-121), from the CEF VATEX code list — an external
    # standard's token, so stored as the standard writes it. Optional: where the list has no
    # code for a provision (the German small-business exemption, § 19 UStG), the wording
    # alone states it.
    exemption_reason_code = Char(
        max_length=32,
        description="Exemption Reason Code",
        hint="The VATEX code e-invoices state beside the reason, e.g. VATEX-EU-IC, "
        "VATEX-FR-FRANCHISE. Leave blank where the code list has none for this provision.",
    )
    # Reverse charge on a PURCHASE: the supplier charges nothing and the buyer accounts for
    # the tax themselves — owed and, where they may, recovered in the same return. The
    # distribution lines book the recoverable side as usual; the owed side goes to
    # `self_assessed_account` as a mirror of the same amount. Nothing is added to the bill,
    # because the supplier is not paid it.
    self_assessed = Boolean(
        default=False,
        description="Self-Assessed",
        hint="The buyer accounts for this tax instead of paying it to the supplier — e.g. "
        "services bought from abroad or goods acquired from another EU country. It is "
        "booked as owed and as recoverable, and not added to the bill.",
    )
    self_assessed_account = ManyToOne(
        "Account",
        related_name="self_assessed_taxes",
        description="Owed Tax Account",
        hint="Where the tax the company owes on a self-assessed purchase is booked. Leave "
        "blank to use the company's tax payable account.",
        on_delete="RESTRICT",
        filter="Q(type__nin=['Receivable', 'Payable'])",
    )
    # Import VAT is levied on the value customs assessed — the goods' cost, insurance and
    # freight to the border plus the duty — not on the supplier's price. That value comes
    # from the customs declaration, in the company's currency, and is entered per bill line
    # (`FinancialDocumentLine.customs_value`). Explicit, because "self-assessed" alone does
    # not say it: a reverse charge on imported services is levied on the price.
    levied_on_customs_value = Boolean(
        default=False,
        description="Levied on the Customs Value",
        hint="Import VAT: levied on the value customs assessed rather than on the supplier's "
        "price. Bills using it ask for each line's Customs Value from the customs declaration.",
    )
    distribution_lines = OneToMany(
        "TaxDistribution",
        related_name="tax",
        description="Distribution Lines for Account Allocation",
        clone=True,
    )
    companies = ManyToMany(
        "Company",
        related_name="taxes",
        through="FkTaxCompany",
        description="Companies",
        hint="Companies that have adopted this tax by selecting a fiscal localization. "
        "Blank means the tax is global — available to every company.",
    )

    @Model.validate("self_assessed", "applies_on", "computation_method", "affect_subsequent_taxes", "levied_on_customs_value")
    async def validate_self_assessment(self):
        """Only something BOUGHT is self-assessed, and its tax sits on top of the price."""
        if self.levied_on_customs_value and not self.self_assessed:
            raise ValidationError(t(
                "A tax levied on the customs value is import VAT the buyer accounts for "
                "themselves, so it must be self-assessed."
            ))
        if not self.self_assessed:
            return
        if self.applies_on != "Purchase":
            raise ValidationError(t(
                "A self-assessed tax is the buyer's to account for, so it applies on purchases only."
            ))
        if self.computation_method != "Exclusive" or self.affect_subsequent_taxes:
            raise ValidationError(t(
                "A self-assessed tax is not part of the price paid, so it must be exclusive "
                "and cannot be included in the base of other taxes."
            ))

    async def compute_tax(
        cls, taxes, base_amount, is_refund=False, company_id=None, totals_only=False, from_net=False
    ) -> dict:
        """
        Compute multiple taxes on a line amount — the ONE answer to "what is this line
        net, what is its tax, what is its total".

        Args:
            taxes: List of Tax objects that apply to the invoice line.
            base_amount: The line amount AS PRICED (quantity × unit price, after
                discount) — can be negative for credit notes. With an `Inclusive` tax
                that amount already contains the tax; with only `Exclusive` taxes it is
                the net.
            is_refund: If True, use refund accounts for tax distribution.
            company_id: Optional company ID for validating tax accounts belong to company.
            totals_only: If True, only compute total tax amount without fetching
                distribution lines or accounts. Much faster for UI effects.
            from_net: The amount is ALREADY the net (a line's stored `subtotal`), so no
                tax is extracted from it — inclusive taxes are levied on it like any
                other. Posting and breakdowns work from the stored net and pass this;
                pricing a line from its unit price does not.

        Returns:
            `total` — the tax; `total_excluded` — the net (the line's subtotal);
            `total_included` — net plus tax (the line's total); `lines` — the breakdown
            per tax and account, each with its `amount` and the net `base` it was
            levied on. All preserve the sign of base_amount (negative for credit notes).

            Read the subtotal and total from here. `amount + total` is right only when
            every tax is exclusive — with an inclusive tax the amount already holds the
            tax, and adding it again overstates the line by exactly the tax.
        """
        if not taxes:
            return {
                "total": 0,
                "lines": [],
                "total_excluded": base_amount,
                "total_included": base_amount,
            }

        taxes = sorted(taxes, key=lambda t: t.sequence)  # Apply taxes in sequence
        total_tax = 0
        tax_lines = []

        # Preserve sign for credit notes - tax calculation uses absolute values,
        # then we apply the original sign
        sign = 1 if base_amount >= 0 else -1
        abs_base = abs(base_amount)

        # Every tax is levied on the NET — plus, for a tax that compounds, the taxes
        # before it — so each tax amount is a fixed multiple of the net. One pass over a
        # net of 1 gives those multiples; the inclusive ones say how much of the priced
        # amount is tax, which fixes the net in a single division. That handles any mix:
        # two inclusive taxes are not each extracted from the full amount (which
        # over-extracts), and an exclusive tax beside an inclusive one is levied on the
        # net, not on a price that already holds the other tax.
        factors = []
        running = 0.0
        for tax in taxes:
            unit_base = 1.0 + (running if tax.affect_subsequent_taxes else 0.0)
            unit_tax = unit_base * (tax.rate / 100)
            factors.append((unit_base, unit_tax))
            running += unit_tax
        included = sum(
            unit_tax
            for tax, (_unit_base, unit_tax) in zip(taxes, factors)
            if tax.computation_method != "Exclusive"
        )
        abs_net = abs_base if from_net else abs_base / (1 + included)

        for tax, (unit_base, unit_tax) in zip(taxes, factors):
            abs_tax_base = abs_net * unit_base
            tax_amount = abs_net * unit_tax * sign

            if not totals_only:
                # Fetch distribution lines (fetch_related is idempotent - checks _fetched_fields internally)
                await tax.fetch_related("distribution_lines")
                distribution_lines = tax.distribution_lines

                if not distribution_lines:
                    raise UserError(t("The tax '{name}' must have distribution lines", name=tax.name))

                # Validate that distribution percentages sum to 100%
                total_percentage = sum(line.percentage for line in distribution_lines)
                if abs(total_percentage - 100) > 0.01:
                    raise UserError(
                        t("Tax '{name}' distribution lines must sum to 100% (currently {total_percentage}%)", name=tax.name, total_percentage=total_percentage)
                    )

                # Distribute the tax among the accounts
                for line in distribution_lines:
                    await line.fetch_related("account", "refund_account")
                    account = line.refund_account if is_refund else line.account
                    # Fall back to the tax role when a distribution line names no
                    # account: refunds → the tax-refund (recoverable) account, otherwise
                    # the tax-payable account. required=False keeps this pure calc
                    # non-raising; posting-side validation surfaces a real gap.
                    if not account:
                        account = await get_model("Account").resolve_role(
                            "tax_refund" if is_refund else "tax_payable",
                            company_id=company_id,
                            required=False,
                        )

                    # Validate account belongs to document's company (if company_id provided)
                    if company_id and account:
                        await account.fetch_related("companies")
                        # Account must either have no company restriction OR include the document's company
                        if account.companies:
                            company_ids = [c.id for c in account.companies]
                            if company_id not in company_ids:
                                raise UserError(
                                    t(
                                        "Tax '{name}' has account '{code} - {account_name}' "
                                        "which is not available for the document's company. "
                                        "Please configure company-specific tax distribution.",
                                        name=tax.name,
                                        code=account.code,
                                        account_name=account.name,
                                    )
                                )

                    allocated_amount = tax_amount * (line.percentage / 100)
                    # Apportion the taxable base by the same percentage so that
                    # summing `base` per tax across its distribution lines recovers
                    # the true base (no double-counting when a tax splits accounts).
                    allocated_base = (abs_tax_base * sign) * (line.percentage / 100)
                    # Document-facing label for this portion. A distribution line
                    # that names a legal component (e.g. India CGST/SGST, one tax
                    # split across two accounts) shows under that component at its
                    # effective rate; an ordinary single-account tax (VAT, GST,
                    # sales tax) shows under the tax's own name.
                    if line.tax_component:
                        component_rate = tax.rate * (line.percentage / 100)
                        display = f"{line.tax_component} {component_rate:g}%"
                    else:
                        display = tax.name
                    tax_lines.append(
                        {
                            "tax": tax.name,
                            "tax_id": tax.id,
                            "account": account.id if account else None,
                            "amount": allocated_amount,
                            "base": allocated_base,
                            "display": display,
                            "component": line.tax_component or None,
                            "self_assessed": bool(tax.self_assessed),
                            "tax_side": None,
                        }
                    )

            if tax.self_assessed:
                # The buyer owes it themselves: the distribution lines above booked the
                # recoverable side, and the owed side mirrors it on the sales side of the
                # return. Nothing is charged, so the line's tax and total are untouched.
                if not totals_only:
                    await tax.fetch_related("self_assessed_account", "distribution_lines__owed_account")
                    owed_account = tax.self_assessed_account
                    if not owed_account:
                        owed_account = await get_model("Account").resolve_role(
                            "tax_payable", company_id=company_id, required=False,
                        )
                    # Owed per component when the components are owed to their own
                    # accounts — one mirror per distribution line, in the same order as
                    # the recoverable lines, so split_tax can pair them. Otherwise owed whole.
                    components = tax.distribution_lines if any(
                        line.owed_account_id for line in tax.distribution_lines
                    ) else []
                    for line in components or [None]:
                        share = (line.percentage / 100) if line is not None else 1.0
                        account = (line.owed_account if line is not None else None) or owed_account
                        tax_lines.append(
                            {
                                "tax": tax.name,
                                "tax_id": tax.id,
                                "account": account.id if account else None,
                                "amount": -tax_amount * share,
                                "base": abs_tax_base * sign * share,
                                "display": (
                                    f"{line.tax_component} {tax.rate * share:g}%"
                                    if line is not None and line.tax_component else tax.name
                                ),
                                "component": (line.tax_component or None) if line is not None else None,
                                "self_assessed": True,
                                "tax_side": "Sale",
                            }
                        )
                continue

            total_tax += tax_amount  # Update total tax (preserves sign)

        net = abs_net * sign
        return {
            "total": total_tax,
            "lines": tax_lines,
            "total_excluded": net,
            "total_included": net + total_tax,
        }

    async def compute_line(
        cls, taxes, quantity, unit_price, discount=0.0, currency=None, fraction=1.0, from_net=False
    ) -> dict:
        """One document line's `subtotal`, `tax` and `total` — rounded, and the ONE answer
        every line type gives (order, purchase, invoice, rental, repair, field service,
        subscription, recurring schedule, return, till).

        The line is priced as entered: quantity × unit price, less the line `discount`
        (%). Rounding anchors on that entered price — the net is the rounded price less
        the rounded tax inside it — so a 9.99 shelf price with tax included totals 9.99,
        never 9.98 or 10.00. Without an inclusive tax nothing is inside, and the net is
        simply the rounded price. The tax is rounded once per line, and the total is
        net + tax, so a document's totals are sums of its lines' and always reconcile.

        `fraction` is the share of the line's net still taxed after a document-level
        discount (a coupon or promotion) — tax is charged on what is paid. `from_net` says
        the price IS the net (an expense entered before tax): no tax is inside it.
        `currency` sets the rounding step (its `rounding`, else 0.01).

        Seven line models once assembled these figures each around `compute_tax`, and
        disagreed on whether to round at all — an invoice and the order it came from
        could differ by a cent. Do not re-derive them; call this.
        """
        rounding = (currency.rounding if currency else None) or 0.01
        priced = (quantity or 0.0) * (unit_price or 0.0) * (1 - (discount or 0.0) / 100.0)
        result = await cls.compute_tax(list(taxes or []), priced, totals_only=True, from_net=from_net)
        inside = priced - result["total_excluded"]
        subtotal = round_float(
            round_float(priced, rounding=rounding) - round_float(inside, rounding=rounding),
            rounding=rounding,
        )
        tax = round_float(result["total"] * (1.0 if fraction is None else fraction), rounding=rounding)
        return {
            "subtotal": subtotal,
            "tax": tax,
            "total": round_float(subtotal + tax, rounding=rounding),
        }

    async def price_for_net(cls, taxes, net, currency=None) -> float:
        """The price to ENTER on a line so that its net (`compute_line`'s `subtotal`) is
        `net` — the inverse of pricing. A line is priced as entered, so with an inclusive
        tax the entered figure must already hold that tax, or pricing would extract it
        from the net a second time. Without one, the price is the net."""
        rounding = (currency.rounding if currency else None) or 0.01
        inclusive = [tax for tax in (taxes or []) if tax.computation_method == "Inclusive"]
        if not inclusive:
            return round_float(net or 0.0, rounding=rounding)
        result = await cls.compute_tax(inclusive, net or 0.0, totals_only=True, from_net=True)
        return round_float(result["total_included"], rounding=rounding)

    async def split_tax(cls, taxes, net, tax, currency=None, is_refund=False, company_id=None) -> list:
        """A line's `tax` split over its taxes and their distribution accounts.

        `compute_tax` gives each portion levied on the line's `net`; those portions are
        then rounded so they add up to `tax` — the line's own rounded tax
        (`compute_line`) — exactly. Rounding each portion on its own does not: a tax
        split 50/50 over two accounts turns 0.05 into 0.03 + 0.03. So what a document
        posts, what its breakdown prints and what its total shows are one figure.

        Returns `compute_tax`'s `lines` (tax, tax_id, account, display, component, base,
        amount) with
        `amount` and `base` rounded. Raises as `compute_tax` does for a tax with no
        distribution lines.
        """
        rounding = (currency.rounding if currency else None) or 0.01
        taxes = list(taxes or [])
        if not taxes:
            return []
        result = await cls.compute_tax(taxes, net or 0.0, is_refund, company_id=company_id, from_net=True)
        lines = result["lines"]
        if not lines:
            return []
        charged = [line for line in lines if not line["self_assessed"]]
        amounts = {
            id(line): amount
            for line, amount in zip(
                charged, spread_rounded([line["amount"] for line in charged], tax or 0.0, rounding)
            )
        }
        # A self-assessed tax is not in the line's `tax` (nothing is charged), so it is
        # rounded on its own: once per tax, spread over its recoverable lines, and the owed
        # mirror is exactly that rounded figure negated — the two always cancel.
        for tax_id in dict.fromkeys(line["tax_id"] for line in lines if line["self_assessed"]):
            recoverable = [l for l in lines if l["tax_id"] == tax_id and l["self_assessed"] and not l["tax_side"]]
            owed = [l for l in lines if l["tax_id"] == tax_id and l["tax_side"] == "Sale"]
            levied = round_float(sum(l["amount"] for l in recoverable), rounding=rounding)
            for line, amount in zip(recoverable, spread_rounded([l["amount"] for l in recoverable], levied, rounding)):
                amounts[id(line)] = amount
            if len(owed) == len(recoverable) > 1:
                # Owed per component: each mirrors its recoverable twin to the cent.
                for line, twin in zip(owed, recoverable):
                    amounts[id(line)] = -amounts[id(twin)]
            else:
                for line in owed:
                    amounts[id(line)] = -levied
        return [
            {**line, "amount": amounts[id(line)], "base": round_float(line["base"], rounding=rounding)}
            for line in lines
        ]

    async def compute_breakdown(cls, line_inputs, currency=None) -> list:
        """Group tax into customer-facing breakdown lines by component.

        `line_inputs` is an iterable of `(taxes, net, tax)` — one per document line: the
        line's NET (its `subtotal`, after discounts, tax excluded, or what is left of it
        after a document discount) and the tax it charges (`compute_line`'s `tax`). A
        `(taxes, net)` pair levies the tax on the net and rounds it. Each line's tax is
        split over its components (`split_tax`) and accumulated by the component's display
        label, so a split tax (India CGST/SGST — one tax across two accounts) renders as
        separate lines while a single-account tax (VAT, TVA, sales tax) collapses to one
        line under the tax's own name. Zero-rate taxes are omitted (they contribute
        nothing to a tax summary). The rows add up to the document's total tax.

        Returns `[{name, amount, currency}]` in first-seen order — the shape the
        `tax_breakdown` JSON field feeds to the form, portal and PDF templates.
        This is the single source of truth for every document's tax breakdown;
        callers must not re-derive tax names themselves.
        """
        currency_data = currency_display_dict(currency)
        rounding = (currency.rounding if currency else None) or 0.01

        totals = {}  # display label -> amount
        order = []  # preserve first-seen order for stable rendering

        for line_input in line_inputs:
            taxes, net = line_input[0], line_input[1] or 0.0
            # Zero rates contribute nothing, and a self-assessed tax is not charged to the
            # customer at all — it is the buyer's own to account for.
            taxable = [tax for tax in (taxes or []) if tax.rate and not tax.self_assessed]
            if not taxable:
                continue
            if len(line_input) > 2:
                tax = line_input[2]
            else:
                levied = await cls.compute_tax(taxable, net, totals_only=True, from_net=True)
                tax = round_float(levied["total"], rounding=rounding)
            for tax_line in await cls.split_tax(taxable, net, tax, currency=currency):
                name = tax_line["display"]
                if name not in totals:
                    totals[name] = 0.0
                    order.append(name)
                totals[name] += tax_line.get("amount", 0.0)

        return [
            {"name": name, "amount": round_float(totals[name], rounding=rounding), "currency": currency_data}
            for name in order
        ]

    async def apply_shipped_treatments(cls, module_identifier):
        """Bring an existing database's copies of a localization's taxes up to the tax
        treatment (`vat_category`, `exemption_reason`, `exemption_reason_code`,
        `levied_on_customs_value`) its `data/taxes.yaml` now ships.

        Taxes are seeded `apply_once`, so a value added to the file later never reaches a
        database that already has the tax. This is how a pack's migration delivers it — from
        the SAME file a fresh install loads, so the two can never disagree. Only a tax still
        on the default treatment with no reason is touched: one somebody classified by hand
        keeps their choice. Runs elevated (a migration, across every company). Idempotent.
        """
        import os
        import yaml as _yaml

        module = await get_model("Module").filter(identifier=module_identifier).first()
        if not module or not module.path:
            return
        taxes_path = os.path.join(module.path, "data", "taxes.yaml")
        if not os.path.exists(taxes_path):
            return
        with open(taxes_path) as f:
            entries = _yaml.safe_load(f) or []
        with elevate():
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("data_type") != "Tax":
                    continue
                if not entry.get("identifier"):
                    continue
                category = entry.get("vat_category")
                customs = bool(entry.get("levied_on_customs_value"))
                if not (category or customs):
                    continue
                tax = await cls.filter(identifier=entry["identifier"]).include_archived().first()
                if not tax:
                    continue
                # Import VAT levied on the customs value. Only ever turned ON: a tax the file
                # levies on the price has nothing to carry. A pack shipping this flag runs this
                # once, by ledger, so a tax somebody later switched off stays off.
                if customs and not tax.levied_on_customs_value and tax.self_assessed:
                    await tax.update(levied_on_customs_value=True)
                if not category:
                    continue
                if tax.vat_category == "Standard Rate" and not tax.exemption_reason:
                    await tax.update(vat_category=category, exemption_reason=entry.get("exemption_reason") or None)
                # The coded reason, where the file names one and the tax still states the
                # treatment the file ships — a code beside somebody's own reclassification
                # would contradict it.
                code = entry.get("exemption_reason_code")
                if code and not tax.exemption_reason_code and tax.vat_category == category:
                    await tax.update(exemption_reason_code=code)

    async def apply_localization_taxes(cls, module, company_id):
        """Adopt a fiscal localization's taxes for one company.

        A pack's taxes are SHARED records (keyed by `identifier`, seeded once at module
        install). This scopes them to `company_id` by upserting one `FkTaxCompany`
        adoption row per tax — so the company sees only its own country's taxes (plus
        global, company-less ones) in every tax picker, enforced by the
        `tax_company_isolation_rule` record rule. Runs on every adoption (first install
        AND a later company picking an already-installed localization), which is why it
        reads the taxes file directly rather than relying on module-install seeding.

        Mirrors `Account.apply_localization_chart`. The identifier lookups below read
        `Tax`, which the `tax_company_isolation_rule` record rule would otherwise hide
        once another company has adopted the same tax — so this must run with rules
        bypassed: the settings-form path wraps it in `elevate()`, and the migration
        backfill runs in the rule-free system context (as the account backfill does).
        """
        import os
        import yaml as _yaml

        if not module or not module.path or not company_id:
            return
        taxes_path = os.path.join(module.path, "data", "taxes.yaml")
        if not os.path.exists(taxes_path):
            return
        with open(taxes_path) as f:
            entries = _yaml.safe_load(f) or []

        Fk = get_model("FkTaxCompany")
        # Scoped to the company being set up, for the same reason as
        # `Account.apply_localization_chart`: `FkTaxCompany` declares a `company` field,
        # so its reads are company-isolated. The adopting company is routinely not the
        # reader's selected one (the settings form saves against `env.company_id`; the
        # migration backfill loops every company), so without narrowing the selection the
        # existence probe below would miss the existing row and insert a duplicate.
        with as_company(company_id):
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("data_type") != "Tax":
                    continue
                identifier = entry.get("identifier")
                if not identifier:
                    continue
                tax = await cls.filter(identifier=identifier).first()
                if not tax:
                    continue
                existing = await Fk.filter(
                    tax__id=tax.id, company__id=company_id
                ).first()
                if not existing:
                    await Fk.create(tax=tax.id, company=company_id)

    async def delete(cls, records):
        """A tax a posted booking or an issued document names is kept: deleting it would
        blank the tax on those journal items and drop it from the document lines, changing
        what was booked and invoiced. (A tax has no archive: one no longer charged is taken
        off the products and defaults that apply it, and stays for the books.)"""
        ids = [r.id for r in records if r.id]
        if ids and (
            await kept_by_the_books("JournalEntryLine", tax__in=ids, entry_state__in=KEPT_STATES)
            or await kept_by_the_books("FinancialDocumentLine", taxes__id__in=ids, doc_state__in=KEPT_STATES)
        ):
            raise UserError(
                t("This tax is used on posted entries or documents, so it cannot be deleted. Take it off "
                  "the products and default settings that apply it instead.")
            )
        return await super().delete(records)


class TaxDistribution(Model):
    _verbose_name = "Tax Distribution"
    _name_field = "account"
    tax = ManyToOne(
        "Tax",
        related_name="distribution_lines",
        required=True,
        description="Tax",
        on_delete="CASCADE",
    )
    sequence = Integer(
        description="Sequence",
        default=10,
    )
    account = ManyToOne(
        "Account",
        related_name="distribution_lines",
        required=True,
        description="Account",
        on_delete="RESTRICT",
        # Tax collected is owed to the authority (a liability); tax paid is recoverable
        # (an asset). Never a receivable or payable — those are the contact's control
        # accounts and posting tax there breaks the ledger they reconcile against.
        filter="Q(type__nin=['Receivable', 'Payable'])",
    )
    percentage = Float(
        description="Percentage of Tax Allocated",
        required=True,
    )
    tax_component = Char(
        max_length=64,
        description="Tax Component",
        hint="Legal component name shown on documents when one tax splits across "
        "accounts (e.g. CGST, SGST). Leave blank to show under the tax's own name.",
    )
    refund_account = ManyToOne(
        "Account",
        related_name="refund_distribution_lines",
        required=True,
        description="Refund Account",
        on_delete="RESTRICT",
        filter="Q(type__nin=['Receivable', 'Payable'])",
    )
    owed_account = ManyToOne(
        "Account",
        related_name="owed_distribution_lines",
        description="Owed Account",
        hint="Self-assessed taxes only: where this component of the tax you owe is booked, "
        "when the components are owed to separate accounts (India's CGST and SGST under "
        "reverse charge). Blank books the whole owed tax to the tax's Owed Tax Account.",
        on_delete="RESTRICT",
        filter="Q(type__nin=['Receivable', 'Payable'])",
    )
    # A share of the tax the customer is charged but the business is not asked to pay over:
    # a German flat-rate farmer (§ 24 UStG) charges the average rate and keeps the part a
    # flat-rate input tax of the same size cancels. It is booked to its account like any
    # share, so the invoice and the books are right, but the return reports none of it —
    # only its base, which is the whole tax's base. Read once per journal item when it is
    # booked (`JournalEntryLine.tax_kept`), so changing this later does not rewrite the
    # returns already filed.
    kept = Boolean(
        default=False,
        description="Kept by the Business",
        hint="Charged to the customer but not owed to the tax authority — the flat-rate "
        "input tax a flat-rate farmer keeps. Booked to its account; no box of the tax "
        "return reports it.",
    )


class FkProductSaleTax(Model):
    """Junction table for Product sale taxes."""

    _verbose_name = "Product Sale Tax"

    product = ManyToOne(
        "Product",
        related_name="fk_sale_taxes",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="fk_product_sales",
        required=True,
        on_delete="CASCADE",
    )


class FkProductPurchaseTax(Model):
    """Junction table for Product purchase taxes."""

    _verbose_name = "Product Purchase Tax"

    product = ManyToOne(
        "Product",
        related_name="fk_purchase_taxes",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="fk_product_purchases",
        required=True,
        on_delete="CASCADE",
    )


class FkTaxCompany(Model):
    """Adoption junction: which companies have adopted a shared Tax.

    A Tax is a shared record (keyed by `identifier`); a company adopts its country's
    taxes when it selects a fiscal localization (see `Tax.apply_localization_taxes`).
    An empty adoption set (no `FkTaxCompany` rows) means the tax is global — visible to
    every company. Declaring `company` here opts the junction into automatic
    multi-company read isolation, exactly like `FkAccountCompany`. There is no overlay
    payload: a tax's rate and name are intrinsic and do not vary per company.
    """

    _verbose_name = "Tax Company"

    tax = ManyToOne("Tax", related_name="tax_companies", on_delete="CASCADE")
    company = ManyToOne("Company", related_name="company_taxes", on_delete="CASCADE")
