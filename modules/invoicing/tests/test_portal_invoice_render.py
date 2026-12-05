# SPDX-License-Identifier: Apache-2.0
"""
How an invoice RENDERS on the customer portal.

Lives in invoicing, not portal: `portal` depends only on `core`, so a test that
reaches for FinancialDocument belongs on this side of the dependency. What it
exercises is the shared portal render path — these are the invoice-shaped cases
that path got wrong.
"""

import re
from datetime import datetime
from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import elevate, get_model
from fullfinity.modules.portal.routes.portal import PortalController, build_portal_jinja_env
from fullfinity.engine.utils import utc_now


class _PortalRequest:
    """The parts of Request the portal handlers actually read."""

    def __init__(self):
        self.query_params = {}
        self.url = SimpleNamespace(path="/portal")


class _PortalRenderBase(TestCase):
    def _make_controller(self):
        """A controller whose page render is reduced to the portal content block —
        the macros plus the detail template, without the web/theme wrapper (which
        needs a full web request context). Patched on the instance so the
        route-registering Controller metaclass is not triggered by subclassing.
        """
        controller = PortalController()

        async def _render_content_only(request, content_block_id, portal_context):
            macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
            content = controller._get_block_content(await controller._get_portal_block(content_block_id))
            template = build_portal_jinja_env().from_string(macros + "\n" + content)
            return template.render(now=utc_now(), **portal_context)

        controller._render_portal_page = _render_content_only
        return controller

    async def _invoice_slug(self, controller):
        documents = await controller._get_portal_documents()
        self.assertTrue(documents, "no active PortalAction records — nothing to render")
        return next(s for s, c in documents.items() if c["model"] == "FinancialDocument")


