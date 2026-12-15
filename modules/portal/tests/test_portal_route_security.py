# SPDX-License-Identifier: Apache-2.0
"""What each portal route will act on, and for whom.

Every route here is reached with a record id and an identifier straight from the URL or the
request body, so each one has to bind what it was handed to what the portal actually
offers on that document:

- a report download renders only a report the document's detail view offers, bound to
  the document's own model;
- signing writes `signed_by`/`signature` and runs the method elevated, so it runs only a
  method the detail view declares as a SIGNATURE button that is currently visible;
- a document type's `global_filter` is parsed by the engine's Q grammar, never executed;
- a payment link / magic link opens exactly the document its token names — for an
  anonymous visitor, who has no ACL of their own to lean on.
"""

from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.exceptions import AccessError, MissingError, UserError
from fullfinity.engine.Q import Q, QParseError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.portal.routes import portal as portal_routes
from fullfinity.modules.portal.routes.portal import PortalController


class _Request:
    def __init__(self, query_params=None):
        self.query_params = query_params or {}
        self.url = SimpleNamespace(path="/portal")


def _view(*nodes):
    return {"detail_view": SimpleNamespace(arch=list(nodes)), "model": "SaleOrder"}


class TestPortalRouteSecurity(TestCase):
    requires_modules = ["online_payment", "sales"]

    def _controller(self):
        """A controller whose page render hands back the context it was given, so a test can
        see which record a route opened without rendering the theme."""
        controller = PortalController()

        async def _capture(request, content_block_id, portal_context):
            return portal_context

        controller._render_portal_page = _capture
        return controller

    async def _invoices(self, count=1):
        with elevate():
            invoices = (
                await get_model("FinancialDocument")
                .filter(type="Customer Invoice")
                .order_by("id ASC")
                .limit(count)
                .all()
            )
        self.assertEqual(len(invoices), count, "demo data has too few customer invoices for this test")
        return invoices

    def _stub_pdf(self):
        """Replace PDF generation with a stub so the test asks only WHICH report is let
        through, not whether WeasyPrint can draw it."""
        rendered = []

        async def _fake(report_id, model, instance_ids):
            rendered.append((report_id, model, list(instance_ids)))
            return b"%PDF-stub", "doc.pdf", "application/pdf"

        original = portal_routes.generate_pdf_bytes
        portal_routes.generate_pdf_bytes = _fake
        self.addCleanup(lambda: setattr(portal_routes, "generate_pdf_bytes", original))
        return rendered

    # ------------------------------------------------------------------ reports

    async def test_report_route_renders_only_the_reports_the_document_offers(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._controller()
        rendered = self._stub_pdf()
        (invoice,) = await self._invoices()

        # The report the invoice detail view offers is served.
        response = await controller.portal_document_report(
            _Request(), "invoices", invoice.id, "financial_document_print"
        )
        self.assertEqual(response.body, b"%PDF-stub")
        self.assertEqual(len(rendered), 1)

        # Another model's report, run against this invoice, is refused.
        with self.assertRaises(AccessError):
            await controller.portal_document_report(_Request(), "invoices", invoice.id, "sale_order_print")

        # A report of the SAME model that the portal does not offer (an internal one) is refused.
        with elevate():
            ReportAction = get_model("ReportAction")
            offered = await ReportAction.filter(identifier="financial_document_print").first()
            await ReportAction.create(
                name="Internal Ledger Dump",
                identifier="test_internal_financial_document_report",
                model=offered.model_id,
                module=offered.module,
            )
        with self.assertRaises(AccessError):
            await controller.portal_document_report(
                _Request(), "invoices", invoice.id, "test_internal_financial_document_report"
            )

        self.assertEqual(len(rendered), 1, "a report the portal does not offer reached the PDF engine")

    async def test_a_portal_customer_downloads_their_invoice_pdf(self):
        """The real renderer, through the route, as a portal customer who owns the invoice.
        A report reads its definition, the letterhead company and the records the document
        points at, none of which a portal customer has an ACL on — so the route renders the
        authorised report elevated, as the emailed link's download does. (The stubbed test
        above runs as an admin, and could not see that every portal download was refused.)"""
        email = "portal_pdf_customer@test.fullfinity"
        contact = (await get_model("Contact").create(name="Portal PDF Customer (test)"))[0]
        portal_group = await get_model("Group").filter(identifier="core_portal").first()
        user = (await get_model("User").create(
            name="Portal PDF Customer", email=email, state="Activated", contact=contact.id))[0]
        # `set`, not `link`: a new user starts from the default template, which includes
        # core_internal, and the portal reads anyone internal as staff.
        await user.update(groups=[["set", [portal_group.id]]])
        (invoice,) = await self._invoices()
        await invoice.update(contact=contact.id)

        controller = self._controller()
        async with self.act_as_role("core_portal", email=email):
            response = await controller.portal_document_report(
                _Request(), "invoices", invoice.id, "financial_document_print")
        self.assertTrue(response.body.startswith(b"%PDF"), "the portal customer's invoice did not render as a PDF")

    # ------------------------------------------------------------------ signing

    async def test_signing_requires_a_declared_visible_signature_button(self):
        controller = PortalController()
        quote = SimpleNamespace(state="Quote")

        # Not declared at all: fails closed (it used to leave the judgement to the method).
        self.assertFalse(controller._signature_action_offered(_view(), quote, "action_reopen"))
        # Declared, but as an ordinary button rather than a signature button.
        plain = {"type": "actionButton", "properties": {"method": "action_pay_online"}}
        self.assertFalse(controller._signature_action_offered(_view(plain), quote, "action_pay_online"))
        # No detail view at all.
        self.assertFalse(controller._signature_action_offered({"detail_view": None}, quote, "action_confirm"))

        sign = {
            "type": "actionButton",
            "properties": {"method": "action_confirm", "modal": "signature", "visible": "Q(state='Quote')"},
        }
        self.assertTrue(controller._signature_action_offered(_view(sign), quote, "action_confirm"))
        self.assertFalse(
            controller._signature_action_offered(_view(sign), SimpleNamespace(state="Confirmed"), "action_confirm"),
            "a declared signature button that is not visible must not be signable",
        )

    async def test_sign_route_refuses_an_allowed_method_that_is_not_a_signature(self):
        """`action_pay_online` is on the invoices allow-list, but it is a Pay button — the
        sign route must not write a signature onto an invoice and run it elevated."""
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._controller()
        (invoice,) = await self._invoices()

        with self.assertRaises(UserError):
            await controller.portal_sign_confirm(
                _Request(), "invoices", invoice.id, {"method": "action_pay_online", "signed_by": "Mallory"}
            )

    # ------------------------------------------------------------------ global_filter

    async def test_global_filter_is_parsed_not_executed(self):
        controller = PortalController()
        self.assertIsInstance(controller._get_filter_q("Q(state__in=['Quote', 'Sent'])"), Q)
        self.assertIsNone(controller._get_filter_q(""))
        with self.assertRaises(QParseError):
            controller._get_filter_q("__import__('os').getcwd()")

    # ------------------------------------------------------------------ payment link

    async def _payment_link(self, **vals):
        (invoice,) = await self._invoices()
        with elevate():
            base = {
                "amount": 10.0,
                "company": invoice.company_id,
                "currency": invoice.currency_id,
                "max_uses": 0,
            }
            base.update(vals)
            return await get_model("PaymentLink").create(**base)

    async def test_payment_link_opens_its_document_for_an_anonymous_visitor(self):
        (invoice,) = await self._invoices()
        link = await self._payment_link(financial_document=invoice.id)
        controller = self._controller()

        async with self.act_as_role("core_public"):
            context = await controller.portal_payment_link_access(
                _Request({"payment_token": link.access_token}), "invoices", invoice.id
            )
        self.assertEqual(context["doc"].id, invoice.id)

        async with self.act_as_role("core_public"):
            with self.assertRaises(AccessError):
                await controller.portal_payment_link_access(
                    _Request({"payment_token": link.access_token + "x"}), "invoices", invoice.id
                )
            with self.assertRaises(AccessError):
                await controller.portal_payment_link_access(_Request({}), "invoices", invoice.id)

    async def test_a_payment_link_used_by_its_payment_still_opens_its_document(self):
        """The payer's return from the gateway lands on the link's document; the payment that
        brought them there must not have closed it. Expired and cancelled links stay shut."""
        (invoice,) = await self._invoices()
        link = await self._payment_link(financial_document=invoice.id, max_uses=1)
        with elevate():
            await link.mark_used()
        self.assertEqual(link.state, "Used")
        self.assertFalse((await link.is_valid())[0])
        controller = self._controller()

        async with self.act_as_role("core_public"):
            context = await controller.portal_payment_link_access(
                _Request({"payment_token": link.access_token}), "invoices", invoice.id
            )
        self.assertEqual(context["doc"].id, invoice.id)

        for state in ("Expired", "Cancelled"):
            closed = await self._payment_link(financial_document=invoice.id, state=state)
            async with self.act_as_role("core_public"):
                with self.assertRaises(AccessError):
                    await controller.portal_payment_link_access(
                        _Request({"payment_token": closed.access_token}), "invoices", invoice.id
                    )

    async def test_payment_link_is_bound_to_its_own_document(self):
        """Binding is checked whoever is asking — run as an admin, whose own ACL would let
        any of these records open, so only the binding can refuse them."""
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._controller()
        first, second = await self._invoices(2)

        # An invoice link cannot open a different invoice.
        link = await self._payment_link(financial_document=first.id)
        with self.assertRaises(AccessError):
            await controller.portal_payment_link_access(
                _Request({"payment_token": link.access_token}), "invoices", second.id
            )

        # A link with no document opens nothing.
        orphan = await self._payment_link()
        with self.assertRaises(AccessError):
            await controller.portal_payment_link_access(
                _Request({"payment_token": orphan.access_token}), "invoices", first.id
            )

        # A link for another MODEL whose id happens to equal this invoice's opens nothing.
        other_model = await self._payment_link(document_model="SaleOrder", document_id=first.id)
        with self.assertRaises(AccessError):
            await controller.portal_payment_link_access(
                _Request({"payment_token": other_model.access_token}), "invoices", first.id
            )

    # ------------------------------------------------------------------ magic link

    async def test_magic_link_stops_opening_a_document_reassigned_to_another_customer(self):
        (invoice,) = await self._invoices()
        PortalAccess = get_model("PortalAccess")
        with elevate():
            access = await PortalAccess.generate_token("FinancialDocument", invoice.id, invoice.contact_id)
            original_contact = invoice.contact_id
            newcomer = (await get_model("Contact").create(name="Reassigned Customer"))[0]
            await get_model("FinancialDocument").filter(id=invoice.id).update(contact=newcomer.id)
        controller = self._controller()

        async with self.act_as_role("core_public"):
            with self.assertRaises(AccessError):
                await controller.portal_magic_link(_Request(), access.token)

        # Handed back, the same link opens it again — the token was never the problem.
        with elevate():
            await get_model("FinancialDocument").filter(id=invoice.id).update(contact=original_contact)
        async with self.act_as_role("core_public"):
            context = await controller.portal_magic_link(_Request(), access.token)
            self.assertEqual(context["doc"].id, invoice.id)


    async def test_magic_link_opens_its_document_for_an_anonymous_visitor(self):
        (invoice,) = await self._invoices()
        PortalAccess = get_model("PortalAccess")
        with elevate():
            access = await PortalAccess.generate_token("FinancialDocument", invoice.id, invoice.contact_id)
            stray = await PortalAccess.generate_token("Currency", invoice.currency_id, invoice.contact_id)
        controller = self._controller()

        async with self.act_as_role("core_public"):
            context = await controller.portal_magic_link(_Request(), access.token)
            self.assertEqual(context["doc"].id, invoice.id)

            with self.assertRaises(AccessError):
                await controller.portal_magic_link(_Request(), access.token[:-1])
            with self.assertRaises(AccessError):
                await controller.portal_magic_link(_Request(), "")
            # A token for a model the portal does not publish opens nothing.
            with self.assertRaises(MissingError):
                await controller.portal_magic_link(_Request(), stray.token)
