# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.utils import compare
from datetime import date, timedelta


def _as_date(value):
    """A Date field read off a transient record can still be its ISO string."""
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return value


class PurchaseAgreement(Model):
    """A blanket purchase agreement with a vendor.

    Fixes products, a committed quantity of each and a unit price for a validity period.
    Purchase orders then CALL OFF against it: each order draws down what is left, at the
    agreed price, until the quantity is used up or the agreement expires. The agreement is
    a price source for every purchase order raised to that vendor while it runs — picked
    by hand, raised by replenishment, a dropship or a requisition — not only for the orders
    created from its own button.
    """

    _verbose_name = "Purchase Agreement"
    _track = True
    _order_by = ["date_start DESC", "id DESC"]
    _collaborate = True
    _follow_fields = ["vendor"]

    # A confirmed agreement is a contract orders are drawn against: its items, quantities
    # and prices hold still. Revising one goes through Reset to Draft — which also stops it
    # pricing new orders until it is confirmed again — rather than by editing it in place.
    # Its end date and terms stay open (extending a running agreement is routine).
    _controlled_edits = [{
        "exclusions": ["state", "date_end", "notes"],
        "condition": "Q(state__in=['Confirmed', 'Closed'])",
    }]

    name = Char(max_length=100, required=True, description="Reference")
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_agreements",
        required=True,
        description="Vendor",
        on_delete="RESTRICT",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    state = Selection(
        choices=["Draft", "Confirmed", "Closed"],
        default="Draft",
        description="Status",
    )
    date_start = Date(description="Valid From", default=lambda self: company_today())
    date_end = Date(
        description="Valid To",
        hint="The agreement closes itself the day after. Leave blank for an agreement that runs "
        "until its quantities are used up or it is closed by hand.",
    )
    company = ManyToOne(
        "Company",
        related_name="purchase_agreements",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_agreements",
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self._default_currency(),
        hint="The currency the agreed prices are quoted in. Orders in another currency convert "
        "them at the order date's rate.",
    )
    lines = OneToMany(
        "PurchaseAgreementLine",
        related_name="agreement",
        description="Agreed Items",
        clone=True,
    )
    notes = Text(description="Terms")

    order_count = Integer(
        default=0,
        description="Orders",
        aggregate=Count("orders"),
        store=False,
    )

    async def _default_currency(self):
        company = await get_user_company(self)
        if not company:
            return None
        await company.fetch_related("currency")
        return company.currency

    async def price_currency(self):
        """The currency the agreed prices are held in — the company's when none is set."""
        await self.fetch_related("currency", "company", "company__currency")
        if self.currency:
            return self.currency
        return self.company.currency if self.company else None

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    @Model.validate("date_start", "date_end")
    def validate_dates(self):
        start, end = _as_date(self.date_start), _as_date(self.date_end)
        if start and end and end < start:
            raise ValidationError(t("An agreement cannot end before it starts."))

    async def update(cls, records, **vals):
        """The vendor is who the orders already raised were placed with.

        Re-pointing an agreement that has orders against it would leave those orders drawn
        from a contract with somebody else — the history would say vendor B committed to
        prices vendor A quoted.
        """
        if "vendor" in vals:
            new_vendor = vals["vendor"]
            new_vendor_id = new_vendor if isinstance(new_vendor, int) or new_vendor is None else new_vendor.id
            for record in records:
                if record.vendor_id != new_vendor_id and await get_model("PurchaseOrder").filter(
                    agreement=record.id
                ).count():
                    raise UserError(
                        t(
                            "Orders have already been raised against {agreement}, so its "
                            "vendor cannot change. Close it and start a new agreement instead.",
                            agreement=record.name,
                        )
                    )
        return await super().update(records, **vals)

    def is_running(self, on_date) -> bool:
        """Confirmed and inside its validity period on `on_date` — a day the caller names (the
        order's date, or `company_today()`), since "today" depends on whose day it is."""
        start, end = _as_date(self.date_start), _as_date(self.date_end)
        return (
            self.state == "Confirmed"
            and (not start or start <= on_date)
            and (not end or end >= on_date)
        )

    async def action_confirm(self):
        if self.state != "Draft":
            raise UserError("Only draft agreements can be confirmed.")
        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Add the agreed items before confirming the agreement.")
        await self.update(state="Confirmed")

    async def action_close(self):
        if self.state != "Confirmed":
            raise UserError("Only a confirmed agreement can be closed.")
        await self.update(state="Closed")

    async def action_reset_to_draft(self):
        """Reopen the agreement for revision. While it is a draft it prices no new orders
        and no RFQ drawn against it can be confirmed; confirming it again resumes both."""
        if self.state == "Draft":
            raise UserError("This agreement is already a draft.")
        await self.update(state="Draft")

    async def close_expired(cls):
        """Scheduled: close every confirmed agreement whose Valid To has passed.

        Expiry already stops an agreement pricing new orders (`find_applicable` reads the
        dates), so this is what makes the status say so — a list of "Confirmed" agreements
        that quietly stopped applying months ago is a list nobody can trust.
        """
        # An agreement ends when ITS company's last valid day is over.
        expired = await cls.filter(Q(state="Confirmed") & Q(date_end__lt=D("today"))).all()
        if expired:
            await cls.update(list(expired), state="Closed")
        return len(expired)

    # =========================================================================
    # ORDERS
    # =========================================================================

    async def action_view_orders(self):
        """View the purchase orders raised against this agreement."""
        PurchaseOrder = get_model("PurchaseOrder")
        orders = await PurchaseOrder.filter(agreement=self.id).all()

        if not orders:
            raise UserError("No purchase orders have been raised from this agreement yet.")

        if len(orders) == 1:
            return await get_action(model="PurchaseOrder", record_id=orders[0].id)

        return await get_action(
            identifier="purchase_order_action",
            global_filter=f"Q(agreement={self.id})",
        )

    async def action_create_order(self):
        """Call off: an RFQ for everything still to be ordered, at the agreed prices.

        Every line comes across with its REMAINING quantity, not the agreed one — the
        agreement is drawn down, and a second call-off asking for the full amount again is
        how a 100-unit deal used to buy 300. The buyer trims the RFQ to what this delivery
        needs; confirming it checks nothing exceeds what is left.
        """
        if self.state != "Confirmed":
            raise UserError("Confirm the agreement before creating orders from it.")
        today = await company_today(self.company_id)
        start, end = _as_date(self.date_start), _as_date(self.date_end)
        if start and start > today:
            raise UserError(
                t("This agreement only starts on {date}.", date=readable_date(start))
            )
        if end and end < today:
            raise UserError(
                t("This agreement expired on {date}. Close it, or extend its Valid To date.",
                  date=readable_date(end))
            )

        await self.fetch_related("lines", "lines__product_variant", "lines__product_variant__uom")
        remaining = await remaining_quantities(self.lines or [])
        open_lines = [
            line for line in (self.lines or [])
            if compare(remaining[line.id], 0.0, rounding=_rounding(line)) > 0
        ]
        if not open_lines:
            raise UserError(
                "Everything on this agreement has already been ordered. Increase the agreed "
                "quantities, or close the agreement."
            )

        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        order = await PurchaseOrder.create(
            vendor=self.vendor_id,
            company=self.company_id,
            currency=(await self.price_currency()),
            agreement=self.id,
            origin=self.name,
        )
        order = order[0]
        for line in open_lines:
            variant = line.product_variant
            terms = await PurchaseOrderLine.agreement_terms(order, variant, agreement_line=line)
            await PurchaseOrderLine.create(
                order=order,
                display_type="Product",
                product_variant=variant,
                description=await PurchaseOrderLine.compose_description(variant),
                quantity=remaining[line.id],
                uom=terms["uom"],
                unit_price=terms["unit_price"],
                agreement_line=line,
            )

        return await get_action(model="PurchaseOrder", record_id=order.id)


