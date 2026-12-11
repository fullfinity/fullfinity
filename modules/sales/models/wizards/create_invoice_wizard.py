# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError, ValidationError
from fullfinity.engine.utils import is_zero, round_float


class CreateInvoiceWizard(Model):
    """Wizard to create invoices from sales orders."""

    _verbose_name = "Create Invoice"
    _transient = True

    # === Source ===
    order = ManyToOne(
        "SaleOrder",
        related_name="invoice_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )

    # === Invoice Options ===
    invoice_type = Selection(
        choices=["Regular", "Down Payment (Percentage)", "Down Payment (Fixed)"],
        default="Regular",
        description="Invoice Type",
        required=True,
    )

    # Down payment options
    down_payment_percentage = Float(
        description="Down Payment %",
        hint="Percentage of order total for down payment",
    )
    down_payment_amount = Monetary(
        description="Down Payment Amount",
        currency_field="currency",
        hint="Fixed amount for down payment",
    )

    # === Invoice Details ===
    invoice_date = Date(
        description="Invoice Date",
        default=lambda self: company_today(),
    )

    # === Related ===
    currency = ManyToOne(
        "Currency",
        related_name="invoice_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("invoice_type")
    async def on_invoice_type_change(self):
        """Clear irrelevant fields when invoice type changes."""
        if self.invoice_type == "Regular":
            self.down_payment_percentage = None
            self.down_payment_amount = None
        elif self.invoice_type == "Down Payment (Percentage)":
            self.down_payment_amount = None
            if not self.down_payment_percentage:
                self.down_payment_percentage = 10.0  # Default 10%
        elif self.invoice_type == "Down Payment (Fixed)":
            self.down_payment_percentage = None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_create_invoice(self):
        """Create the invoice based on wizard settings."""
        await self.fetch_related(
            "order",
            "order__lines",
            "order__contact",
            "order__company",
            "order__currency",
            "order__invoice_address",
            "order__delivery_address",
            "order__user",
        )

        order = self.order
        if not order:
            raise UserError("No sales order specified.")

        if order.state != "Confirmed":
            raise UserError("Can only create invoices for confirmed orders.")

        if order.invoice_status == "Fully Invoiced":
            raise UserError("This order is already fully invoiced.")

        env = env_ctx.get()
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # Invoicing a confirmed order is an authorized salesperson action, but the
        # invoice is an invoicing-domain document (FinancialDocument/Line — invoicing_admin/
        # bookkeeper only). A sales_user isn't an invoicing user, so mint the invoice as a
        # system consequence rather than granting sales users invoice-create.
        with elevate():
            # Create the invoice
            if self.invoice_type == "Regular":
                invoice = await self._create_regular_invoice(order, FinancialDocument, FinancialDocumentLine)
            else:
                invoice = await self._create_down_payment_invoice(order, FinancialDocument, FinancialDocumentLine)

        if not invoice:
            raise UserError("No invoiceable lines found.")

        # A draft has no number yet (it is earned at posting), so the message names the order.
        return await open_created("FinancialDocument", invoice.id,
                                  t("Draft invoice created for {order}.", order=order.name))

    async def _create_regular_invoice(self, order, FinancialDocument, FinancialDocumentLine):
        """Create a regular invoice from order lines."""
        env = env_ctx.get()

        # Resolve the Sale journal without forcing setup: the company's own → the
        # shipped company-less one. Only raise if no Sale journal exists at all.
        Journal = get_model("Journal")
        journal = await Journal.resolve_default(order.company_id, "Sale")

        if not journal:
            raise UserError("No sales journal configured for this company.")

        # The due date follows the payment terms on the invoice itself
        # (FinancialDocument.compute_due_date).
        invoice_date = self.invoice_date or await company_today(order.company_id)

        # Create invoice header
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=order.contact,
            invoice_address=order.invoice_address,
            delivery_address=order.delivery_address,
            company=order.company,
            currency=order.currency,
            journal=journal,
            date=invoice_date,
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=order.name,
            user=order.user,
        )

        # Build list of lines to invoice, smartly including sections/notes.
        # A Section is included only if at least one product line after it
        # (before the next section) will be invoiced. Notes within such a
        # group are also included.
        order_lines = list(order.lines or [])

        # First pass: determine which product lines will be invoiced
        invoiceable_indices = set()
        for i, line in enumerate(order_lines):
            if line.display_type != "Product":
                continue
            if await line.invoice_on_delivered():
                qty = line.qty_delivered - line.qty_invoiced
            else:
                qty = line.quantity - line.qty_invoiced
            if qty > 0:
                invoiceable_indices.add(i)

        if not invoiceable_indices:
            await invoice.delete()
            return None

        # Second pass: group lines by sections and determine which
        # sections/notes to include.
        # A section is included if it has at least one invoiceable product.
        # Notes before the first invoiceable product are queued; notes after
        # an invoiceable product are included immediately.
        include_indices = set(invoiceable_indices)
        current_section_idx = None
        section_has_invoiceable = False
        pending_notes = []

        for i, line in enumerate(order_lines):
            if line.display_type == "Section":
                current_section_idx = i
                section_has_invoiceable = False
                pending_notes = []
            elif line.display_type == "Note":
                if section_has_invoiceable:
                    include_indices.add(i)
                else:
                    pending_notes.append(i)
            elif line.display_type == "Product" and i in invoiceable_indices:
                section_has_invoiceable = True
                if current_section_idx is not None:
                    include_indices.add(current_section_idx)
                include_indices.update(pending_notes)
                pending_notes = []

        # The order's document-level (global) discount is a VAT allowance: it reduces the
        # taxable base proportionally. We carry it onto the invoice by folding the surviving
        # fraction into each product line's discount (compounded with the line's own
        # discount), so the invoice reduces its taxable base — and therefore its tax and
        # total — by exactly the same factor as the order. This needs no header field or
        # posting change: FinancialDocumentLine.discount already flows through the invoice's
        # totals, tax breakdown and journal entry. Partial/progress invoices invoice a
        # proportional slice of the discount automatically (same factor, fewer lines).
        gfactor = order._global_discount_factor(order.subtotal)

        # Create invoice lines in sequence order — all in ONE create, each already linked
        # to the order line it bills. Creating them one at a time, then linking each from
        # the order line's side, cost ~40 queries a line (the line's derived account, unit
        # and taxes resolved per line; every order-line write running its own hooks).
        line_vals = []
        seq = 10

        for i, line in enumerate(order_lines):
            if i not in include_indices:
                continue

            if line.display_type in ("Section", "Note"):
                line_vals.append({
                    "financial_document": invoice,
                    "display_type": line.display_type,
                    "description": line.description,
                    "sequence": seq,
                })
                seq += 10
            else:
                # Product line — basis is per-line (timesheet lines bill delivered)
                if await line.invoice_on_delivered():
                    qty_to_invoice = line.qty_delivered - line.qty_invoiced
                else:
                    qty_to_invoice = line.quantity - line.qty_invoiced

                await line.fetch_related("taxes")
                tax_ids = [["link", t.id] for t in (line.taxes or [])]

                # Per-line discount compounded with the order's global discount factor,
                # so the invoice line reduces its base by both (line + document-level).
                line_discount = line.discount
                combined_discount = 100.0 * (1.0 - (1.0 - line_discount / 100.0) * gfactor)

                vals = {
                    "financial_document": invoice,
                    "product": line.product_variant,
                    "description": line.description,
                    "quantity": qty_to_invoice,
                    # The order line's own unit, not the product's default: quantity and
                    # unit price are both expressed in it, so billing 2 at £120 with the
                    # unit left blank invoices "2" of something the customer must guess.
                    "uom": line.uom_id,
                    "unit_price": line.unit_price,
                    # The order's cost snapshot, so the invoice reports the margin that
                    # was quoted (under perpetual inventory, the books' realised cost
                    # replaces it once the goods have shipped).
                    "cost": line.cost,
                    "discount": round(combined_discount, 4),
                    "taxes": tax_ids,
                    "sequence": seq,
                    # The shipping the order charges is a charge on the invoice as a whole,
                    # which an e-invoice states as a document-level charge, not an item.
                    "adjustment": "Freight" if line.is_shipping_line else None,
                    "sale_lines": [["link", [line.id]]],
                }
                # None: the line takes its product's account (category income, else the
                # company's default income) — derived for every line at once on create.
                account = await self._get_income_account(line, order)
                if account is not None:
                    vals["account"] = account
                line_vals.append(vals)
                seq += 10

        lines_created = sum(1 for vals in line_vals if "product" in vals)
        if lines_created:
            await FinancialDocumentLine.create(line_vals)

        if lines_created == 0:
            await invoice.delete()
            return None

        # Net off any posted, not-yet-applied down payments for this order. Each is
        # deducted with a negative line that mirrors the down-payment invoice line
        # (same liability account + taxes), so both the base and the tax net correctly
        # and the customer is billed only the remaining balance.
        await self._apply_down_payments(order, invoice, FinancialDocumentLine, seq)

        # Document-level discounts an add-on owns (coupons, gift cards). The base has no
        # coupon awareness — same split as `SaleOrder.get_additional_discounts()`, which
        # is where the matching amount comes from on the order side. Sequenced off the
        # lines that exist by now, because down-payment netting has already consumed some.
        await self._apply_additional_discounts(order, invoice, FinancialDocumentLine)

        return invoice

    async def _apply_additional_discounts(self, order, invoice, FinancialDocumentLine):
        """Seam: append the invoice's share of any document-level discount beyond the
        line and global ones. Base does nothing — the promotions module overrides it.

        Without this the order and its invoice disagree: `get_additional_discounts()`
        takes the coupon off the ORDER total, and nothing carried it across, so an order
        discounted to 90 invoiced at 100."""
        return None

    async def _apply_down_payments(self, order, invoice, FinancialDocumentLine, seq):
        """Append negative netting lines for the order's outstanding down payments.

        The deduction is capped at what this invoice actually bills. A partial invoice
        (progress billing, or invoicing on delivery) can be smaller than the advance
        taken against the whole order, and deducting the full advance would turn it into
        a negative document — a customer invoice that is really a refund. So each advance
        nets as much as this invoice can absorb and carries the rest forward on
        `applied_amount` for the next one.
        """
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        down_payments = await SaleOrderDownPayment.filter(order=order.id, applied=False).all()
        if not down_payments:
            return

        rounding = order.currency.rounding if order.currency else 0.01

        # Untaxed amount billed by the lines created above — the ceiling for all
        # deductions on this invoice. Taxes ride along on the netting lines themselves,
        # so the cap is computed (and consumed) untaxed on both sides.
        billed_lines = await FinancialDocumentLine.filter(financial_document=invoice.id).all()
        available = sum(l.subtotal for l in billed_lines if l.display_type == "Product")

        for dp in down_payments:
            if available <= 0:
                break

            await dp.fetch_related("invoice")
            dp_inv = dp.invoice
            if not dp_inv or dp_inv.state != "Posted":
                continue  # only realised advances are netted

            dp_lines = [
                l
                for l in await FinancialDocumentLine.filter(financial_document=dp_inv.id).all()
                if l.display_type == "Product"
            ]
            # Mirror basis, not the line's own subtotal: the netting line copies quantity
            # and unit price, so the cap has to be measured on exactly what it will bill.
            dp_total = sum((l.quantity or 1.0) * l.unit_price for l in dp_lines)
            remaining = dp_total - dp.applied_amount
            if remaining <= 0:
                await dp.update(applied=True)
                continue

            deduct = round_float(min(remaining, available), rounding=rounding)
            if deduct <= 0:
                break
            factor = deduct / dp_total if dp_total else 0.0

            for dpl in dp_lines:
                await dpl.fetch_related("taxes", "account")
                tax_ids = [["link", t.id] for t in (dpl.taxes or [])]
                await FinancialDocumentLine.create(
                    financial_document=invoice,
                    description=f"Down payment deducted — {dpl.description}",
                    quantity=dpl.quantity or 1.0,
                    unit_price=-dpl.unit_price * factor,
                    account=dpl.account,
                    taxes=tax_ids,
                    sequence=seq,
                )
                seq += 10

            applied_amount = dp.applied_amount + deduct
            await dp.update(
                applied_amount=applied_amount,
                applied=is_zero(dp_total - applied_amount, rounding=rounding) or applied_amount >= dp_total,
            )
            available -= deduct

    async def _create_down_payment_invoice(self, order, FinancialDocument, FinancialDocumentLine):
        """Create a down payment invoice."""
        env = env_ctx.get()

        # Calculate down payment amount
        if self.invoice_type == "Down Payment (Percentage)":
            if not self.down_payment_percentage or self.down_payment_percentage <= 0:
                raise UserError("Please specify a valid down payment percentage.")
            # The percentage is of what the customer owes, and the line below carries the
            # order's taxes — so take it off the UNTAXED amount and let the tax be added
            # on top. Taking it off the tax-inclusive total instead taxes an amount that
            # already included tax, and a "20% down payment" bills 22%.
            untaxed_total = order.total - order.total_tax
            amount = untaxed_total * (self.down_payment_percentage / 100)
            description = f"Down Payment ({self.down_payment_percentage}%)"
        else:  # Fixed amount
            if not self.down_payment_amount or self.down_payment_amount <= 0:
                raise UserError("Please specify a valid down payment amount.")
            amount = self.down_payment_amount
            description = f"Down Payment"

        # Resolve the Sale journal without forcing setup (see _create_regular_invoice).
        Journal = get_model("Journal")
        journal = await Journal.resolve_default(order.company_id, "Sale")

        if not journal:
            raise UserError("No sales journal configured for this company.")

        # Get down payment account (or default income account)
        account = await self._get_down_payment_account(order)

        # The due date follows the payment terms on the invoice itself
        # (FinancialDocument.compute_due_date).
        invoice_date = self.invoice_date or await company_today(order.company_id)

        # Create invoice header
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=order.contact,
            invoice_address=order.invoice_address,
            delivery_address=order.delivery_address,
            company=order.company,
            currency=order.currency,
            journal=journal,
            date=invoice_date,
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=f"{order.name} - Down Payment",
            user=order.user,
        )

        # Get taxes from order (use first line's taxes or default).
        # Fetch BEFORE testing: `line.taxes` on an unfetched relation is not the tax list,
        # so gating the fetch on it meant the loop never matched and the down payment was
        # billed untaxed — a 20% down payment on a 1,000 + 10% VAT order came out at 200
        # instead of 220, and the VAT was never charged on the advance at all.
        taxes = []
        for line in order.lines or []:
            if line.display_type != "Product":
                continue
            await line.fetch_related("taxes")
            if line.taxes:
                taxes = [["link", t.id] for t in line.taxes]
                break

        # Create single down payment line
        await FinancialDocumentLine.create(
            financial_document=invoice,
            description=description,
            quantity=1,
            unit_price=amount,
            account=account,
            taxes=taxes,
        )

        # Record the down payment against the order so the final invoice can net it off.
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        await SaleOrderDownPayment.create(order=order, invoice=invoice, applied=False)

        return invoice

    async def _get_income_account(self, line, order):
        """The account this order line's invoice line credits when it is NOT its product's
        own, or None — the invoice line then takes its product's account (the category's
        income account, else the company's default income), derived for all lines at once
        (`FinancialDocumentLine.compute_from_product`). An add-on overrides this to book a
        line elsewhere (a gift card sold credits a liability, not revenue)."""
        return None

    async def _get_down_payment_account(self, order):
        """Get the dedicated liability account that holds customer down payments until
        the final invoice nets them off.

        A customer advance is unearned revenue, so it must sit in a specific down-payment
        liability account. It resolves the `customer_down_payments` role (mapping → chart)
        and only fails — clearly, pointing at Setup → Key Accounts — if the chart has no
        such account at all.
        """
        return await get_model("Account").resolve_role(
            "customer_down_payments", company_id=order.company.id
        )

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("down_payment_percentage")
    def validate_percentage(self):
        """Ensure percentage is valid."""
        if self.invoice_type == "Down Payment (Percentage)":
            if not self.down_payment_percentage or self.down_payment_percentage <= 0:
                raise ValidationError("Down payment percentage must be greater than 0.")
            if self.down_payment_percentage > 100:
                raise ValidationError("Down payment percentage cannot exceed 100%.")

    @Model.validate("down_payment_amount")
    def validate_amount(self):
        """Ensure amount is valid."""
        if self.invoice_type == "Down Payment (Fixed)":
            if not self.down_payment_amount or self.down_payment_amount <= 0:
                raise ValidationError("Down payment amount must be greater than 0.")
