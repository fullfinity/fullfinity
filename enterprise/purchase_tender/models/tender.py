# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date


def _as_date(value):
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return value


class Tender(Model):
    """A competitive sourcing event: fan the same requirement out to several vendors as
    RFQs, capture their quotes, compare, and award (all to one vendor or split line by
    line). Awarding confirms the winning RFQ(s) into purchase orders and cancels the
    losers — so the vendor is the *outcome* of competition, not an input.

    An RFQ here is just a ``PurchaseOrder`` in ``RFQ`` state; a tender doesn't invent a
    new document, it fans out to N of them and resolves them.
    """

    _verbose_name = "Call for Tender"
    _track = True
    _order_by = ["id DESC"]
    _collaborate = True
    _follow_fields = ["buyer"]
    # Numbered from the tenders that exist (see `_numbering`), one series for the install:
    # no unique constraint scopes it. It used to be stamped from the row id after insert,
    # which Duplicate could not tell from a typed value — so a copy kept its original's.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "purchase_tender_sequence",
            "date": None,
        },
    }
    # Awarded means the market has decided: the winning RFQs are confirmed (or the agreements
    # signed) at the quotes this tender compared. Cancelled withdrew every RFQ. Neither
    # reopens, so both are the tender's final record.
    _controlled_edits = [{
        "rows": True,
        "id": "tender_closed",
        "condition": "Q(state__in=['Awarded', 'Cancelled'])",
        "exclusions": ["state"],
        "message": "This tender is closed. Start a new tender to source the requirement again.",
    }]

    name = Char(max_length=100, description="Reference")
    state = Selection(
        choices=["Draft", "Sent", "Awarded", "Cancelled"],
        default="Draft",
        description="Status",
    )
    deadline = Datetime(description="Quote Deadline", hint="Vendors are asked to quote by this date.")
    buyer = ManyToOne(
        "User",
        related_name="tenders",
        description="Buyer",
        on_delete="SET NULL",
        default=lambda self: self._default_buyer(),
        filter="Q(groups__identifier='core_internal')",
    )
    company = ManyToOne(
        "Company",
        related_name="tenders",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    currency = ManyToOne(
        "Currency",
        related_name="tenders",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self._default_currency(),
        hint="Vendors' quoted totals are converted to this currency to compare them.",
    )
    requisition = ManyToOne(
        "PurchaseRequisition",
        related_name="tenders",
        description="Source Requisition",
        on_delete="SET NULL",
    )
    award_as = Selection(
        choices=["Purchase Orders", "Blanket Agreement"],
        default="Purchase Orders",
        description="Award As",
        hint="Purchase Orders buys the requirement once. Blanket Agreement locks in the winning "
        "prices and quantities for a period, to be called off with orders as needed.",
    )
    agreement_valid_to = Date(
        description="Agreement Valid To",
        hint="When the awarded agreements end. Leave blank for agreements that run until "
        "their quantities are used up.",
    )
    agreement_count = Integer(
        default=0,
        description="Agreements",
        aggregate=Count("agreements"),
        store=False,
    )
    award_reason = Text(
        description="Award Justification",
        hint="Why the awarded vendor(s) were chosen — required when not awarding the lowest bid.",
    )
    notes = Text(description="Notes")

    lines = OneToMany("TenderLine", related_name="tender", description="Requirement", clone=True)
    # The RFQs (and the orders they became) this tender fanned out — declared so the RFQs
    # button can count them in one grouped query. Never cloned: a copied tender has sent
    # nothing yet.
    rfqs = OneToMany("PurchaseOrder", related_name="tender", description="RFQs")
    rfq_count = Integer(
        default=0,
        description="RFQs",
        aggregate=Count("rfqs"),
        store=False,
    )
    vendors = OneToMany("TenderVendor", related_name="tender", description="Invited Vendors")
    # Vendors whose RFQ was changed with the requirement after it reached them, and who
    # have not been sent the changed one yet. Drives the form's warning and holds the award.
    revised_count = Integer(
        default=0,
        description="Vendors Awaiting the Revision",
        aggregate=Count("vendors", filter=Q(status="Revised")),
        store=False,
    )

    def _default_buyer(self):
        env = env_ctx.get()
        return env.user.id if (env and env.user) else None

    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            if company.currency:
                return company.currency
        Currency = get_model("Currency")
        return await Currency.filter(name="USD").first() or await Currency.filter().first()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_send(self):
        """Fan the requirement out: one RFQ (a PurchaseOrder) per invited vendor, pre-filled
        with the tender lines and linked back to the tender, EMAILED to that vendor from the
        RFQ template with the RFQ document attached, and marked Sent.

        A vendor nobody can be emailed at keeps its RFQ unsent (RFQ state, the vendor row
        Invited) and is named in the outcome, so the buyer can send it another way. Creating
        the RFQs and calling them sent used to be all this did — nothing reached anyone."""
        await self.fetch_related("lines", "lines__product_variant", "lines__uom", "vendors", "vendors__vendor", "company")
        # A sent tender may be sent again: vendors invited since get their RFQ, the ones
        # already holding one are skipped.
        if self.state not in ("Draft", "Sent"):
            raise UserError("This tender has been awarded or cancelled, so it can no longer be sent to vendors.")
        product_lines = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        if not product_lines:
            raise UserError("Add at least one requirement line before sending the tender.")
        invited = [tv for tv in (self.vendors or [])]
        if not invited:
            raise UserError("Invite at least one vendor before sending the tender.")

        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        template = await get_model("EmailTemplate").filter(identifier="purchase_order_send_template").first()

        sent, resent, unreachable = 0, 0, []
        for tv in invited:
            if tv.rfq_id and tv.status not in ("Invited", "Revised"):
                continue  # already holds the requirement as it stands
            if tv.rfq_id:
                # Raised on an earlier send but never reached the vendor, or changed with the
                # requirement since it did (`_revise_rfqs` keeps it current): send it now.
                await tv.fetch_related("vendor", "rfq")
                revised = tv.status == "Revised"
                if await self._email_rfq(tv.rfq, tv.vendor, template):
                    await tv.update(status="Sent")
                    if revised:
                        resent += 1
                    else:
                        sent += 1
                else:
                    unreachable.append(tv.vendor.name)
                continue
            if tv.status == "Declined":
                continue  # declined before the tender went out — they asked not to quote
            await tv.fetch_related("vendor")
            po_vals = {"vendor": tv.vendor, "origin": self.name, "tender": self.id}
            if self.company:
                po_vals["company"] = self.company
            rfq = await PurchaseOrder.create(**po_vals)
            for line in product_lines:
                await PurchaseOrderLine.create(**self._rfq_line_vals(rfq, line))
            if await self._email_rfq(rfq, tv.vendor, template):
                await tv.update(rfq=rfq, status="Sent")
                sent += 1
            else:
                await tv.update(rfq=rfq)
                unreachable.append(tv.vendor.name)

        await self.update(state="Sent")
        # A re-sent vendor whose prices all still stand has quoted again, as it was.
        await get_model("TenderVendor").refresh_quote_status({tv.rfq_id for tv in invited if tv.rfq_id})
        parts = []
        if sent:
            parts.append(t_plural("Sent to {count} vendor.", "Sent to {count} vendors.", count=sent))
        if resent:
            parts.append(
                t_plural(
                    "Sent the changed requirement to {count} vendor.",
                    "Sent the changed requirement to {count} vendors.",
                    count=resent,
                )
            )
        if unreachable:
            parts.append(
                t_plural(
                    "{names} has no email address — open its RFQ to send it another way.",
                    "{names} have no email address — open their RFQs to send them another way.",
                    count=len(unreachable),
                    names=summarize_list(unreachable),
                )
            )
        if not parts:
            parts.append(t("Every invited vendor already has the requirement as it stands."))
        return {
            "type": "notify",
            "message": " ".join(parts),
            "color": "orange" if unreachable else "green",
        }

    async def _email_rfq(self, rfq, vendor, template):
        """Email one RFQ to its vendor from the RFQ template, and mark it Sent. False when
        nobody at the vendor can be emailed (or no template ships), leaving it unsent."""
        recipient = await vendor.resolve_mail_recipient() if vendor else None
        if not template or not recipient or not recipient.email:
            return False
        await template.send_document(
            "PurchaseOrder",
            rfq.id,
            to_emails=[recipient.email],
            company=self.company,
            contact=recipient,
            tracking_identifier=f"tender_rfq_{rfq.id}",
        )
        if rfq.state == "RFQ":
            await rfq.update(state="Sent")
        return True

    def _rfq_line_vals(self, rfq, line):
        """An RFQ line asking for one requirement line, unpriced — the vendor quotes it."""
        vals = dict(
            order=rfq,
            tender_line=line.id,
            display_type="Product",
            description=line.description or (line.product_variant.display_name if line.product_variant else ""),
            product_variant=line.product_variant,
            quantity=line.quantity,
            unit_price=0.0,
        )
        if line.uom:
            vals["uom"] = line.uom
        return vals

    async def _revise_rfqs(self, removed_line_ids=()):
        """Bring every RFQ still out with a vendor in line with the requirement as it now
        stands: a new line is added unpriced, a changed product, quantity, unit or
        description is carried over, and a dropped line is removed. A changed product loses
        its price — the vendor quoted another product.

        A vendor whose RFQ changed after it reached them is marked Revised: they have not
        seen the requirement they are now being compared on, so the tender asks to send it
        again and refuses to award until it has. A vendor never reached keeps Invited — the
        next send carries the current version anyway.

        ``removed_line_ids`` are lines about to be deleted, already gone from the requirement.
        """
        if self.state != "Sent":
            return  # nothing is out with a vendor (Draft), or the tender is closed
        TenderLine = get_model("TenderLine")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        removed = set(removed_line_ids)
        lines = [
            l for l in await TenderLine.filter(tender=self.id).prefetch_related("product_variant").all()
            if l.id not in removed and l.quantity and l.quantity > 0
        ]
        wanted = {l.id: l for l in lines}
        vendors = (
            await get_model("TenderVendor")
            .filter(tender=self.id, status__in=["Invited", "Sent", "Quoted", "Revised"], rfq__isnotnull=True)
            .prefetch_related("rfq")
            .all()
        )
        for tv in vendors:
            rfq = tv.rfq
            if rfq.state not in ("RFQ", "Sent"):
                continue
            rfq_lines = await PurchaseOrderLine.filter(order=rfq.id, tender_line__isnotnull=True).all()
            asked = {l.tender_line_id: l for l in rfq_lines}
            changed = False
            for rline in rfq_lines:
                if rline.tender_line_id not in wanted:
                    await rline.delete()
                    changed = True
            for line in lines:
                rline = asked.get(line.id)
                if not rline:
                    await PurchaseOrderLine.create(**self._rfq_line_vals(rfq, line))
                    changed = True
                    continue
                vals = {}
                if rline.product_variant_id != line.product_variant_id:
                    vals.update(product_variant=line.product_variant_id, unit_price=0.0)
                if rline.quantity != line.quantity:
                    vals["quantity"] = line.quantity
                if line.uom_id and rline.uom_id != line.uom_id:
                    vals["uom"] = line.uom_id
                if line.description and rline.description != line.description:
                    vals["description"] = line.description
                if vals:
                    await rline.update(**vals)
                    changed = True
            if changed and tv.status in ("Sent", "Quoted"):
                await tv.update(status="Revised")

    async def action_award(self):
        """Award the tender. Every requirement line must name a winning vendor (set
        ``TenderLine.awarded_vendor`` — the same vendor on all lines is an award-all; a
        mix is a line-split). Winning RFQs are trimmed to their awarded lines and
        confirmed into POs; losing RFQs are cancelled."""
        await self.fetch_related(
            "lines", "lines__awarded_vendor", "lines__product_variant", "vendors", "vendors__rfq", "requisition"
        )
        if self.state != "Sent":
            raise UserError("Only a sent tender can be awarded.")
        lines = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        unassigned = [l for l in lines if not l.awarded_vendor_id]
        if unassigned:
            names = summarize_list(
                l.product_variant.display_name if l.product_variant else "a line" for l in unassigned
            )
            raise UserError(t("Award a vendor for every line first. Missing: {items}", items=names))

        revised = [tv for tv in (self.vendors or []) if tv.status == "Revised"]
        if revised:
            for tv in revised:
                await tv.fetch_related("vendor")
            raise UserError(
                t(
                    "The requirement changed after it was sent to {names}. Send the tender "
                    "again so they can quote what you are awarding.",
                    names=summarize_list(tv.vendor.name for tv in revised),
                )
            )

        declined = {tv.id for tv in (self.vendors or []) if tv.status == "Declined"}
        if any(l.awarded_vendor_id in declined for l in lines):
            raise UserError(
                "A line is awarded to a vendor who declined to quote. Award it to another vendor."
            )

        # Either way the award commits to a price, so every awarded line needs one.
        unquoted = await self._unquoted_awards(lines)
        if unquoted:
            raise UserError(
                t(
                    "These awarded lines have no quoted price: {items}. Enter the vendor's "
                    "price on their RFQ first.",
                    items=summarize_list(unquoted),
                )
            )

        if self.award_as == "Blanket Agreement":
            await self._award_as_agreements(lines)
            if self.requisition:
                await self.requisition.update(state="Done")
            await self.update(state="Awarded")
            return await self.action_view_agreements()

        PurchaseOrderLine = get_model("PurchaseOrderLine")
        # Winning vendors = those awarded at least one line.
        awarded_vendor_ids = {l.awarded_vendor_id for l in lines}

        for tv in self.vendors or []:
            await tv.fetch_related("rfq")
            rfq = tv.rfq
            if tv.id in awarded_vendor_ids and rfq:
                # Keep only this vendor's awarded product lines on the RFQ, then confirm.
                awarded_line_ids = {l.id for l in lines if l.awarded_vendor_id == tv.id}
                await rfq.fetch_related("lines")
                for rline in rfq.lines or []:
                    if rline.display_type == "Product" and rline.tender_line_id not in awarded_line_ids:
                        await rline.delete()
                await rfq.action_confirm()
                await tv.update(status="Awarded")
            elif tv.status != "Declined":
                if rfq and rfq.state in ("RFQ", "Sent"):
                    await rfq.action_cancel()
                await tv.update(status="Lost")

        if self.requisition:
            await self.requisition.update(state="Done")
        await self.update(state="Awarded")

    async def _unquoted_awards(self, lines):
        """Awarded lines whose winner quoted no price for them, described for a person."""
        unquoted = []
        vendors = {tv.id: tv for tv in (self.vendors or [])}
        for line in lines:
            tv = vendors.get(line.awarded_vendor_id)
            if not tv:
                continue
            await tv.fetch_related("rfq", "vendor")
            quote = None
            if tv.rfq:
                await tv.rfq.fetch_related("lines")
                quote = next(
                    (
                        l for l in (tv.rfq.lines or [])
                        if l.display_type == "Product" and l.tender_line_id == line.id
                    ),
                    None,
                )
            if not quote or not quote.unit_price:
                await line.fetch_related("product_variant")
                unquoted.append(
                    t("{product} from {vendor}", product=line.product_variant.display_name,
                      vendor=tv.vendor.name)
                )
        return unquoted

    async def _award_as_agreements(self, lines):
        """One confirmed blanket agreement per winning vendor, at the prices they quoted.

        The tender established the price; the agreement is what holds the vendor to it for
        the period, and the orders come later as call-offs. So every RFQ is cancelled —
        the winners' included: their quote now lives on the agreement, and a confirmed RFQ
        beside it would buy the whole requirement at once AND leave the agreement's full
        quantity still to be ordered.
        """
        Agreement = get_model("PurchaseAgreement")
        AgreementLine = get_model("PurchaseAgreementLine")
        today = await company_today(self.company_id)
        if self.agreement_valid_to and _as_date(self.agreement_valid_to) < today:
            raise UserError("The agreement's Valid To date has already passed.")

        await self.fetch_related("company")
        winners = {}
        for line in lines:
            winners.setdefault(line.awarded_vendor_id, []).append(line)

        plans = []
        for tv in self.vendors or []:
            await tv.fetch_related("rfq", "vendor")
            won = winners.get(tv.id)
            if not won:
                continue
            rfq = tv.rfq
            await rfq.fetch_related("lines", "lines__uom", "currency")
            quoted = {l.tender_line_id: l for l in (rfq.lines or []) if l.display_type == "Product"}
            items = []
            for line in won:
                await line.fetch_related("product_variant", "product_variant__uom", "uom")
                # Every awarded line has a quote — `action_award` refused otherwise.
                quote = quoted[line.id]
                # The agreement counts in the product's own unit; the requirement and the
                # quote may each have been written in another.
                base_uom = line.product_variant.uom
                qty = line.quantity
                if line.uom and base_uom and line.uom.id != base_uom.id:
                    qty = await line.uom.convert(qty, base_uom, round_result=False)
                price = quote.unit_price
                if quote.uom and base_uom and quote.uom.id != base_uom.id:
                    price = price * await base_uom.convert(1.0, quote.uom, round_result=False)
                items.append((line.product_variant, qty, price))
            plans.append((tv, rfq, items))

        for tv, rfq, items in plans:
            agreement = await Agreement.create(
                # A reference, stored as written — not a message, so not translated.
                name=f"{self.name} · {tv.vendor.name}",
                vendor=tv.vendor,
                company=self.company,
                currency=rfq.currency,
                date_start=today,
                date_end=self.agreement_valid_to,
                notes=self.notes,
                tender=self.id,
            )
            for sequence, (variant, qty, price) in enumerate(items, start=1):
                await AgreementLine.create(
                    agreement=agreement, sequence=sequence * 10,
                    product_variant=variant, quantity=qty, unit_price=price,
                )
            await agreement.action_confirm()
            await tv.update(status="Awarded")

        for tv in self.vendors or []:
            if tv.rfq and tv.rfq.state in ("RFQ", "Sent"):
                await tv.rfq.action_cancel()
            if tv.id not in winners and tv.status != "Declined":
                await tv.update(status="Lost")

    async def action_view_rfqs(self):
        """Open this tender's RFQs and the orders they became, side by side."""
        rfqs = await get_model("PurchaseOrder").filter(tender=self.id).all()
        if not rfqs:
            raise UserError(t("This tender has not been sent to any vendor yet."))
        if len(rfqs) == 1:
            return await get_action(model="PurchaseOrder", record_id=rfqs[0].id)
        return await get_action(
            identifier="purchase_order_action",
            global_filter=f"Q(tender={self.id})",
        )

    async def action_view_agreements(self):
        """Open the blanket agreements this tender was awarded as."""
        Agreement = get_model("PurchaseAgreement")
        agreements = await Agreement.filter(tender=self.id).all()
        if not agreements:
            raise UserError("This tender has not been awarded as agreements.")
        if len(agreements) == 1:
            return await get_action(model="PurchaseAgreement", record_id=agreements[0].id)
        return await get_action(
            identifier="purchase_agreement_action",
            global_filter=f"Q(tender={self.id})",
        )

    async def action_cancel(self):
        """Cancel the tender and any RFQs still out to vendors."""
        await self.fetch_related("vendors", "vendors__rfq")
        for tv in self.vendors or []:
            await tv.fetch_related("rfq")
            if tv.rfq and tv.rfq.state in ("RFQ", "Sent"):
                await tv.rfq.action_cancel()
                if tv.status != "Declined":
                    await tv.update(status="Lost")
        await self.update(state="Cancelled")


class TenderLine(Model):
    """One requirement row on a tender: what to source and how much."""

    _verbose_name = "Tender Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]

    tender = ManyToOne("Tender", related_name="lines", required=True, on_delete="CASCADE", description="Tender")
    sequence = Integer(default=10, description="Sequence")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="tender_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        # A tender sources goods, so the picker offers what may be BOUGHT — a sell-only
        # variant cannot be quoted for by a vendor.
        filter="Q(purchase_allowed=True)",
    )
    # The product's name and unit, on every path — a tender line raised through the API
    # or from a requisition is described and measured as one picked on the form
    # (`compute_from_product`). Both stay editable until the product changes.
    description = Char(
        max_length=255,
        description="Description",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    quantity = Float(default=1.0, description="Quantity", precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM",
        related_name="tender_lines",
        description="Unit",
        on_delete="RESTRICT",
        # Only units the product is measured in — offering kilograms for a product sold in
        # metres yields a quantity that converts to nothing.
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="tender_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    target_price = Monetary(description="Target Price", currency_field="currency")
    awarded_vendor = ManyToOne(
        "TenderVendor",
        related_name="awarded_lines",
        description="Awarded To",
        on_delete="SET NULL",
        hint="Vendor this line is awarded to (set at award; the same vendor on all lines is an award-all).",
    )
    currency = ManyToOne(
        "Currency",
        related_name="tender_lines",
        description="Currency",
        on_delete="RESTRICT",
        related_field="tender__currency",
        store=False,
    )

    # What a vendor is asked to quote. Changing any of these on a sent tender changes every
    # RFQ still out (`Tender._revise_rfqs`).
    _ASKED_FIELDS = frozenset({"product_variant", "quantity", "uom", "description"})

    async def create(cls, records):
        result = await super().create(records)
        await cls._revise_tenders({line.tender_id for line in result})
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if cls._ASKED_FIELDS & vals.keys():
            await cls._revise_tenders({line.tender_id for line in records})
        return result

    async def delete(cls, records):
        # Revised before the delete: once the line is gone, its RFQ lines no longer say
        # which requirement they answered.
        ids = [line.id for line in records]
        await cls._revise_tenders({line.tender_id for line in records}, removed_line_ids=ids)
        return await super().delete(records)

    async def _revise_tenders(cls, tender_ids, removed_line_ids=()):
        if not tender_ids:
            return
        for tender in await get_model("Tender").filter(id__in=list(tender_ids), state="Sent").all():
            await tender._revise_rfqs(removed_line_ids)

    @Model.calculate("product_variant")
    async def compute_from_product(self):
        """Cleared with the product — a tender line describing a product it no longer
        names is what suppliers bid against."""
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        for line in self:
            variant = line.product_variant
            if not variant:
                line.description = ""
                line.uom = None
                continue
            await variant.get_display_name()
            line.description = variant.display_name or ""
            line.uom = variant.product.uom if variant.product else None


class TenderVendor(Model):
    """An invited vendor and their bid (the RFQ generated for them + its status)."""

    _verbose_name = "Tender Vendor"
    _order_by = ["id ASC"]
    _name_field = "vendor"
    # A bid is settled once the vendor has won, lost or declined — and every bid is settled
    # once its tender is awarded or cancelled (`tender_state`, mirrored here because a freeze
    # reads the bid's own columns). `status` stays writable: the award and the cancel write
    # it on bids already settled by their tender.
    _controlled_edits = [{
        "id": "tender_bid_settled",
        "condition": "Q(status__in=['Awarded', 'Declined', 'Lost']) | "
        "Q(tender_state__in=['Awarded', 'Cancelled'])",
        "exclusions": ["status"],
        "message": "This bid is settled. Start a new tender to ask this vendor again.",
    }]

    tender = ManyToOne("Tender", related_name="vendors", required=True, on_delete="CASCADE", description="Tender")
    vendor = ManyToOne(
        "Contact",
        related_name="tender_invitations",
        required=True,
        description="Vendor",
        on_delete="RESTRICT",
        # Only a contact marked as a vendor.
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    rfq = ManyToOne(
        "PurchaseOrder",
        related_name="tender_vendor",
        description="RFQ",
        on_delete="SET NULL",
        hint="The request for quotation generated for this vendor.",
    )
    # Invited → Sent (RFQ raised) → Quoted (a price on every requirement line of the RFQ,
    # kept in step by `refresh_quote_status` as the RFQ is priced) → Awarded / Lost at the
    # award. Declined is the vendor saying no (`action_decline`), at any point before it.
    # Revised: the requirement changed after the RFQ reached them (`Tender._revise_rfqs`);
    # the next send returns them to Sent/Quoted.
    status = Selection(
        choices=["Invited", "Sent", "Quoted", "Revised", "Awarded", "Declined", "Lost"],
        default="Invited",
        description="Status",
    )
    tender_state = Selection(
        choices=["Draft", "Sent", "Awarded", "Cancelled"],
        related_field="tender__state",
        description="Tender Status",
    )
    lead_time_days = Integer(nullable=True, description="Lead Time (days)")
    notes = Text(description="Notes")
    currency = ManyToOne(
        "Currency",
        related_name="tender_vendors",
        description="Currency",
        on_delete="RESTRICT",
        related_field="tender__currency",
        store=False,
    )
    # The comparison: every vendor's quote side by side in ONE currency, the tender's, so
    # quotes made in different currencies can be read against each other.
    quoted_total = Monetary(
        calculate="compute_quoted_total",
        store=False,
        currency_field="currency",
        description="Quoted Total",
        hint="The vendor's quote before tax, converted to the tender's currency.",
    )

    @Model.calculate("rfq", "rfq__subtotal", "rfq__currency", "tender__currency")
    async def compute_quoted_total(self):
        CurrencyRate = get_model("CurrencyRate")
        await self.fetch_related("rfq", "tender")
        for record in self:
            rfq = record.rfq
            if not rfq or not rfq.subtotal:
                record.quoted_total = 0.0
                continue
            amount = rfq.subtotal
            target = record.tender.currency_id if record.tender else None
            if target and rfq.currency_id and rfq.currency_id != target:
                # No rate on file means no honest figure in the tender's currency.
                amount = await CurrencyRate.convert(
                    amount, rfq.currency_id, target, record.tender.company_id,
                    _as_date(rfq.date) or await company_today(record.tender.company_id), required=False,
                )
            record.quoted_total = amount or 0.0

    async def refresh_quote_status(cls, rfq_ids):
        """Move the vendors holding these RFQs between Sent and Quoted as they are priced.

        Quoted means the vendor has put a price on every requirement line; an RFQ still
        missing one is Sent. Only those two states move — an award or a decline is final.
        """
        if not rfq_ids:
            return
        vendors = (
            await cls.filter(rfq__in=list(rfq_ids), status__in=["Sent", "Quoted"])
            .prefetch_related("rfq", "rfq__lines")
            .all()
        )
        for tv in vendors:
            product_lines = [l for l in (tv.rfq.lines or []) if l.display_type == "Product"]
            quoted = bool(product_lines) and all(l.unit_price for l in product_lines)
            status = "Quoted" if quoted else "Sent"
            if tv.status != status:
                await tv.update(status=status)

    async def action_decline(self):
        """The vendor declined to quote: withdraw their RFQ and take them out of the award."""
        await self.fetch_related("tender", "rfq")
        if self.tender.state not in ("Draft", "Sent"):
            raise UserError("This tender has been awarded or cancelled, so its vendors can no longer change.")
        if self.status == "Declined":
            raise UserError("This vendor has already declined.")
        if self.rfq and self.rfq.state in ("RFQ", "Sent"):
            await self.rfq.action_cancel()
        TenderLine = get_model("TenderLine")
        await TenderLine.filter(awarded_vendor=self.id).update(awarded_vendor=None)
        await self.update(status="Declined")
