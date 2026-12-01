# SPDX-License-Identifier: Apache-2.0
"""
Carrying an order's coupon discount onto the invoice it is billed by.

`SaleOrder.get_additional_discounts()` takes the coupon off the ORDER total, and until
now nothing carried it across — an order discounted to 90 invoiced at 100, and the
customer was billed a price they had not agreed to.

It arrives as NEGATIVE LINES, the same shape down-payment netting already uses, because
a FinancialDocument has no document-level discount field: its total is its lines. A
coupon is a price reduction, so tax is charged on what the customer pays: there is one
line per set of taxes the discounted goods carry, each carrying those taxes, so the
invoice's tax falls exactly as the order's did (EN 16931: a document-level allowance
names the VAT it reduces, so a discount across several rates is split by rate).
"""

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class FinancialDocumentLinePromotions(Model):
    __inherit__ = "FinancialDocumentLine"

    # The order whose coupon this line discounts. This is what makes "how much of the
    # discount has already been billed" a QUESTION ABOUT THE LINES rather than a running
    # total on the order: a counter would still say 10 after the draft invoice carrying
    # that 10 was deleted, and every later invoice would under-discount by it. Deriving
    # it self-corrects, and it gives promotion reporting a handle on what was actually
    # billed rather than what was merely offered.
    promotion_discount_for = ManyToOne(
        "SaleOrder",
        related_name="promotion_discount_lines",
        on_delete="SET NULL",
        description="Discount For Order",
        hint="Set on the negative line that carries this order's coupon discount",
    )


class CreateInvoiceWizardPromotions(Model):
    __inherit__ = "CreateInvoiceWizard"

    async def _get_income_account(self, line, order):
        """A gift card sold is not revenue: it is money held for the customer until the card
        is spent. Its invoice line credits the gift-card liability — the account a card
        spent (here or at the register) is debited from, so the two always meet."""
        await line.fetch_related("product_variant")
        GiftCard = get_model("GiftCard")
        if await GiftCard.sells_a_card(line.product_variant):
            return await GiftCard.liability_account(order.company.id)
        return await super()._get_income_account(line, order)

    async def _apply_additional_discounts(self, order, invoice, FinancialDocumentLine):
        """Append this invoice's share of the order's coupon and promotion discounts.

        Split by TAX SET: the order stores which lines each discount came off
        (`discount_allocation`), so the goods under each combination of taxes get their
        own negative line carrying those taxes — the invoice's tax falls exactly as the
        order's did.

        Apportioned, not taken all at once: an order billed in three parts should carry
        a third of the discount on each, which is how the global discount already behaves
        (its factor rides on every line, so it splits itself). Charging it all to the
        first invoice would make that one unaccountably cheap and the last full price.

        Each share is measured against the CUMULATIVE amount billed for that tax set, so
        rounding cannot drift across a long series and the last invoice absorbs whatever
        is left — the invoices sum to the order exactly.
        """
        allocation = await order.document_discount_allocation()
        if not allocation:
            return None

        rounding = order.currency.rounding if order.currency else 0.01
        Tax = get_model("Tax")

        await order.fetch_related("lines", "lines__taxes")
        factor = order._global_discount_factor(order.subtotal)
        # The basis is measured the way the INVOICE measures it: an invoice line carries
        # the order's global discount folded into its own `discount`, so its subtotal is
        # the post-global figure. Scale the order side by the same factor.
        groups = {}  # tax ids -> {"lines": [...], "discount": total, "net": order net}
        for line in order.lines or []:
            if line.display_type != "Product":
                continue
            key = tuple(sorted(tax.id for tax in (line.taxes or [])))
            group = groups.setdefault(key, {"lines": [], "discount": 0.0, "net": 0.0})
            group["lines"].append(line.id)
            group["discount"] += allocation.get(str(line.id)) or 0.0
            group["net"] += line.subtotal * factor

        # Every product line billed against this order, across all its invoices — this
        # one included, since its lines are created and linked by now. Down-payment
        # netting and the discount lines themselves carry no sale-line link, so neither
        # pollutes the basis.
        all_line_ids = [line_id for group in groups.values() for line_id in group["lines"]]
        billed_lines = await FinancialDocumentLine.filter(
            sale_lines__id__in=all_line_ids
        ).prefetch_related("financial_document", "sale_lines").all()

        # What earlier invoices already took off, per tax set, read off the lines that
        # took it. Both levels in one call — the document is read for every one of them.
        await order.fetch_related(
            "promotion_discount_lines",
            "promotion_discount_lines__financial_document",
            "promotion_discount_lines__taxes",
        )
        already = {}
        for discount_line in (order.promotion_discount_lines or []):
            document = discount_line.financial_document
            if document and document.state != "Cancelled":
                key = tuple(sorted(tax.id for tax in (discount_line.taxes or [])))
                already[key] = already.get(key, 0.0) - discount_line.subtotal

        # Sequence after everything created so far, including down-payment netting.
        existing = await FinancialDocumentLine.filter(financial_document=invoice.id).all()
        seq = max(line.sequence for line in existing) + 10 if existing else 10

        # Against the revenue it reduces: the income account these goods were billed to,
        # so the discount nets in the same place rather than needing a role a fresh
        # install would have to configure before it could invoice.
        account = None
        for line in existing:
            if line.display_type == "Product" and line.account_id:
                account = line.account_id
                break
        if account is None:
            Account = get_model("Account")
            account = await Account.resolve_role(
                "default_income", company_id=order.company_id, required=True
            )

        description = await self._discount_line_description(order)
        for key, group in groups.items():
            if group["discount"] <= 0 or group["net"] <= 0:
                continue
            members = set(group["lines"])
            billed_net = sum(
                line.subtotal
                for line in billed_lines
                if line.financial_document
                and line.financial_document.state != "Cancelled"
                and any(sale_line.id in members for sale_line in (line.sale_lines or []))
            )
            fraction = min(billed_net / group["net"], 1.0)
            target = round_float(group["discount"] * fraction, rounding=rounding)
            amount = round_float(target - already.get(key, 0.0), rounding=rounding)
            if amount <= 0:
                continue
            taxes = await Tax.filter(id__in=list(key)).all() if key else []
            # `amount` is a NET reduction; enter the price that nets to it.
            entered = await Tax.price_for_net(taxes, amount, currency=order.currency)
            await FinancialDocumentLine.create(
                financial_document=invoice,
                description=description,
                quantity=1.0,
                unit_price=-entered,
                account=account,
                sequence=seq,
                taxes=[["set", list(key)]],
                promotion_discount_for=order.id,
                # A discount on the invoice as a whole, which an e-invoice states as a
                # document-level allowance rather than as an item.
                adjustment="Discount",
            )
            seq += 10
        return None

    async def _discount_line_description(self, order) -> str:
        """Name the offer on the invoice — "Discount" alone tells a customer querying
        their bill nothing about which one they were given."""
        await order.fetch_related("promotion")
        if order.promotion:
            return t("Discount — {offer}", offer=order.promotion.display_label or order.promotion.code)
        return t("Promotional discount")
