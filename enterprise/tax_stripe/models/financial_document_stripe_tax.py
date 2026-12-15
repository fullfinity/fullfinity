# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Stripe Tax on customer invoices and the credit notes that correct them.

- **Posting an invoice** asks Stripe for its tax first and puts Stripe's answer on the
  lines, one tax per jurisdiction — so what is posted, printed and booked is what Stripe
  worked out. A calculation that fails stops the posting: there is no tax to charge
  without it.
- **After posting**, the invoice is recorded at Stripe as a tax transaction, so it is in
  the sales Stripe reports for filing. That never stops the posting: if Stripe cannot be
  reached the document says so (Stripe Tax: Failed) and the daily sync sends it again.
- **A credit note** reverses what Stripe recorded for the invoice it cites, line by line
  (its lines carry the Stripe line they credit, copied when it was raised from the
  invoice) — or, for lines added by hand, as an amount spread over the invoice.
- **Cancelling** a recorded invoice reverses it at Stripe in full; posting it again records
  it afresh under a new reference.
"""
from fullfinity.engine.base import *

from ._stripe_tax_api import StripeTaxError, to_major, to_minor
from ._stripe_tax_lines import (
    apply_line_taxes,
    line_price,
    product_tax_code,
    stripe_tax_address,
    stripe_tax_items,
    whole_quantity,
)

_STRIPE_TAX_TYPES = ("Customer Invoice", "Credit Note")


class FinancialDocumentStripeTax(Model):
    __inherit__ = "FinancialDocument"

    stripe_tax_state = Selection(
        choices=["Not Reported", "Reported", "Reversed", "Failed"],
        default="Not Reported",
        max_length=20,
        clone=False,
        readonly=True,
        description="Stripe Tax",
        hint="Whether Stripe holds this document as a sale (or a refund) in its tax reports.",
    )
    stripe_tax_calculation = Char(max_length=64, clone=False, readonly=True,
                                  description="Stripe Tax Calculation")
    stripe_tax_transaction = Char(max_length=64, clone=False, readonly=True,
                                  description="Stripe Tax Transaction")
    stripe_tax_reference = Char(max_length=128, clone=False, readonly=True,
                                description="Stripe Tax Reference")
    stripe_tax_reports = Integer(default=0, clone=False, readonly=True,
                                 description="Times Reported to Stripe")
    stripe_tax_amount = Monetary(
        currency_field="currency", nullable=True, clone=False, readonly=True,
        description="Tax Stripe Calculated",
        hint="Stripe's own total for this document's tax, from its last calculation.",
    )
    stripe_tax_message = Text(clone=False, readonly=True, description="Stripe Tax Message")
    stripe_tax_applies = Boolean(calculate="calc_stripe_tax_applies", store=False,
                                 description="Stripe Tax Applies")

    @Model.calculate("type", "company")
    async def calc_stripe_tax_applies(self):
        Integration = get_model("Integration")
        enabled = {}
        for company_id in {record.company_id for record in self if record.company_id}:
            enabled[company_id] = bool(await Integration.stripe_tax_for(company_id))
        for record in self:
            record.stripe_tax_applies = record.type in _STRIPE_TAX_TYPES and enabled.get(record.company_id, False)

    # ---------------------------------------------------------------- calculating

    async def _stripe_tax_integration(self):
        if self.type not in _STRIPE_TAX_TYPES or not self.company_id:
            return None
        return await get_model("Integration").stripe_tax_for(self.company_id)

    async def action_stripe_calculate_tax(self):
        """Calculate Tax: ask Stripe for this draft's tax now, and put it on the lines."""
        if self.state != "Draft":
            raise UserError(t("Tax can be recalculated only on a draft."))
        integration = await self._stripe_tax_integration()
        if integration is None:
            raise UserError(t("Stripe Tax is not switched on for this company."))
        with as_company(self.company_id):
            await self._stripe_tax_apply(integration)
        return {"type": "notify", "color": "green", "message": t("Tax calculated by Stripe.")}

    async def _stripe_tax_address(self):
        """Where the supply is taxed: the delivery address, else the invoice address, else
        the customer. Stripe needs a country and, in the US, a ZIP code."""
        await self.fetch_related("delivery_address", "invoice_address", "contact")
        contact = self.delivery_address or self.invoice_address or self.contact
        return await stripe_tax_address(contact)

    async def _stripe_tax_apply(self, integration):
        """Calculate this document's tax with Stripe and set it on the lines."""
        await self.fetch_related("lines", "lines__product", "lines__product__product",
                                 "lines__product__product__stripe_tax_code", "currency", "contact")
        lines = [line for line in self.lines if line.display_type == "Product"]
        priced = {line.id: line_price(line, self.currency) for line in lines}
        sent, discounts = stripe_tax_items(lines, priced, self.currency)
        if not sent:
            await self._stripe_tax_store_calculation(None, 0.0)
            return
        items = [
            {
                "reference": str(line.id),
                "amount": amount,
                "quantity": whole_quantity(line.quantity),
                "tax_code": product_tax_code(line.product.product if line.product else None),
            }
            for line, amount in sent
        ]
        result = await integration.stripe_tax_calculate(
            self.currency.name, await self._stripe_tax_address(), items,
            exempt=bool(self.contact and self.contact.stripe_tax_exempt),
        )
        Tax = get_model("Tax")
        taxes_by_line = {}
        for line, amount in sent:
            answer = result["lines"].get(str(line.id)) or {"breakdown": []}
            taxes = []
            for entry in answer["breakdown"]:
                if not entry["amount"]:
                    continue
                taxes.append(await Tax.stripe_jurisdiction_tax(self.company_id, entry, amount))
            taxes_by_line[line.id] = taxes
        await apply_line_taxes(lines, taxes_by_line, discounts)
        await self._stripe_tax_store_calculation(result["id"], result["tax"])

    async def _stripe_tax_store_calculation(self, calculation_id, tax):
        with elevate():
            await self.update(stripe_tax_calculation=calculation_id, stripe_tax_amount=tax)

    # ---------------------------------------------------------------- posting

    async def post(self):
        integration = await self._stripe_tax_integration()
        if integration is not None and self.type == "Customer Invoice" and self.state == "Draft":
            with as_company(self.company_id):
                await self._stripe_tax_apply(integration)
        result = await super().post()
        if integration is not None and self.state == "Posted":
            with as_company(self.company_id):
                await self._stripe_tax_report(integration)
        return result

    async def _stripe_tax_report(self, integration):
        """Send this posted document to Stripe. Never raises: a failure is recorded on the
        document and sent again by the daily sync."""
        try:
            async with savepoint():
                if self.type == "Customer Invoice":
                    await self._stripe_tax_record_invoice(integration)
                else:
                    await self._stripe_tax_record_credit(integration)
        except StripeTaxError as error:
            with elevate():
                await self.update(stripe_tax_state="Failed", stripe_tax_message=str(error))

    async def _stripe_tax_next_reference(self) -> str:
        """Unique across every transaction Stripe holds for the account.

        Numbers are unique only within a company, and one Stripe account can serve several
        companies — two companies' INV-00001 would collide and the second report fail — so
        the reference names the company too. Nor are a number and a company name unique across
        DATABASES: two of one name share them (a restored copy, a second install on the same
        Stripe account, every throwaway hub the cloud journey makes), and Stripe refused the
        second as a reused key — the invoice went out with no tax. So it also carries the
        document's creation time to the microsecond, which never changes for this document. An
        invoice posted again after a cancellation needs its own, so a later report adds its
        count."""
        from fullfinity.engine.base import epoch_seconds

        await self.fetch_related("company")
        made = self.created_date
        stamp = f"{epoch_seconds(made)}{made.microsecond:06d}" if made else "0"
        base = f"{self.number} · {self.company.name}"[:450] + f" · {stamp}"
        count = self.stripe_tax_reports + 1
        return base if count == 1 else f"{base} #{count}"

    async def _stripe_tax_record_invoice(self, integration):
        if not self.stripe_tax_calculation:
            await self._stripe_tax_apply(integration)
        if not self.stripe_tax_calculation:
            with elevate():
                await self.update(stripe_tax_message=t("Nothing to report: the invoice has no "
                                                       "amounts Stripe taxes."))
            return
        reference = await self._stripe_tax_next_reference()
        transaction, items = await integration.stripe_tax_record(self.stripe_tax_calculation, reference)
        await self.fetch_related("lines", "currency")
        with elevate():
            for line in self.lines:
                item = items.get(str(line.id))
                if item is not None:
                    await line.update(
                        stripe_tax_line_item=item["id"],
                        stripe_tax_line_tax=to_major(item.get("amount_tax"), self.currency.name),
                    )
            await self.update(
                stripe_tax_state="Reported", stripe_tax_transaction=transaction,
                stripe_tax_reference=reference, stripe_tax_reports=self.stripe_tax_reports + 1,
                stripe_tax_message=None,
            )

    async def _stripe_tax_record_credit(self, integration):
        """Reverse, at Stripe, what this credit note refunds of the invoices it cites."""
        await self.fetch_related("lines", "lines__reversed_line", "currency")
        currency = self.currency.name
        lines = [line for line in self.lines if line.display_type == "Product" and line.subtotal]
        Line = get_model("FinancialDocumentLine")

        def sold_as(line):
            # The Stripe line this credit line refunds: its own (copied when the credit note was
            # raised from the invoice), else that of the invoice line it reverses — a
            # subscription's proration credit names the line it gives back (#416).
            if line.stripe_tax_line_item:
                return line.stripe_tax_line_item
            return line.reversed_line.stripe_tax_line_item if line.reversed_line else None

        linked = [line for line in lines if sold_as(line)]
        originals = {}
        if linked:
            for source in await Line.filter(
                stripe_tax_line_item__in=[sold_as(line) for line in linked],
                financial_document__type="Customer Invoice",
                financial_document__stripe_tax_state="Reported",
            ).prefetch_related("financial_document").all():
                originals[source.stripe_tax_line_item] = source.financial_document
        unlinked = [line for line in lines if sold_as(line) not in originals]
        cited = await self._stripe_tax_cited_invoices()

        reversals = []  # (invoice, line_items or None, flat_amount or None)
        if unlinked:
            if len(cited) != 1 or linked:
                return await self._stripe_tax_not_reported(t(
                    "Stripe was not told about this credit note: some of its lines were not "
                    "raised from a reported invoice, so Stripe cannot tell which sale they "
                    "refund. Raise it from the invoice instead."))
            flat = -to_minor(abs(self.total_amount), currency)
            reversals.append((cited[0], None, flat))
        else:
            by_invoice = {}
            for line in linked:
                invoice = originals[sold_as(line)]
                tax = abs(line.total - line.subtotal)
                recorded = line.stripe_tax_line_tax
                if recorded is None and line.reversed_line is not None:
                    recorded = line.reversed_line.stripe_tax_line_tax
                if recorded is not None:
                    tax = min(tax, abs(recorded))
                by_invoice.setdefault(invoice.id, (invoice, []))[1].append({
                    "original_line_item": sold_as(line),
                    "reference": str(line.id),
                    "amount": -to_minor(abs(line.subtotal), currency),
                    "amount_tax": -to_minor(tax, currency),
                })
            reversals = [(invoice, items, None) for invoice, items in by_invoice.values()]
        if not reversals:
            return await self._stripe_tax_not_reported(t(
                "Stripe was not told about this credit note: the invoice it corrects was not "
                "recorded at Stripe, so there is no sale there to reverse."))

        base = await self._stripe_tax_next_reference()
        done = []
        for index, (invoice, items, flat) in enumerate(reversals):
            reference = base if len(reversals) == 1 else f"{base}/{index + 1}"
            done.append(await integration.stripe_tax_reverse(
                invoice.stripe_tax_transaction, reference, line_items=items, flat_amount=flat,
            ))
        with elevate():
            await self.update(
                stripe_tax_state="Reported", stripe_tax_transaction=", ".join(done)[:64],
                stripe_tax_reference=base, stripe_tax_reports=self.stripe_tax_reports + 1,
                stripe_tax_message=None,
            )

    async def _stripe_tax_cited_invoices(self):
        numbers = [n.strip() for n in (self.source_document or "").split(",") if n.strip()]
        if not numbers:
            return []
        FinancialDocument = get_model("FinancialDocument")
        return list(await FinancialDocument.filter(
            number__in=numbers, type="Customer Invoice", company=self.company_id,
            stripe_tax_state="Reported",
        ).all())

    async def _stripe_tax_not_reported(self, message):
        with elevate():
            await self.update(stripe_tax_state="Not Reported", stripe_tax_message=message)

    # ---------------------------------------------------------------- undoing

    async def cancel(self):
        """A recorded sale that is cancelled is reversed at Stripe in full, before the books
        drop it — so the filing reports never hold a sale the ledger does not."""
        integration = None
        if self.stripe_tax_state == "Reported":
            integration = await self._stripe_tax_integration()
        if integration is not None:
            with as_company(self.company_id):
                if self.type == "Customer Invoice":
                    await integration.stripe_tax_reverse(
                        self.stripe_tax_transaction, f"{self.stripe_tax_reference} (void)")
                else:
                    await self._stripe_tax_reinstate(integration)
            with elevate():
                await self.update(stripe_tax_state="Reversed", stripe_tax_calculation=None)
        return await super().cancel()

    async def _stripe_tax_reinstate(self, integration):
        """A refund that is cancelled did not happen: the sale it reversed stands again.
        Stripe cannot undo a reversal, so the credited lines are recorded as a new sale."""
        await self.fetch_related("lines", "lines__product", "lines__product__product",
                                 "lines__product__product__stripe_tax_code", "currency", "contact")
        lines = [line for line in self.lines if line.display_type == "Product" and line.subtotal]
        items = [
            {"reference": str(line.id), "amount": abs(line.subtotal),
             "quantity": whole_quantity(line.quantity),
             "tax_code": product_tax_code(line.product.product if line.product else None)}
            for line in lines
        ]
        if not items:
            return
        result = await integration.stripe_tax_calculate(
            self.currency.name, await self._stripe_tax_address(), items,
            exempt=bool(self.contact and self.contact.stripe_tax_exempt),
        )
        await integration.stripe_tax_record(result["id"], f"{self.stripe_tax_reference} (void)")

    async def stripe_tax_retry_reports(cls, integration) -> int:
        """Send again every posted document whose report did not reach Stripe."""
        documents = await cls.filter(
            stripe_tax_state="Failed", state="Posted", type__in=list(_STRIPE_TAX_TYPES),
        ).all()
        sent = 0
        for document in documents:
            await document._stripe_tax_report(integration)
            if document.stripe_tax_state == "Reported":
                sent += 1
        return sent


class FinancialDocumentLineStripeTax(Model):
    __inherit__ = "FinancialDocumentLine"

    # Copied when a credit note is raised from the invoice (lines are cloned), which is what
    # lets the credit note reverse exactly the Stripe lines it refunds.
    stripe_tax_line_item = Char(max_length=64, readonly=True, index=True,
                                description="Stripe Tax Line")
    stripe_tax_line_tax = Monetary(
        currency_field="currency", nullable=True, readonly=True,
        description="Tax Stripe Recorded",
        hint="The tax Stripe recorded on this line — the most a refund of it can reverse.",
    )