class TestPortalInvoiceRender(_PortalRenderBase):

    async def test_section_and_note_lines_render_as_structure_not_zero_priced_items(self):
        """A Section/Note line is a heading or an aside — not a product given away free.

        The portal line table pushed EVERY line through the product columns, so a
        section rendered as a row reading "Workstations  1.00  $0.00  $0.00", sitting
        among the real items and reading as a free line. The PDF templates have always
        branched on `display_type`; the portal renderer never fetched the field at all.

        Asserts the row's SHAPE (one spanning cell), not merely that the text is
        present: the broken output contains the section text too, so a containment
        check passes against it.
        """
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        with elevate():
            invoice = await (
                FinancialDocument.filter(type="Customer Invoice", lines__isnull=False)
                .order_by("id ASC")
                .first()
            )
            if not invoice:
                self.skipTest("no demo customer invoice with lines to render")
            # A posted document takes no new lines; this render check only needs the
            # section and note in place, so add them as a draft and restore its state.
            posted_state = invoice.state
            await FinancialDocument.filter(id=invoice.id).update(state="Draft")
            await FinancialDocumentLine.create(
                financial_document=invoice.id, display_type="Section", description="Workstations"
            )
            await FinancialDocumentLine.create(
                financial_document=invoice.id,
                display_type="Note",
                description="Delivered in two batches.",
            )
            await FinancialDocument.filter(id=invoice.id).update(state=posted_state)

        slug = await self._invoice_slug(controller)
        html = await controller.portal_document_detail(_PortalRequest(), slug, invoice.id)

        table = re.search(r'<div[^>]*class="portal-items".*?</table>', html, re.S)
        self.assertIsNotNone(table, "invoice lines table did not render")
        rows = re.findall(r"<tr\b.*?</tr>", table.group(0), re.S)

        for text, kind in (("Workstations", "section"), ("Delivered in two batches.", "note")):
            matching = [row for row in rows if text in row]
            self.assertEqual(
                len(matching), 1, f"expected exactly one row carrying the {kind} text {text!r}"
            )
            row = matching[0]
            self.assertIn(
                f"portal-item-{kind}",
                row,
                f"the {kind} line rendered as an ordinary item row: {row!r}",
            )
            self.assertEqual(
                len(re.findall(r"<td\b", row)),
                1,
                f"the {kind} line still renders through the product columns, printing "
                f"empty quantity/price cells beside it: {row!r}",
            )
            self.assertIn("colspan=", row, f"the {kind} row does not span the table")

    async def test_invoice_detail_states_whether_it_has_been_paid(self):
        """A customer can tell a settled invoice from an outstanding one.

        The portal showed only `state` — "Posted", a bookkeeping term that is identical
        on a fully-paid and a wholly-unpaid invoice. The single hint was a "$0.00" in
        Amount Due, which reads as missing data rather than "nothing to pay".
        """
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        FinancialDocument = get_model("FinancialDocument")
        with elevate():
            invoice = await (
                FinancialDocument.filter(type="Customer Invoice", state="Posted")
                .order_by("id ASC")
                .first()
            )
            if not invoice:
                self.skipTest("no posted customer invoice in demo data")
            status = invoice.payment_status

        self.assertIn(
            status,
            ("Unpaid", "Partially Paid", "Paid"),
            "payment_status gained a value the portal view has no colour for",
        )

        slug = await self._invoice_slug(controller)
        html = await controller.portal_document_detail(_PortalRequest(), slug, invoice.id)

        # The badge ELEMENT, not the bare word: "Paid" is a substring of "Unpaid" and
        # of "Partially Paid", and those words also appear in surrounding copy.
        badge = re.search(
            r'<span[^>]*class="portal-badge portal-badge-(?:green|orange|red)">'
            + re.escape(status)
            + r"</span>",
            html,
        )
        self.assertIsNotNone(
            badge,
            f"the invoice page never states its payment status ({status!r}) — a paid "
            "invoice is indistinguishable from an unpaid one",
        )

    async def test_totals_block_shows_every_declared_total_not_just_the_tax_breakdown(self):
        """The line table's totals block prints Subtotal and Total, not the tax alone.

        Only a *breakdown* total (the per-tax expansion) carries a `breakdown` key; an
        ordinary one has no such key at all. The template branched on
        `total.breakdown is not none` — and in Jinja an UNDEFINED attribute is not none,
        so every ordinary total took the breakdown branch, iterated the undefined, and
        emitted nothing. Subtotal and Total disappeared from every portal document
        (quote, order, invoice, purchase order) leaving a lone tax line under the table,
        which is also why the block looked washed out: the one row left was the muted one.

        Asserts on the rendered ROWS, so a totals block that renders the labels somewhere
        else on the page cannot satisfy it.
        """
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()

        FinancialDocument = get_model("FinancialDocument")
        with elevate():
            invoice = await (
                FinancialDocument.filter(type="Customer Invoice", lines__isnull=False)
                .order_by("id ASC")
                .first()
            )
            if not invoice:
                self.skipTest("no demo customer invoice with lines to render")

        slug = await self._invoice_slug(controller)
        html = await controller.portal_document_detail(_PortalRequest(), slug, invoice.id)

        block = re.search(r'<div[^>]*class="portal-list-totals".*?</div>\s*</div>', html, re.S)
        self.assertIsNotNone(block, "the line table rendered no totals block at all")
        labels = re.findall(
            r'<span class="portal-list-total-label">\s*(.*?)\s*</span>', block.group(0), re.S
        )

        for label in ("Subtotal", "Total"):
            self.assertIn(
                label,
                labels,
                f"the totals block is missing its {label} row — rendered rows: {labels!r}",
            )
        # The final row is the one the customer reads as the amount; it must be marked so
        # it gets the rule above it and the heavier ink.
        self.assertIn(
            "portal-list-total-final",
            block.group(0),
            "no row is marked as the final total, so the block reads as a flat list",
        )

    async def test_a_section_row_is_not_painted_like_the_column_header(self):
        """A section heading groups the rows under it; it is not a second table header.

        Both were filled with `--portal-band`, so "Workstations" rendered in exactly the
        same band as the "Item / Qty / Unit Price / Amount" header immediately above it
        and read as a repeat of it.
        """
        controller = self._make_controller()
        styles = controller._get_block_content(await controller._get_portal_block("portal_styles"))

        header = re.search(r"\.portal-items th \{([^}]*)\}", styles)
        section = re.search(r"\.portal-items \.portal-item-section td \{([^}]*)\}", styles)
        self.assertIsNotNone(header, "portal-items th rule not found")
        self.assertIsNotNone(section, "portal-item-section rule not found")

        def background(rule):
            found = re.search(r"background:\s*([^;]+)", rule)
            return found.group(1).strip() if found else None

        header_fill = background(header.group(1))
        section_fill = background(section.group(1))

        # Two different ways to satisfy this, and the test has to accept both. Either the
        # two carry DIFFERENT fills, or — as now — neither is filled at all: the band was
        # dropped from both in favour of weight, spacing and a rule. Comparing the raw
        # values alone made "neither is painted" indistinguishable from "both are painted
        # the same", so the design that actually fixed the problem read as the problem.
        self.assertFalse(
            header_fill is not None and section_fill == header_fill,
            "a section row is filled with the same colour as the column header, so it "
            "reads as a second header rather than a group label inside the table",
        )


