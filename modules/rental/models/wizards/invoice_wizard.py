# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.jinja_filters import format_localized


class RentalInvoiceWizard(Model):
    """Invoice a rental: the rental charges plus any damage charges and accrued
    late fees not yet billed. Sections/Notes are carried through when the product
    line under them is invoiced, mirroring the sales invoice."""

    _verbose_name = "Create Invoice"
    _transient = True

    order = ManyToOne(
        "RentalOrder", related_name="invoice_wizards", required=True, description="Rental Order", on_delete="CASCADE"
    )
    invoice_date = Date(description="Invoice Date", default=lambda self: company_today())
    include_damage = Boolean(default=True, description="Bill Damage Charges")
    include_late_fees = Boolean(default=True, description="Bill Late Fees")
    currency = ManyToOne(
        "Currency",
        related_name="rental_invoice_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    async def action_create_invoice(self):
        await self.fetch_related(
            "order",
            "order__lines",
            "order__contact",
            "order__company",
            "order__currency",
            "order__invoice_address",
            "order__user",
        )
        if not self.order:
            raise UserError("No rental order specified.")
        # Re-read as a record of its own: reached through the wizard's relation, the order
        # is a relation target and carries no calculated fields — the invoice line reads
        # its `duration_display`, which raised "was not hydrated" for everyone.
        order = await get_model("RentalOrder").filter(id=self.order.id).first()
        if order.state not in ("Confirmed", "Picked Up", "Returned"):
            raise UserError("Only confirmed rentals can be invoiced.")
        if order.invoice_status == "Fully Invoiced":
            raise UserError("This rental is already fully invoiced.")

        if order.is_periodic:
            return await self._bill_periods(order)

        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # A rental agent isn't an invoicing user; the invoice is a trusted
        # consequence of an authorised action, so mint it elevated.
        with elevate():
            invoice = await self._create_invoice(order, FinancialDocument, FinancialDocumentLine)

        if not invoice:
            raise UserError("Nothing to invoice on this rental.")
        return await open_created("FinancialDocument", invoice.id,
                                  t("Draft invoice created for {order}.", order=order.name))

    async def _bill_periods(self, order):
        """A rental billed by the period invoices what its periods are owed so far — the ones
        that have run (or started, in advance), trued up against what they were charged."""
        invoice, credit = await order._bill_periods(
            invoice_date=self.invoice_date, include_damage=self.include_damage
        )
        if not invoice and not credit:
            if order.next_billing_date:
                raise UserError(t(
                    "Nothing is due on this rental yet. Its next invoice is due on {date}.",
                    date=format_localized(order.next_billing_date.date(), "%d %b %Y"),
                ))
            raise UserError("Nothing to invoice on this rental.")
        if invoice and credit:
            return {"type": "close", "reload": True, "notify": t(
                "Draft invoice and credit note created for {order}.", order=order.name)}
        doc = invoice or credit
        message = (t("Draft invoice created for {order}.", order=order.name) if invoice
                   else t("Draft credit note created for {order}.", order=order.name))
        return await open_created("FinancialDocument", doc.id, message)

    async def _create_invoice(self, order, FinancialDocument, FinancialDocumentLine):

        Journal = get_model("Journal")
        journal = await Journal.resolve_default(order.company_id, "Sale")
        if not journal:
            raise UserError("No sales journal configured for this company.")

        # The due date follows the payment terms on the invoice itself
        # (FinancialDocument.compute_due_date).
        invoice_date = self.invoice_date or await company_today(order.company_id)

        order_lines = list(order.lines or [])

        # Which product lines have something to invoice.
        invoiceable = set()
        for i, line in enumerate(order_lines):
            if line.display_type != "Product":
                continue
            qty = line.quantity - line.qty_invoiced
            has_damage = self.include_damage and (line.damage_charge) > 0 and not line.damage_invoiced
            if qty > 0 or has_damage:
                invoiceable.add(i)

        late_due = 0.0
        if self.include_late_fees:
            late_due = order.late_fee_amount - order.late_fee_invoiced
            late_due = max(0.0, late_due)

        if not invoiceable and late_due <= 0:
            return None

        # The rental window IS the supply period the invoice states: the actual one once the
        # goods went out and came back, else the one booked.
        start = order.picked_up_at or order.rental_start
        end = order.returned_at or order.rental_end
        supply_start = start.date() if start else None
        supply_end = end.date() if (end and supply_start and end.date() > supply_start) else None

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=order.contact,
            invoice_address=order.invoice_address,
            delivery_address=order.delivery_address,
            company=order.company,
            currency=order.currency,
            journal=journal,
            date=invoice_date,
            supply_date=supply_start,
            supply_end_date=supply_end,
            payment_terms=order.payment_terms,
            tax_rule=order.tax_rule,
            reference=order.name,
            user=order.user,
        )

        # Include a Section if any product line beneath it is invoiced.
        include = set(invoiceable)
        current_section = None
        section_has = False
        pending_notes = []
        for i, line in enumerate(order_lines):
            if line.display_type == "Section":
                current_section = i
                section_has = False
                pending_notes = []
            elif line.display_type == "Note":
                if section_has:
                    include.add(i)
                else:
                    pending_notes.append(i)
            elif line.display_type == "Product" and i in invoiceable:
                section_has = True
                if current_section is not None:
                    include.add(current_section)
                include.update(pending_notes)
                pending_notes = []

        seq = 10
        created = 0
        for i, line in enumerate(order_lines):
            if i not in include:
                continue
            if line.display_type in ("Section", "Note"):
                await FinancialDocumentLine.create(
                    financial_document=invoice, display_type=line.display_type, description=line.description, sequence=seq
                )
                seq += 10
                continue

            account = await order._rental_income_account(line)
            await line.fetch_related("taxes")
            tax_ids = [["link", t.id] for t in (line.taxes or [])]

            # Rental charge line.
            qty_to_invoice = line.quantity - line.qty_invoiced
            if qty_to_invoice > 0:
                inv_line = await FinancialDocumentLine.create(
                    financial_document=invoice,
                    product=line.product_variant,
                    description=f"{line.description} ({order.duration_display or 'rental'})",
                    quantity=qty_to_invoice,
                    uom=line.uom_id,
                    unit_price=line.unit_price,
                    # The order's subtotal is net of the line's discount, so the invoice is too.
                    discount=line.discount,
                    account=account,
                    taxes=tax_ids,
                    sequence=seq,
                )
                await line.update(invoice_lines=[["link", inv_line.id]])
                created += 1
                seq += 10

            # Damage charge line (taxed with the line's taxes).
            if self.include_damage and (line.damage_charge) > 0 and not line.damage_invoiced:
                await order._damage_invoice_line(invoice, line, sequence=seq)
                created += 1
                seq += 10

        # Late fees — an order-level penalty, untaxed, to the income account.
        if late_due > 0:
            account = await get_model("Account").resolve_role("default_income", company_id=order.company_id)
            await FinancialDocumentLine.create(
                financial_document=invoice,
                description=t("Late return fees — {name}", name=order.name),
                quantity=1,
                unit_price=late_due,
                account=account,
                sequence=seq,
            )
            await order.update(late_fee_invoiced=order.late_fee_invoiced + late_due)
            created += 1
            seq += 10

        if created == 0:
            await invoice.delete()
            return None
        return invoice
