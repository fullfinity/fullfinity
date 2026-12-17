# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class IntercompanyOrderLink(Model):
    """A sale order and the purchase order on the other side of the same deal, in another
    company. Belongs to no company, for the reason IntercompanyDocumentLink does."""

    _verbose_name = "Inter-Company Order Link"
    _name_field = "sale_name"

    sale_order = ManyToOne(
        "SaleOrder",
        related_name="intercompany_order_links",
        on_delete="SET NULL",
        description="Sale Order",
    )
    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="intercompany_order_links",
        on_delete="SET NULL",
        description="Purchase Order",
    )
    sale_company = ManyToOne(
        "Company",
        related_name="intercompany_order_links_sold",
        on_delete="SET NULL",
        description="Selling Company",
    )
    purchase_company = ManyToOne(
        "Company",
        related_name="intercompany_order_links_bought",
        on_delete="SET NULL",
        description="Buying Company",
    )
    # Which order was confirmed first; the other one was created from it.
    created_from = Selection(
        choices=["Sale Order", "Purchase Order"],
        required=True,
        description="Created From",
    )
    # Each side's reference, for the other side to show: neither can read the other's order.
    sale_name = Char(max_length=255, description="Sale Order Reference")
    purchase_name = Char(max_length=255, description="Purchase Order Reference")

    async def counterpart_purchase_line_ids(cls, sale_lines):
        """{sale line id: purchase line id} for the lines of linked orders.

        A line created from another stores the id of the line it came from
        (intercompany_line), so a pair is found whichever side was created from which. The
        other side's lines are read with ITS company in force — they are not readable from
        this one — so the answer is the same whichever company asks."""
        if not sale_lines:
            return {}
        result = {line.id: line.intercompany_line for line in sale_lines if line.intercompany_line}
        rest = [line for line in sale_lines if not line.intercompany_line]
        if not rest:
            return result
        with elevate():
            links = await cls.filter(sale_order__in=list({line.order_id for line in rest})).all()
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ids = [line.id for line in rest]
        for company_id in {link.purchase_company_id for link in links if link.purchase_company_id}:
            with elevate(), as_company(company_id):
                for row in await PurchaseOrderLine.filter(intercompany_line__in=ids).all():
                    result[row.intercompany_line] = row.id
        return result

    async def counterpart_sale_line_ids(cls, purchase_lines):
        """{purchase line id: sale line id}, the other way round."""
        if not purchase_lines:
            return {}
        result = {line.id: line.intercompany_line for line in purchase_lines if line.intercompany_line}
        rest = [line for line in purchase_lines if not line.intercompany_line]
        if not rest:
            return result
        with elevate():
            links = await cls.filter(purchase_order__in=list({line.order_id for line in rest})).all()
        SaleOrderLine = get_model("SaleOrderLine")
        ids = [line.id for line in rest]
        for company_id in {link.sale_company_id for link in links if link.sale_company_id}:
            with elevate(), as_company(company_id):
                for row in await SaleOrderLine.filter(intercompany_line__in=ids).all():
                    result[row.intercompany_line] = row.id
        return result

    # =========================================================================
    # CREATING THE OTHER SIDE
    # =========================================================================

    async def mirror_order(cls, order, side):
        """Create (or bring up to date) the other company's draft order for a confirmed one.

        `side` is the confirmed order's own kind: a "Sale Order" creates the buyer's purchase
        order, a "Purchase Order" the seller's quotation. Does nothing unless the order's
        contact stands for another company of this database that receives orders.
        Idempotent: an order cancelled, reset and confirmed again brings its own (cancelled)
        counterpart back to draft with the new lines, never a second one.
        """
        Company = get_model("Company")
        counterpart_contact = order.contact_id if side == "Sale Order" else order.vendor_id
        receiver = await Company.intercompany_company_of(counterpart_contact, excluding_company_id=order.company_id)
        if receiver is None or not receiver.intercompany_receive_orders:
            return None
        own_field = "sale_order" if side == "Sale Order" else "purchase_order"
        with elevate():
            link = await cls.filter(**{own_field: order.id}).first()
            if link and link.created_from != side:
                # This order was itself created from the other one: nothing to send back.
                return None
            sender = await Company.filter(id=order.company_id).first()
        if not sender.intercompany_contact_id:
            await cls.note(
                side, order.id,
                t(
                    "No order was created in {receiver}: {sender} has no Inter-Company Contact, so "
                    "{receiver} would not know who it trades with. Set one on the {sender} company form.",
                    receiver=receiver.name, sender=sender.name,
                ),
            )
            return None

        mirror_model = "PurchaseOrder" if side == "Sale Order" else "SaleOrder"
        Mirror = get_model(mirror_model)
        await order.fetch_related("lines", "lines__taxes", "lines__product", "lines__product_variant")
        source_lines = sorted(order.lines or [], key=lambda line: (line.sequence, line.id))
        problems = []
        line_vals = []
        with elevate(), as_company(receiver.id):
            for line in source_lines:
                vals, problem = await cls._mirror_line_vals(line, receiver, mirror_model)
                line_vals.append(vals)
                if problem:
                    problems.append(problem)
            if side == "Sale Order":
                header = {
                    "vendor": sender.intercompany_contact_id, "company": receiver.id,
                    "currency": order.currency_id, "date": order.date,
                    "expected_date": order.commitment_date, "vendor_reference": order.name,
                    "origin": order.name, "incoterm": order.incoterm_id, "user": None,
                }
                draft_states = ("RFQ", "Sent")
            else:
                header = {
                    "contact": sender.intercompany_contact_id, "company": receiver.id,
                    "currency": order.currency_id, "date": order.date,
                    "commitment_date": order.expected_date, "origin": order.name,
                    "incoterm": order.incoterm_id,
                }
                draft_states = ("Quote", "Sent")
            mirror_id = (link.purchase_order_id if side == "Sale Order" else link.sale_order_id) if link else None
            mirror = await Mirror.filter(id=mirror_id).first() if mirror_id else None
            if mirror is not None and mirror.state not in draft_states and mirror.state != "Cancelled":
                return mirror  # the other company has already confirmed it
            if mirror is not None:
                if mirror.state == "Cancelled":
                    await mirror.action_reset_draft()
                await mirror.fetch_related("lines")
                old = [line.id for line in (mirror.lines or [])]
                await mirror.update(**{k: v for k, v in header.items() if k != "company"})
                if old:
                    await mirror.update(lines=[["delete", old]])
            else:
                mirror = (await Mirror.create(**header))[0]
            if line_vals:
                await mirror.update(lines=[["create", vals] for vals in line_vals])
            await mirror.fetch_related("lines")
            mirror_name = mirror.name

        sale, purchase = (order, mirror) if side == "Sale Order" else (mirror, order)
        values = {
            "sale_order": sale.id, "purchase_order": purchase.id,
            "sale_company": sale.company_id, "purchase_company": purchase.company_id,
            "created_from": side, "sale_name": sale.name, "purchase_name": purchase.name,
        }
        with elevate():
            if link and link.sale_order_id == sale.id and link.purchase_order_id == purchase.id:
                await link.update(sale_name=sale.name, purchase_name=purchase.name)
            else:
                # A link names orders of two companies, and an update re-reads what it points
                # at from one of them; a changed counterpart is a new link instead.
                if link:
                    await link.delete()
                await cls.create(**values)

        note = t("Created from {document}, which {company} confirmed.", document=order.name, company=sender.name)
        if problems:
            note = note + "\n" + "\n".join(problems)
        await cls.note(mirror_model, mirror.id, note)
        await cls.note(
            side, order.id,
            t("{document} was created in {company}.", document=mirror_name, company=receiver.name),
        )
        return mirror

    async def _mirror_line_vals(cls, line, receiver, mirror_model):
        """One line of the other company's order, and why it differs, if it does.

        Runs with the receiving company in force. The product is carried when the receiving
        company may trade it on that side; its taxes then follow from that company's rules.
        A product it cannot use becomes a note line carrying the description and quantity,
        and says so."""
        vals = {"sequence": line.sequence, "display_type": line.display_type, "description": line.description}
        if line.display_type != "Product":
            return vals, None
        template = line.product
        allowed = template is not None and template.company_id in (None, receiver.id) and (
            template.purchase_allowed if mirror_model == "PurchaseOrder" else template.sale_allowed
        )
        if not allowed:
            name = template.name if template else (line.description or "")
            vals["display_type"] = "Note"
            vals["description"] = t(
                "{description} — {quantity} ordered", description=line.description or name, quantity=line.quantity,
            )
            if mirror_model == "PurchaseOrder":
                reason = t("{company} cannot buy “{product}”, so it was entered as a note.",
                           company=receiver.name, product=name)
            else:
                reason = t("{company} cannot sell “{product}”, so it was entered as a note.",
                           company=receiver.name, product=name)
            return vals, reason
        unit_price, discount = await get_model("IntercompanyDocumentLink").net_price(line)
        vals.update(
            product=template.id, product_variant=line.product_variant_id, quantity=line.quantity,
            uom=line.uom_id, unit_price=unit_price, discount=discount, intercompany_line=line.id,
        )
        return vals, None

    # =========================================================================
    # CANCELLING
    # =========================================================================

    async def cancel_counterpart(cls, order, side):
        """Cancel the order on the other side of this one, wherever it has got to.

        One the other company has already received goods or a bill against cannot be
        cancelled — those are real — so both orders say why instead."""
        own_field = "sale_order" if side == "Sale Order" else "purchase_order"
        with elevate():
            link = await cls.filter(**{own_field: order.id}).first()
        if not link:
            return
        if side == "Sale Order":
            mirror_model, mirror_id, company_id = "PurchaseOrder", link.purchase_order_id, link.purchase_company_id
        else:
            mirror_model, mirror_id, company_id = "SaleOrder", link.sale_order_id, link.sale_company_id
        if not mirror_id:
            return
        with elevate():
            sender = await get_model("Company").filter(id=order.company_id).first()
            receiver = await get_model("Company").filter(id=company_id).first()
        with elevate(), as_company(company_id):
            mirror = await get_model(mirror_model).filter(id=mirror_id).first()
            if mirror is None or mirror.state == "Cancelled":
                return
            mirror_name = mirror.name
            try:
                async with savepoint():
                    await mirror.action_cancel()
            except UserError as refusal:
                problem = str(refusal)
            else:
                problem = None
        if problem:
            await cls.note(
                mirror_model, mirror_id,
                t("{company} cancelled {document}, but this order could not be cancelled: {reason}",
                  company=sender.name, document=order.name, reason=problem),
            )
            await cls.note(
                side, order.id,
                t("{document} in {company} could not be cancelled: {reason}",
                  document=mirror_name, company=receiver.name, reason=problem),
            )
            return
        await cls.note(
            mirror_model, mirror_id,
            t("Cancelled because {company} cancelled {document}.", company=sender.name, document=order.name),
        )

    # =========================================================================
    # SHOWING AND OPENING THE OTHER SIDE
    # =========================================================================

    async def describe(cls, records, side):
        """{order id: "PO00012 in Meridian Europe GmbH"} for a page of orders."""
        ids = [record.id for record in records if record.id]
        if not ids:
            return {}
        own_field = "sale_order" if side == "Sale Order" else "purchase_order"
        with elevate():
            links = await cls.filter(**{f"{own_field}__in": ids}).all()
            company_ids = {cid for link in links for cid in (link.sale_company_id, link.purchase_company_id) if cid}
            names = {c.id: c.name for c in await get_model("Company").filter(id__in=list(company_ids)).all()} if company_ids else {}
        result = {}
        for link in links:
            if side == "Sale Order":
                own_id, other_name, other_company = link.sale_order_id, link.purchase_name, link.purchase_company_id
            else:
                own_id, other_name, other_company = link.purchase_order_id, link.sale_name, link.sale_company_id
            if own_id and other_name:
                result[own_id] = t("{document} in {company}", document=other_name, company=names.get(other_company, ""))
        return result

    async def open_counterpart(cls, order, side):
        """The window opening the order on the other side of this one."""
        own_field = "sale_order" if side == "Sale Order" else "purchase_order"
        with elevate():
            link = await cls.filter(**{own_field: order.id}).first()
        if not link:
            raise UserError(t("This order has no counterpart in another company."))
        if side == "Sale Order":
            model, other_id, company_id = "PurchaseOrder", link.purchase_order_id, link.purchase_company_id
        else:
            model, other_id, company_id = "SaleOrder", link.sale_order_id, link.sale_company_id
        other = await get_model(model).filter(id=other_id).first() if other_id else None
        if other is None:
            with elevate():
                company = await get_model("Company").filter(id=company_id).first()
            raise UserError(
                t(
                    "That order belongs to {company}. Select {company} in the company switcher to open it.",
                    company=company.name if company else "",
                )
            )
        return await get_action(model=model, record_id=other.id)

    async def note(cls, model, record_id, body):
        """A note on an order's messages, for the company that keeps it."""
        model_name = {"Sale Order": "SaleOrder", "Purchase Order": "PurchaseOrder"}.get(model, model)
        with elevate():
            await get_model("Message").create_message(
                body=body, subject=t("Inter-company"), author=None, message_type="Note",
                model=model_name, document=record_id, contacts=[], attachments=[],
            )