def _rounding(agreement_line):
    variant = agreement_line.product_variant
    uom = variant.uom if variant else None
    return (uom.rounding if uom else None) or 0.0001


async def _ordered_quantities(lines):
    """`{agreement_line_id: quantity ordered}`, each in that agreement line's own unit.

    One query for the whole page. Every purchase line drawn against an agreement line counts
    unless its order was cancelled — an RFQ not yet confirmed counts too, because it is a
    claim on the same quantity: two open call-offs for the last 40 units must not both
    look orderable. A line ordered in another unit (boxes against an agreement in units)
    is converted into the agreement line's unit before it is added up.
    """
    ids = [line.id for line in lines if line.id]
    if not ids:
        return {}
    PurchaseOrderLine = get_model("PurchaseOrderLine")
    drawn = await PurchaseOrderLine.filter(agreement_line__in=ids).prefetch_related("uom").all()
    if not drawn:
        return {}
    # Cancelled orders asked of the ORDER itself rather than through a join from the lines:
    # a query settles only its own model's buffered writes, so `order__state` would still
    # see an order cancelled earlier in this same transaction as open.
    cancelled = {
        o.id for o in await get_model("PurchaseOrder").filter(
            Q(id__in=list({line.order_id for line in drawn})) & Q(state="Cancelled")
        ).all()
    }
    drawn = [line for line in drawn if line.order_id not in cancelled]
    # The unit each agreement line counts in, for the whole page in one query. `lines` may
    # be a plain list (update/delete hand one over), so it is not fetched through.
    variant_of = {line.id: line.product_variant_id for line in lines if line.id}
    variants = await (
        get_model("ProductVariant")
        .filter(id__in=list({v for v in variant_of.values() if v}))
        .prefetch_related("uom")
        .all()
    )
    uom_by_variant = {v.id: v.uom for v in variants}
    unit_of = {line_id: uom_by_variant.get(vid) for line_id, vid in variant_of.items()}

    totals = {}
    for po_line in drawn:
        target = unit_of.get(po_line.agreement_line_id)
        qty = po_line.quantity
        if po_line.uom and target and po_line.uom.id != target.id:
            qty = await po_line.uom.convert(qty, target, round_result=False)
        totals[po_line.agreement_line_id] = totals.get(po_line.agreement_line_id, 0.0) + qty
    return totals