class TestPortalCreditNoteRender(_PortalRenderBase):
    """A credit note on the portal says it is one (#263). It rendered as a bill: "Invoice
    Details", a Due Date, a red "Unpaid" badge and its amount as "Amount Due" — money the
    customer holds read as money they owe."""

    async def _open_credit_note(self):
        """A posted credit note nothing has used yet, for a demo invoice's customer."""
        FinancialDocument = get_model("FinancialDocument")
        with elevate():
            invoice = await FinancialDocument.filter(
                type="Customer Invoice", state="Posted"
            ).order_by("id ASC").first()
            if not invoice:
                self.skipTest("no posted customer invoice in demo data")
            note = await FinancialDocument.create(
                type="Credit Note", contact=invoice.contact_id, company=invoice.company_id,
                journal=invoice.journal_id, currency=invoice.currency_id,
                date=invoice.date, source_document=invoice.number,
            )
            await note.update(lines=[["create", {"description": "Goodwill credit", "quantity": 1.0,
                                                 "unit_price": 40.0}]])
            await note.post()
            return await FinancialDocument.filter(id=note.id).first()

    def _text(self, html):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))

    async def test_a_credit_note_reads_as_credit_not_as_a_bill(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()
        note = await self._open_credit_note()
        self.assertEqual(note.payment_status, "Unpaid")
        self.assertEqual(note.balance_status, "Credit Available")

        slug = await self._invoice_slug(controller)
        html = await controller.portal_document_detail(_PortalRequest(), slug, note.id)
        text = self._text(html)

        for wording in ("Credit Note Details", "Credit Note Lines", "Credit Note Date", "Credit Available"):
            self.assertIn(wording, text)
        for wording in ("Invoice Details", "Invoice Lines", "Invoice Date", "Due Date", "Amount Due", "Unpaid"):
            self.assertNotIn(wording, text)
        # The kind is named above the number.
        self.assertIsNotNone(re.search(r"Credit Note\s+" + re.escape(note.number), text),
                             "the header does not name the document's kind above its number")
        # The balance badge is not red.
        badge = re.search(r'<span[^>]*class="portal-badge portal-badge-(\w+)">Credit Available</span>', html)
        self.assertIsNotNone(badge, "the credit note's balance badge did not render")
        self.assertNotEqual(badge.group(1), "red")

    async def test_an_invoice_keeps_its_invoice_wording(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()
        FinancialDocument = get_model("FinancialDocument")
        with elevate():
            invoice = await FinancialDocument.filter(
                type="Customer Invoice", state="Posted", lines__isnull=False
            ).order_by("id ASC").first()
            if not invoice:
                self.skipTest("no posted customer invoice in demo data")
        slug = await self._invoice_slug(controller)
        text = self._text(await controller.portal_document_detail(_PortalRequest(), slug, invoice.id))
        for wording in ("Invoice Details", "Invoice Lines", "Amount Due"):
            self.assertIn(wording, text)
        for wording in ("Credit Note Details", "Credit Available"):
            self.assertNotIn(wording, text)

    async def test_the_list_names_the_kind_and_a_credit_is_not_owed(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._make_controller()
        note = await self._open_credit_note()
        slug = await self._invoice_slug(controller)
        request = _PortalRequest()
        request.query_params = {"search": note.number}
        html = await controller.portal_document_list(request, slug)
        row = next((r for r in re.findall(r"<tr\b.*?</tr>", html, re.S)
                    if note.number in r and "<th" not in r), None)
        self.assertIsNotNone(row, "the credit note is not in the portal list")
        self.assertIn("Credit Note", row)
        self.assertIn("Credit Available", row)
        self.assertNotIn("portal-badge-red", row)

    async def test_the_pdf_of_a_credit_note_has_no_due_date(self):
        from fullfinity.engine.reports import generate_pdf_bytes
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        note = await self._open_credit_note()
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back
        content, _fn, _mt = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[note.id])
        text = self._text(content.decode())
        self.assertIn("Credit Note", text)
        self.assertNotIn("Due Date", text)
