# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# What each sale document becomes in the books of the company it was addressed to.
_MIRROR_TYPE = {"Customer Invoice": "Vendor Bill", "Credit Note": "Debit Note"}


class FinancialDocumentIntercompany(Model):
    """An invoice to another company of this database creates that company's bill.

    The bill is the receiving company's own document: raised with that company in force,
    with its products, its taxes (its tax rule for the contact that stands for the sender),
    its accounts, terms and journal. It starts as a draft, for the receiving company to
    check and post. Cancelling the invoice cancels the bill.
    """

    __inherit__ = "FinancialDocument"

    intercompany_document = Char(
        calculate="compute_intercompany_document",
        store=False,
        description="Inter-Company Document",
    )

    @Model.calculate()
    async def compute_intercompany_document(self):
        """The counterpart in the other company's books, named for a person: "Draft bill in
        Meridian Europe GmbH", "INV/2026/0004 from Meridian Holdings".

        Built from the link alone: the counterpart belongs to another company and is usually
        not readable here, and its company's name is read elevated for the same reason."""
        ids = [record.id for record in self if record.id]
        links = []
        if ids:
            with elevate():
                links = await get_model("IntercompanyDocumentLink").filter(
                    Q(source__in=ids) | Q(mirror__in=ids)
                ).all()
        company_ids = {cid for link in links for cid in (link.source_company_id, link.mirror_company_id) if cid}
        names = {}
        if company_ids:
            with elevate():
                names = {c.id: c.name for c in await get_model("Company").filter(id__in=list(company_ids)).all()}
        by_source = {link.source_id: link for link in links if link.source_id}
        by_mirror = {link.mirror_id: link for link in links if link.mirror_id}
        for record in self:
            text = None
            sent = by_source.get(record.id)
            received = by_mirror.get(record.id)
            if sent and sent.mirror_id:
                company = names.get(sent.mirror_company_id, "")
                if sent.mirror_number:
                    text = t("{document} in {company}", document=sent.mirror_number, company=company)
                elif _MIRROR_TYPE.get(record.type) == "Debit Note":
                    text = t("Draft debit note in {company}", company=company)
                else:
                    text = t("Draft bill in {company}", company=company)
            elif received:
                text = t(
                    "{document} from {company}",
                    document=received.source_number or "",
                    company=names.get(received.source_company_id, ""),
                )
            record.intercompany_document = text

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    async def post(self):
        result = await super().post()
        await self._intercompany_after_post()
        return result

    async def cancel(self):
        result = await super().cancel()
        await self._intercompany_cancel_mirror()
        return result

    async def _intercompany_after_post(self):
        """Create (or bring up to date) the receiving company's bill for this invoice."""
        Link = get_model("IntercompanyDocumentLink")
        with elevate():
            received = await Link.filter(mirror=self.id).first()
        if received:
            # A bill created from another company's invoice never creates anything itself;
            # it only records the number it was posted under, for the invoice to show.
            with elevate():
                await received.update(mirror_number=self.number)
            return
        if self.type not in _MIRROR_TYPE:
            return
        Company = get_model("Company")
        receiver = await Company.intercompany_company_of(self.contact_id, excluding_company_id=self.company_id)
        if receiver is None or not receiver.intercompany_receive_bills:
            return
        with elevate():
            sender = await Company.filter(id=self.company_id).first()
        if not sender.intercompany_contact_id:
            await self._intercompany_note(
                self,
                t(
                    "No bill was created in {receiver}: {sender} has no Inter-Company Contact, so "
                    "{receiver} would not know who billed it. Set one on the {sender} company form.",
                    receiver=receiver.name, sender=sender.name,
                ),
            )
            return
        await self._intercompany_build_mirror(sender, receiver)

    async def _intercompany_build_mirror(self, sender, receiver):
        """Write the receiving company's draft document from this posted one.

        Idempotent: an invoice that was cancelled, reset and posted again brings its own
        (cancelled) bill back to draft with the new lines, never a second bill."""
        Link = get_model("IntercompanyDocumentLink")
        FinancialDocument = get_model("FinancialDocument")
        await self.fetch_related("lines", "lines__taxes", "lines__product", "lines__product__product")
        with elevate():
            link = await Link.filter(source=self.id).first()

        source_lines = sorted(self.lines or [], key=lambda line: (line.sequence, line.id))
        problems = []
        line_vals = []
        with elevate(), as_company(receiver.id):
            for line in source_lines:
                vals, problem = await self._intercompany_line_vals(line, receiver)
                line_vals.append(vals)
                if problem:
                    problems.append(problem)

            header = {
                "type": _MIRROR_TYPE[self.type],
                "contact": sender.intercompany_contact_id,
                "company": receiver.id,
                "currency": self.currency_id,
                "date": self.date,
                "reference": self.number,
                "supply_date": self.supply_date,
                "supply_end_date": self.supply_end_date,
                "incoterm": self.incoterm_id,
                "user": None,
            }
            mirror = None
            if link and link.mirror_id:
                mirror = await FinancialDocument.filter(id=link.mirror_id).first()
            if mirror is not None and mirror.state == "Posted":
                return mirror  # already in the receiving company's books
            if mirror is not None:
                if mirror.state == "Cancelled":
                    await mirror.reset()
                await mirror.fetch_related("lines")
                old = [line.id for line in (mirror.lines or [])]
                await mirror.update(**{k: v for k, v in header.items() if k not in ("type", "company")})
                if old:
                    await mirror.update(lines=[["delete", old]])
            else:
                mirror = (await FinancialDocument.create(**header))[0]
            if line_vals:
                await mirror.update(lines=[["create", vals] for vals in line_vals])

        with elevate():
            if link and link.mirror_id == mirror.id:
                await link.update(mirror_number=None, source_number=self.number)
            else:
                # A link names documents of two companies, and an update re-reads what it
                # points at from one of them; a changed counterpart is a new link instead.
                if link:
                    await link.delete()
                await Link.create(source=self.id, mirror=mirror.id, source_company=sender.id,
                                  mirror_company=receiver.id, source_number=self.number)

        note = t("Created from {document}, which {company} posted.", document=self.number, company=sender.name)
        if problems:
            note = note + "\n" + "\n".join(problems)
        await self._intercompany_note(mirror, note)
        return mirror

    async def _intercompany_line_vals(self, line, receiver):
        """One line of the receiving company's document, and why it differs, if it does.

        Runs with the receiving company in force. The product is carried when the receiving
        company may buy it; its taxes and account then follow from that company's own rules.
        A product the receiving company cannot use becomes a described line on its default
        expense account, and says so."""
        vals = {"sequence": line.sequence, "display_type": line.display_type, "description": line.description}
        if line.display_type != "Product":
            return vals, None
        unit_price, discount = await get_model("IntercompanyDocumentLink").net_price(line)
        vals.update(quantity=line.quantity, uom=line.uom_id, unit_price=unit_price, discount=discount)
        variant = line.product
        template = variant.product if variant else None
        if template is not None and template.company_id in (None, receiver.id) and template.purchase_allowed:
            vals["product"] = variant.id
            return vals, None
        account = await get_model("Account").resolve_role("default_expense", company_id=receiver.id, required=False)
        vals["account"] = account.id if account else None
        if template is None:
            return vals, None
        return vals, t(
            "“{product}” was entered as a description: {company} cannot buy this product. "
            "Check the account and taxes on that line.",
            product=template.name, company=receiver.name,
        )

    async def _intercompany_cancel_mirror(self):
        """Cancel the bill this invoice created, wherever it has got to."""
        with elevate():
            link = await get_model("IntercompanyDocumentLink").filter(source=self.id).first()
        if not link or not link.mirror_id:
            return
        with elevate(), as_company(link.mirror_company_id):
            mirror = await get_model("FinancialDocument").filter(id=link.mirror_id).first()
            if mirror is None or mirror.state == "Cancelled":
                return
            await mirror.cancel()
        with elevate():
            sender = await get_model("Company").filter(id=self.company_id).first()
        await self._intercompany_note(
            mirror,
            t("Cancelled because {company} cancelled {document}.", company=sender.name, document=self.number),
        )

    async def _intercompany_note(self, document, body):
        """A note on a document's messages, written for the company that keeps it."""
        with elevate():
            await get_model("Message").create_message(
                body=body,
                subject=t("Inter-company"),
                author=None,
                message_type="Note",
                model="FinancialDocument",
                document=document.id,
                contacts=[],
                attachments=[],
            )

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_open_intercompany_document(self):
        """Open the counterpart in the other company's books."""
        Link = get_model("IntercompanyDocumentLink")
        with elevate():
            link = await Link.filter(Q(source=self.id) | Q(mirror=self.id)).first()
        if not link:
            raise UserError(t("This document has no counterpart in another company."))
        other_id = link.mirror_id if link.source_id == self.id else link.source_id
        other_company_id = link.mirror_company_id if link.source_id == self.id else link.source_company_id
        other = await get_model("FinancialDocument").filter(id=other_id).first() if other_id else None
        if other is None:
            with elevate():
                company = await get_model("Company").filter(id=other_company_id).first()
            raise UserError(
                t(
                    "That document belongs to {company}. Select {company} in the company switcher to open it.",
                    company=company.name if company else "",
                )
            )
        return await other.open_form_action()

