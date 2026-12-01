# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.logging import logger


class SaleReturn(Model):
    """A customer return / RMA raised against a confirmed sales order.

    Confirming a return issues a Credit Note (refund) for the returned lines and
    asks inventory to bring the goods back into stock. The physical restock is a
    hook (`_restock`) — base sales has no warehouse, so it is a no-op here; the
    sale_inventory bridge overrides it to create a return transfer.
    """

    _verbose_name = "Sales Return"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "sale_return_sequence",
            "date": "return_date",
        },
    }
    _name_field = "name"

    # Once confirmed (Done) or cancelled, a return has issued its credit note and
    # stock move — freeze the document. `action_confirm` sets `state` and links
    # `credit_note` via a non-elevated `self.update(...)`, so both must stay writable.
    _controlled_edits = [{
        "exclusions": ["state", "credit_note"],
        "condition": "Q(state__in=['Done','Cancelled'])",
    }]
    _track = True
    _collaborate = True
    _follow_fields = ["contact"]

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    name = Char(max_length=50, description="Reference", required=True, clone=False)
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="returns",
        description="Sales Order",
        required=True,
        on_delete="CASCADE",
        # You can only take back what went out: the order must be this customer's, and
        # far enough along to have been delivered.
        filter="Q(contact=contact) & Q(state__in=['Confirmed', 'Done'])",
    )
    # The customer and currency are the ORDER's — a return takes back what that order sold,
    # to that customer, in that currency (`compute_from_order`). Picking the customer first
    # narrows the order picker; picking the order fills these in.
    contact = ManyToOne(
        "Contact",
        related_name="sale_returns",
        description="Customer",
        on_delete="RESTRICT",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        calculate="compute_from_order",
        store=True,
        readonly=False,
    )
    # Not a compute like the two beside it: the return is numbered per company
    # (`_numbering`) BEFORE any compute runs on create, so the company has to be known
    # from the vals or the default. The form fills it from the order (`on_sale_order_change`).
    company = ManyToOne(
        "Company",
        related_name="sale_returns",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )
    # Taken from the order being returned against; the company's when there is none.
    currency = ManyToOne(
        "Currency", related_name="sale_returns", description="Currency", on_delete="RESTRICT",
        calculate="compute_from_order",
        store=True,
        readonly=False,
    )
    return_date = Date(description="Return Date", required=True, default=lambda self: company_today())
    reason = Text(description="Reason")
    state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    credit_note = ManyToOne(
        "FinancialDocument",
        related_name="sale_returns",
        description="Credit Note",
        on_delete="SET NULL",
    )
    lines = OneToMany("SaleReturnLine", related_name="sale_return", description="Return Lines", clone=True)

    # `create` is not overridden: its only job was numbering, which the model
    # now declares in `_numbering` and the engine fills.

    @Model.calculate("sale_order")
    async def compute_from_order(self):
        """The order's customer and currency — whichever was picked first, the Sales Order
        combo is filtered to the chosen customer's orders, so the two stay in sync. Without
        an order yet (a new return on the form), the customer stands and the currency is the
        company's."""
        await self.fetch_related("sale_order", "sale_order__contact", "sale_order__currency")
        for record in self:
            order = record.sale_order
            if order:
                record.contact = order.contact
                record.currency = order.currency
                continue
            record.contact = record.contact
            record.currency = record.currency or await get_company_currency(record)

    @Model.ui_effect("sale_order")
    async def on_sale_order_change(self):
        """The return is booked by the order's company (see `company`)."""
        if not self.sale_order:
            return
        await self.fetch_related("sale_order", "sale_order__company")
        if self.sale_order.company:
            self.company = self.sale_order.company

    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft returns can be confirmed.")

        # Serialize concurrent confirmations on the same order: without this, two
        # draft returns could each pass _validate_returnable (neither seeing the
        # other as counted yet) and jointly exceed the returnable cap. A row lock
        # on the order forces them through one at a time.
        await self.fetch_related("sale_order")
        if self.sale_order:
            SaleOrder = get_model("SaleOrder")
            await SaleOrder.filter(id=self.sale_order.id).select_for_update().first()

            # Guard: a posted-but-unapplied down payment (advance) has not been netted
            # by any final invoice, so the line-based credit note below cannot refund
            # it. Refunding an advance is a deliberate accounting action — block here
            # rather than silently strand the customer's prepayment. (An applied down
            # payment is already netted into the final invoice, so crediting the goods
            # lines reverses it correctly; those pass through.)
            SaleOrderDownPayment = get_model("SaleOrderDownPayment")
            dps = (
                await SaleOrderDownPayment.filter(order=self.sale_order.id, applied=False)
                .prefetch_related("invoice")
                .all()
            )
            if any(dp.invoice and dp.invoice.state == "Posted" for dp in dps):
                raise UserError(
                    "This order has a posted down payment that hasn't been applied to a "
                    "final invoice. Apply it to an invoice (or refund it) before returning "
                    "goods, so the customer's advance isn't left unrefunded."
                )

        await self.fetch_related("lines")
        product_lines = [l for l in (self.lines or []) if l.quantity > 0]
        if not product_lines:
            raise UserError("Add at least one line with a positive quantity to return.")
        await self._validate_returnable(product_lines)
        credit_note = await self._create_credit_note(product_lines)
        if credit_note:
            # Post immediately so the refund actually hits the ledger (and so a
            # later return sees this credit as posted when capping its own credit).
            await credit_note.post()
        await self._restock(product_lines)
        await self.update(state="Done", credit_note=credit_note)
        return await get_action(model="SaleReturn", record_id=self.id)

    async def _validate_returnable(self, product_lines):
        """Cap each line at what's actually returnable, across all live returns.

        A customer can't return more than was delivered or invoiced — and not more than
        that *in total* across every non-cancelled return raised on the same order line.
        The definition lives on the order line (`returnable_remaining`), so this guard and
        the wizard that pre-fills the quantities can never disagree: this return is
        excluded from the pending totals so its own lines don't count against themselves.
        Without the cap the system happily registered unlimited returns.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        for line in product_lines:
            if not line.sale_order_line:
                continue
            sol = await SaleOrderLine.filter(id=line.sale_order_line.id).first()
            if not sol:
                continue
            remaining = await sol.returnable_remaining(exclude_return_id=self.id)
            if line.quantity > remaining + 1e-6:
                label = sol.description or (sol.product_variant.name if sol.product_variant else "line")
                raise UserError(
                    t_plural(
                        "Cannot return {quantity} of '{label}'. Only {remaining} unit "
                        "is still returnable — the rest was never delivered or invoiced, "
                        "or earlier returns already took it.",
                        "Cannot return {quantity} of '{label}'. Only {remaining} units "
                        "are still returnable — the rest was never delivered or invoiced, "
                        "or earlier returns already took it.",
                        count=remaining,
                        quantity=line.quantity,
                        label=label,
                        remaining=remaining,
                    )
                )

    async def action_cancel(self):
        if self.state == "Done":
            raise UserError("Cannot cancel a completed return.")
        await self.update(state="Cancelled")

    async def action_view_credit_note(self):
        await self.fetch_related("credit_note")
        if not self.credit_note:
            raise UserError("No credit note generated yet.")
        return await get_action(model="FinancialDocument", record_id=self.credit_note.id)

    async def _create_credit_note(self, product_lines):
        """Issue a credit note for the *invoiced* portion of the returned lines.

        A refund only makes sense for value the customer was actually billed, so
        each line's credited quantity is capped at its sale line's invoiced
        quantity not already covered by an earlier credit. A line that was never
        invoiced contributes nothing: the return still nets delivered down (via
        `_restock`) and lowers future billing, but no credit is issued. If nothing
        is creditable, no credit note is created and this returns None — which is
        why the "credit notes may not apply if not yet invoiced" case is the
        default branch here, not an edge case.
        """
        creditable = []  # (return_line, qty_to_credit, sale_order_line)
        for line in product_lines:
            await line.fetch_related("sale_order_line")
            sol = line.sale_order_line
            qty = await self._line_creditable_qty(sol, line.quantity)
            if qty > 0:
                creditable.append((line, qty, sol))

        if not creditable:
            return None

        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Journal = get_model("Journal")

        await self.fetch_related("sale_order", "contact", "company", "currency")
        order = self.sale_order
        await order.fetch_related("payment_terms", "tax_rule", "user", "contact", "currency")

        journal = await Journal.resolve_default(self.company_id, "Sale")
        if not journal:
            raise UserError("No sales journal configured for this company.")

        # What the credit note corrects and why — stated on every one, since a country that
        # requires it refuses to post a credit note without them (InvoiceRegime): the posted
        # invoices the returned lines were billed on, and the return.
        invoice_numbers = []
        for _line, _qty, sol in creditable:
            await sol.fetch_related("invoice_lines", "invoice_lines__financial_document")
            for invoice_line in sol.invoice_lines or []:
                invoice = invoice_line.financial_document
                if invoice and invoice.type == "Customer Invoice" and invoice.state == "Posted":
                    invoice_numbers.append(invoice.number)

        # The credit note is a system consequence of the (already-authorized) return
        # confirmation. FinancialDocument/Line create is granted to invoicing_admin
        # only; a sales_user confirming a return isn't an invoicing admin, so mint the
        # document as a system op rather than granting sales users invoice-create.
        with elevate():
            doc_date = self.return_date or await company_today(self.company_id)
            credit_note = await FinancialDocument.create(
                type="Credit Note",
                contact=self.contact or order.contact,
                company=self.company,
                currency=self.currency or order.currency,
                journal=journal,
                date=doc_date,
                due_date=doc_date,
                payment_terms=order.payment_terms,
                tax_rule=order.tax_rule,
                reference=f"Return {self.name} ({order.name})",
                user=order.user,
                source_document=FinancialDocument.cited_invoices(invoice_numbers) or None,
                credit_reason=t("Goods returned ({reference})", reference=self.name),
            )

            seq = 10
            for line, qty, sol in creditable:
                await line.fetch_related("product_variant", "taxes")
                account = await self._income_account(line)
                tax_ids = [["link", t.id] for t in (line.taxes or [])]
                description = line.description or (line.product_variant.name if line.product_variant else "Return")
                inv_line = await FinancialDocumentLine.create(
                    financial_document=credit_note,
                    product=line.product_variant,
                    description=description,
                    quantity=qty,
                    # The unit the return was measured in — the order line's, since the
                    # creditable quantity is capped against that line's invoiced units.
                    uom=sol.uom_id if sol else None,
                    unit_price=line.unit_price,
                    # The credit reverses the sale, so it carries the sale's cost: a full
                    # return nets the margin the invoice reported back to zero.
                    cost=sol.cost if sol else 0.0,
                    discount=line.discount,
                    account=account,
                    taxes=tax_ids,
                    sequence=seq,
                )
                # Link the credit line back to the sale line so qty_invoiced nets the
                # credit (compute_qty_invoiced subtracts credit notes) — the next
                # return then sees a lower invoiced cap.
                if sol:
                    await sol.update(invoice_lines=[["link", inv_line.id]])
                seq += 10
        return credit_note

    async def _line_creditable_qty(self, sol, return_qty):
        """Quantity of `return_qty` that may be credited for sale line `sol`.

        = posted-invoiced quantity − quantity already credited by posted returns.
        Both sides count posted documents only, symmetrically: a draft invoice
        doesn't inflate the base, and a draft credit doesn't deplete it. Returns
        post their credit note on confirm (and confirmations are serialized by a
        row lock on the order), so an earlier return's credit is always posted
        before a later one caps against it — no double-refund. A line with no
        sale_order_line, or nothing invoiced, yields 0.
        """
        if not sol:
            return 0.0
        await sol.fetch_related("invoice_lines", "invoice_lines__financial_document")
        gross_invoiced = 0.0
        already_credited = 0.0
        for il in sol.invoice_lines or []:
            doc = il.financial_document
            if not doc or doc.state != "Posted":
                continue
            if doc.type in ("Credit Note", "Debit Note"):
                already_credited += il.quantity
            else:
                gross_invoiced += il.quantity
        available = max(0.0, gross_invoiced - already_credited)
        return min(return_qty, available)

    async def _income_account(self, line):
        """Income account for a credit-note line: product category → the company's
        `default_income` role (mirrors the invoice wizard)."""
        if line.product_variant:
            await line.fetch_related("product_variant__product__category")
            product = line.product_variant.product
            if product and product.category and product.category.income_account:
                return product.category.income_account

        # Raises a clear "Key Accounts" error only if the chart has no income account.
        return await get_model("Account").resolve_role(
            "default_income", company_id=self.company.id
        )

    async def _restock(self, product_lines):
        """Return goods to stock. No-op in base sales (no warehouse); overridden by
        the sale_inventory bridge to create a customer→stock return transfer."""
        logger.info(
            "SaleReturn %s confirmed; physical restock skipped (no inventory module).",
            self.name,
        )


class SaleReturnLine(Model):
    _verbose_name = "Sales Return Line"
    _name_field = "description"

    # Freeze return lines together with their parent once it is Done/Cancelled.
    # The line has no own state, so mirror the parent's via a local `parent_state`
    # and condition on that (the sync freeze evaluator can't traverse the relation).
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["parent_state"],
        "condition": "Q(parent_state__in=['Done','Cancelled'])",
    }]

    sale_return = ManyToOne(
        "SaleReturn",
        related_name="lines",
        description="Return",
        required=True,
        on_delete="CASCADE",
    )
    sale_order_line = ManyToOne(
        "SaleOrderLine",
        related_name="return_lines",
        description="Order Line",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="sale_return_lines",
        description="Product",
        on_delete="RESTRICT",
    )
    description = Char(max_length=255, description="Description")
    quantity = Float(description="Quantity", default=0.0, precision="uom__rounding", suffix_field="uom")
    discount = Float(description="Discount %", default=0.0)
    unit_price = Monetary(default=0.0, description="Unit Price", currency_field="currency")
    # Currency the line's amounts are in — the parent return's, so the price is never
    # rendered as a bare number the reader has to guess the currency of.
    currency = ManyToOne(
        "Currency",
        related_name="sale_return_lines_currency",
        description="Currency",
        related_field="sale_return__currency",
        store=False,
        on_delete="SET NULL",
    )
    taxes = ManyToMany(
        "Tax",
        through="FkSaleReturnLineTax",
        related_name="sale_return_lines",
        description="Taxes",
    )
    # Local mirror of the parent return's state so `_controlled_edits` can freeze
    # this line on a same-model field (no relation traversal in the sync evaluator).
    parent_state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        related_field="sale_return__state",
        description="Return Status",
    )
    # Unit the quantities on this record are measured in. It follows the ORDER LINE, not
    # the product: the returnable quantity is capped against what that line invoiced, so
    # a line sold by the Dozen returns dozens — labelling them with the product's base
    # unit prints the right number under the wrong name (and credits it under that name).
    uom = ManyToOne(
        "UoM",
        related_name="sale_return_lines",
        description="Unit of Measure",
        related_field="sale_order_line__uom",
        store=False,
        on_delete="SET NULL",
    )