async def remaining_quantities(lines):
    """`{agreement_line_id: quantity still to order}` — what `qty_remaining` shows.

    For code holding fetched lines: an unstored calculated field is not loaded by a fetch,
    so it is read through the same helper the field computes from rather than a second
    hand-written subtraction.
    """
    ordered = await _ordered_quantities(lines)
    return {line.id: _remaining(line, ordered) for line in lines}


def _remaining(line, ordered):
    return max(line.quantity - ordered.get(line.id, 0.0), 0.0)


class PurchaseAgreementLine(Model):
    """An agreed product, committed quantity and price on a purchase agreement."""

    _verbose_name = "Agreement Line"
    _name_field = "product_variant"
    _order_by = ["sequence ASC", "id ASC"]

    # Frozen with the agreement (see PurchaseAgreement._controlled_edits). Conditioned on a
    # same-model mirror of the agreement's state, which the freeze evaluator can read.
    _controlled_edits = [{"exclusions": [], "condition": "Q(agreement_state__in=['Confirmed', 'Closed'])"}]

    agreement = ManyToOne(
        "PurchaseAgreement",
        related_name="lines",
        required=True,
        description="Agreement",
        on_delete="CASCADE",
    )
    agreement_state = Selection(
        choices=["Draft", "Confirmed", "Closed"],
        description="Agreement Status",
        related_field="agreement__state",
    )
    sequence = Integer(default=10, description="Sequence")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_agreement_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        filter="Q(purchase_allowed=True)",
    )
    quantity = Float(default=1.0, description="Agreed Quantity", precision="uom__rounding", suffix_field="uom")
    unit_price = Monetary(
        default=0.0,
        description="Agreed Price",
        currency_field="currency",
        hint="Price per unit of the product's own unit of measure.",
    )
    qty_ordered = Float(
        calculate="compute_ordered",
        store=False,
        description="Ordered",
        precision="uom__rounding",
        suffix_field="uom",
        hint="Ordered against this line so far, including RFQs not yet confirmed. Cancelled "
        "orders give their quantity back.",
    )
    qty_remaining = Float(
        calculate="compute_ordered",
        store=False,
        description="Remaining",
        precision="uom__rounding",
        suffix_field="uom",
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_agreement_lines",
        description="Currency",
        on_delete="RESTRICT",
        related_field="agreement__currency",
        store=False,
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="purchase_agreement_lines",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "order_lines", "order_lines__quantity", "order_lines__uom")
    async def compute_ordered(self):
        ordered = await _ordered_quantities(self)
        for record in self:
            record.qty_ordered = ordered.get(record.id, 0.0)
            record.qty_remaining = _remaining(record, ordered)

    async def ordered_for(cls, lines):
        """`{line_id: quantity ordered}` — what `qty_ordered` shows, for fetched lines.

        Other models reach the agreement's own count through this rather than re-adding
        purchase lines themselves, so "how much has been ordered" has one answer.
        """
        return await _ordered_quantities(lines)

    @Model.validate("quantity")
    def validate_quantity(self):
        if (self.quantity) <= 0:
            raise ValidationError("The agreed quantity must be more than zero.")

    async def update(cls, records, **vals):
        """What has been ordered is history the agreement has to keep describing.

        Swapping the product would re-label orders already placed as purchases of something
        else, and agreeing to less than has already been ordered leaves the agreement
        overdrawn the moment it is saved.
        """
        if "product_variant" in vals or "quantity" in vals:
            ordered = await _ordered_quantities(records)
            for record in records:
                already = ordered.get(record.id, 0.0)
                if not already:
                    continue
                if "product_variant" in vals:
                    new = vals["product_variant"]
                    new_id = new if isinstance(new, int) or new is None else new.id
                    if new_id != record.product_variant_id:
                        raise UserError(
                            "This agreed item has already been ordered, so its product cannot "
                            "change. Add a new line for the other product instead."
                        )
                if "quantity" in vals and (vals["quantity"] or 0.0) < already:
                    raise UserError(
                        t(
                            "{ordered} have already been ordered against this item, so the "
                            "agreed quantity cannot go below that.",
                            ordered=f"{already:g}",
                        )
                    )
        return await super().update(records, **vals)

    async def delete(cls, records):
        ordered = await _ordered_quantities(records)
        if any(ordered.get(record.id) for record in records):
            raise UserError(
                "An agreed item that has already been ordered cannot be removed. Close the "
                "agreement instead."
            )
        return await super().delete(records)

    async def find_applicable(cls, vendor, variant, as_of_date=None, company=None, agreement=None):
        """The agreement line that prices `variant` from `vendor` on `as_of_date`, or None.

        The one answer to "is this purchase covered by an agreement?" — every route that
        prices a purchase line asks it. Applicable means: a CONFIRMED agreement with that
        vendor, in the same company, inside its validity period, with quantity left on that
        product. `agreement` narrows the search to one agreement (an order already drawn
        against one stays with it).

        Several can apply at once; the one expiring soonest is used first, so the quantity
        that would otherwise lapse is the quantity that gets ordered.
        """
        vendor_id = vendor if isinstance(vendor, int) or vendor is None else vendor.id
        variant_id = variant if isinstance(variant, int) or variant is None else variant.id
        if not vendor_id or not variant_id:
            return None
        on_date = _as_date(as_of_date) or await company_today()

        # Agreements on their own columns first, then their lines: the validity window is
        # an OR over nullable dates, which reads plainly against the agreement itself.
        agreement_q = (
            Q(state="Confirmed")
            & Q(vendor=vendor_id)
            & (Q(date_start__isnull=True) | Q(date_start__lte=on_date))
            & (Q(date_end__isnull=True) | Q(date_end__gte=on_date))
        )
        company_id = company if isinstance(company, int) or company is None else company.id
        if company_id:
            agreement_q = agreement_q & Q(company=company_id)
        agreement_id = agreement if isinstance(agreement, int) or agreement is None else agreement.id
        if agreement_id:
            agreement_q = agreement_q & Q(id=agreement_id)
        agreement_ids = [a.id for a in await get_model("PurchaseAgreement").filter(agreement_q).all()]
        if not agreement_ids:
            return None

        candidates = await cls.filter(
            Q(agreement__in=agreement_ids) & Q(product_variant=variant_id)
        ).prefetch_related("agreement", "product_variant", "product_variant__uom").all()
        if not candidates:
            return None
        candidates = sorted(
            candidates,
            key=lambda line: (_as_date(line.agreement.date_end) or date.max, line.agreement_id, line.id),
        )
        remaining = await remaining_quantities(candidates)
        for line in candidates:
            if compare(remaining[line.id], 0.0, rounding=_rounding(line)) > 0:
                return line
        return None

    async def unit_price_in(self, uom, currency, company_id=None, as_of_date=None):
        """The agreed price, per `uom`, expressed in `currency`.

        The agreed price is quoted per the product's own unit and in the agreement's
        currency; an order may buy in boxes and be denominated in something else.
        """
        await self.fetch_related("agreement", "product_variant", "product_variant__uom")
        agreed_uom = self.product_variant.uom if self.product_variant else None
        price = self.unit_price
        if uom and agreed_uom and uom.id != agreed_uom.id:
            # How many agreed units one ordered unit holds — a box of 12 costs 12 units.
            price = price * await uom.convert(1.0, agreed_uom, round_result=False)
        return await amount_in(
            price,
            await self.agreement.price_currency(),
            currency,
            company_id=company_id or self.agreement.company_id,
            as_of_date=as_of_date,
        )
