# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.logging import logger


class PurchaseReturn(Model):
    """A return to a vendor raised against a confirmed purchase order.

    Confirming a return issues a Debit Note (reversing the vendor bill — reduces
    what we owe) for the returned lines and asks inventory to ship the goods back.
    The physical return is a hook (`_restock`) — base purchase has no warehouse, so
    it is a no-op; the purchase_inventory bridge can override it.
    """

    _verbose_name = "Purchase Return"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "purchase_return_sequence",
            "date": "return_date",
        },
    }
    _name_field = "name"

    # Once confirmed (Done) or cancelled, a return has issued its debit note and
    # stock move — freeze the document. `action_confirm` sets `state` and links
    # `debit_note` via a non-elevated `self.update(...)`, so both must stay writable.
    _controlled_edits = [{
        "exclusions": ["state", "debit_note"],
        "condition": "Q(state__in=['Done','Cancelled'])",
    }]
    _track = True
    _collaborate = True
    _follow_fields = ["vendor"]

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    name = Char(max_length=50, description="Reference", required=True, clone=False)
    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="returns",
        description="Purchase Order",
        required=True,
        on_delete="CASCADE",
    )
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_returns",
        description="Vendor",
        on_delete="RESTRICT",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    company = ManyToOne(
        "Company",
        related_name="purchase_returns",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )
    # Taken from the order being returned against; the company's when there is none.
    currency = ManyToOne(
        "Currency", related_name="purchase_returns", description="Currency", on_delete="RESTRICT",
        default=lambda self: get_company_currency(self),
    )
    return_date = Date(description="Return Date", required=True, default=lambda self: company_today())
    reason = Text(description="Reason")
    state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        default="Draft",
        description="Status",
        clone=False,
    )
    debit_note = ManyToOne(
        "FinancialDocument",
        related_name="purchase_returns",
        description="Debit Note",
        on_delete="SET NULL",
    )
    lines = OneToMany("PurchaseReturnLine", related_name="purchase_return", description="Return Lines", clone=True)
    tax_breakdown = JSON(
        description="Tax Breakdown",
        calculate="compute_tax_breakdown",
        store=False,
        hint="Taxes grouped by component (e.g. CGST/SGST) for the return PDF.",
    )

    @Model.calculate("lines", "lines__taxes", "lines__subtotal", "lines__price_total")
    async def compute_tax_breakdown(self):
        """Component-grouped tax lines for the return document, via the shared
        Tax helper — so the printed credit shows CGST/SGST (or the tax's own name)
        exactly like invoices, instead of a single hand-computed lump."""
        Tax = get_model("Tax")
        for record in self:
            await record.fetch_related("currency")
            # Each line's net and its own rounded tax (Tax.compute_line).
            line_inputs = [
                (line.taxes, line.subtotal, line.price_total - line.subtotal)
                for line in (record.lines or [])
                if line.taxes
            ]
            record.tax_breakdown = await Tax.compute_breakdown(line_inputs, currency=record.currency)

    # `create` is not overridden: its only job was numbering, which the model
    # now declares in `_numbering` and the engine fills.

    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft returns can be confirmed.")
        await self.fetch_related("lines")
        product_lines = [l for l in (self.lines or []) if l.quantity > 0]
        if not product_lines:
            raise UserError("Add at least one line with a positive quantity to return.")
        await self._validate_returnable(product_lines)
        debit_note = await self._create_debit_note(product_lines)
        await self._restock(product_lines)
        await self.update(state="Done", debit_note=debit_note)
        return await get_action(model="PurchaseReturn", record_id=self.id)

    async def _validate_returnable(self, product_lines):
        """Cap this return at what's actually returnable to the vendor, across all live
        returns. The definition lives on the order line (`returnable_remaining`), so this
        guard and the draft that pre-fills the quantities can never disagree; this return
        is excluded from the pending totals so its own lines don't count against
        themselves."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        # Lines of THIS return are checked against the order line as a whole: with the
        # inventory bridge one order line contributes a return line per lot, and each
        # would otherwise be measured against the full remainder on its own.
        by_order_line = {}
        for line in product_lines:
            if line.purchase_order_line:
                key = line.purchase_order_line.id
                by_order_line[key] = by_order_line.get(key, 0.0) + line.quantity
        for pol_id, requested in by_order_line.items():
            pol = await PurchaseOrderLine.filter(id=pol_id).first()
            if not pol:
                continue
            remaining = await pol.returnable_remaining(exclude_return_id=self.id)
            if requested > remaining + 1e-6:
                label = pol.description or (pol.product_variant.name if pol.product_variant else "line")
                raise UserError(
                    t_plural(
                        "Cannot return {quantity} of '{label}'. Only {remaining} unit "
                        "is still returnable — the rest was never received or billed, or "
                        "earlier returns already took it back.",
                        "Cannot return {quantity} of '{label}'. Only {remaining} units "
                        "are still returnable — the rest was never received or billed, or "
                        "earlier returns already took it back.",
                        count=remaining,
                        quantity=requested,
                        label=label,
                        remaining=remaining,
                    )
                )

    async def action_cancel(self):
        if self.state == "Done":
            raise UserError("Cannot cancel a completed return.")
        await self.update(state="Cancelled")

    async def action_view_debit_note(self):
        await self.fetch_related("debit_note")
        if not self.debit_note:
            raise UserError("No debit note generated yet.")
        return await get_action(model="FinancialDocument", record_id=self.debit_note.id)

    async def _create_debit_note(self, product_lines):
        """Issue a debit note for the *billed* portion of the returned lines.

        A debit note reverses value the vendor actually billed us, so each line's
        debited quantity is capped at its order line's billed quantity not already
        covered by an earlier return-debit. A line never billed contributes
        nothing: the return still nets received down (via `_restock`), but no debit
        is raised. If nothing is debitable, no debit note is created (returns None)
        — so the un-billed return is the default branch, not an edge case.
        """
        debitable = []  # (return_line, qty_to_debit, purchase_order_line)
        for line in product_lines:
            await line.fetch_related("purchase_order_line")
            pol = line.purchase_order_line
            qty = await self._line_debitable_qty(pol, line.quantity)
            if qty > 0:
                debitable.append((line, qty, pol))

        if not debitable:
            return None

        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Journal = get_model("Journal")

        await self.fetch_related("purchase_order", "vendor", "company", "currency")
        order = self.purchase_order
        await order.fetch_related("payment_terms", "tax_rule", "vendor", "currency")

        journal = await Journal.resolve_default(self.company_id, "Purchase")
        if not journal:
            raise UserError("No purchase journal configured for this company.")

        # The debit note is a system consequence of the (already-authorized) return
        # confirmation. FinancialDocument/Line create is invoicing_admin-only; a
        # purchase_user confirming a return isn't an invoicing admin, so mint the
        # document as a system op rather than granting purchase users invoice-create.
        with elevate():
            doc_date = self.return_date or await company_today(self.company_id)
            debit_note = await FinancialDocument.create(
                type="Debit Note",
                contact=self.vendor or order.vendor,
                company=self.company,
                currency=self.currency or order.currency,
                journal=journal,
                date=doc_date,
                due_date=doc_date,
                payment_terms=order.payment_terms,
                tax_rule=order.tax_rule,
                reference=f"Return {self.name} ({order.name})",
            )

            seq = 10
            for line, qty, pol in debitable:
                await line.fetch_related("product_variant", "taxes")
                account = await self._expense_account(line)
                tax_ids = [["link", t.id] for t in (line.taxes or [])]
                description = line.description or (line.product_variant.name if line.product_variant else "Return")
                bill_line = await FinancialDocumentLine.create(
                    financial_document=debit_note,
                    product=line.product_variant,
                    description=description,
                    quantity=qty,
                    # The unit the return was measured in — the order line's, since the
                    # debitable quantity is capped against that line's billed units.
                    uom=pol.uom_id if pol else None,
                    unit_price=line.unit_price,
                    account=account,
                    taxes=tax_ids,
                    sequence=seq,
                )
                # Link the debit line back to the order line so qty_billed nets it
                # (compute_qty_billed subtracts debit notes) — the next return then
                # sees a lower billed cap.
                if pol:
                    await pol.update(bill_lines=[["link", bill_line.id]])
                seq += 10
        return debit_note

    async def _line_debitable_qty(self, pol, return_qty):
        """Quantity of `return_qty` that may be debited for order line `pol`.

        = posted-billed quantity − quantity already debited by any return (draft
        or posted). Counting draft debits as already-spent stops two in-flight
        returns from each reversing the same billed units. No order line, or
        nothing billed, yields 0.
        """
        if not pol:
            return 0.0
        await pol.fetch_related("bill_lines", "bill_lines__financial_document")
        gross_billed = 0.0
        already_debited = 0.0
        for bl in pol.bill_lines or []:
            doc = bl.financial_document
            if not doc:
                continue
            if doc.type in ("Credit Note", "Debit Note"):
                already_debited += bl.quantity
            elif doc.state == "Posted":
                gross_billed += bl.quantity
        return min(return_qty, max(0.0, gross_billed - already_debited))

    async def _expense_account(self, line):
        """Expense account for a debit-note line: product category → the company's
        `default_expense` role (mirrors the bill wizard)."""
        if line.product_variant:
            await line.fetch_related("product_variant__product__category")
            product = line.product_variant.product
            if product and product.category and product.category.expense_account:
                return product.category.expense_account

        # Raises a clear "Key Accounts" error only if the chart has no expense account.
        return await get_model("Account").resolve_role(
            "default_expense", company_id=self.company.id
        )

    async def _restock(self, product_lines):
        """Ship goods back to the vendor. No-op in base purchase (no warehouse);
        the purchase_inventory bridge can override to create a stock→vendor transfer."""
        logger.info(
            "PurchaseReturn %s confirmed; physical return skipped (no inventory module).",
            self.name,
        )


class PurchaseReturnLine(Model):
    _verbose_name = "Purchase Return Line"
    _name_field = "description"

    # Freeze return lines together with their parent once it is Done/Cancelled.
    # The line has no own state, so mirror the parent's via a local `parent_state`
    # and condition on that (the sync freeze evaluator can't traverse the relation).
    _controlled_edits = [{
        "exclusions": ["parent_state"],
        "condition": "Q(parent_state__in=['Done','Cancelled'])",
    }]

    purchase_return = ManyToOne(
        "PurchaseReturn",
        related_name="lines",
        description="Return",
        required=True,
        on_delete="CASCADE",
    )
    purchase_order_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="return_lines",
        description="Order Line",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_return_lines",
        description="Product",
        on_delete="RESTRICT",
    )
    description = Char(max_length=255, description="Description")
    quantity = Float(description="Quantity", default=0.0, precision="uom__rounding", suffix_field="uom")
    unit_price = Monetary(default=0.0, description="Unit Price", currency_field="currency")
    # Currency the line's amounts are in — the parent return's, so the price is never
    # rendered as a bare number the reader has to guess the currency of.
    currency = ManyToOne(
        "Currency",
        related_name="purchase_return_lines_currency",
        description="Currency",
        related_field="purchase_return__currency",
        store=False,
        on_delete="SET NULL",
    )
    taxes = ManyToMany(
        "Tax",
        through="FkPurchaseReturnLineTax",
        related_name="purchase_return_lines",
        description="Taxes",
    )
    # Net and total from the tax engine, like every other document line — the return
    # PDF and its tax breakdown print these rather than redoing the tax arithmetic.
    subtotal = Monetary(
        calculate="compute_amounts", store=True, currency_field="currency", description="Subtotal"
    )
    price_total = Monetary(
        calculate="compute_amounts", store=True, currency_field="currency", description="Total"
    )
    # Local mirror of the parent return's state so `_controlled_edits` can freeze
    # this line on a same-model field (no relation traversal in the sync evaluator).
    parent_state = Selection(
        choices=["Draft", "Done", "Cancelled"],
        related_field="purchase_return__state",
        description="Return Status",
    )
    # Unit the quantities on this record are measured in. It follows the ORDER LINE, not
    # the product: the returnable quantity is capped against what that line billed, so a
    # line bought by the Box returns boxes — labelling them with the product's base unit
    # prints the right number under the wrong name (and debits it under that name).
    uom = ManyToOne(
        "UoM",
        related_name="purchase_return_lines",
        description="Unit of Measure",
        related_field="purchase_order_line__uom",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "unit_price", "taxes", "currency")
    async def compute_amounts(self):
        Tax = get_model("Tax")
        for record in self:
            amounts = await Tax.compute_line(
                record.taxes, record.quantity, record.unit_price, currency=record.currency
            )
            record.subtotal = amounts["subtotal"]
            record.price_total = amounts["total"]
