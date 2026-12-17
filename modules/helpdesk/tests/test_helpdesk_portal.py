# SPDX-License-Identifier: Apache-2.0
"""Helpdesk Phase 6 — customer portal: the trust-critical Note-vs-Message gate and automatic
reopen on a customer reply within the window. (CSAT lives in the helpdesk_csat add-on.)

The Note leak is the single most damaging bug in a helpdesk (an internal note reaching the
customer), so it is tested adversarially against the portal render path.
"""

import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now


class _JsonRequest:
    """Stand-in for the parts of Request the new-ticket handlers read: query params for the
    GET, and an awaitable `json()` for the POST (the form is an island, so the POST carries
    a JSON body rather than form fields)."""

    def __init__(self, payload: dict | None = None, path: str = "/portal/tickets/new"):
        self.query_params = {}
        self.url = SimpleNamespace(path=path)
        self._payload = payload if payload is not None else {}

    async def json(self):
        return self._payload


class HelpdeskPortalBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _contact(self, name):
        return (await get_model("Contact").create(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@x.com"))[0]

    async def _ticket(self, contact, **vals):
        vals.setdefault("name", "Portal ticket")
        vals.setdefault("team", self.team)
        vals["contact"] = contact
        return (await get_model("HelpdeskTicket").create(**vals))[0]

    async def _reload(self, ticket):
        return await get_model("HelpdeskTicket").filter(id=ticket.id).first()

    async def _msg(self, ticket, author, message_type="Message", content="hi"):
        return (await get_model("Message").create(
            content=content,
            author=author,
            message_type=message_type,
            model="HelpdeskTicket",
            document=ticket.id,
        ))[0]


class TestNoteVisibilityGate(HelpdeskPortalBase):
    """Internal Notes must NEVER reach a portal user — render path is hard-gated to
    message_type='Message'."""

    async def test_portal_user_never_sees_notes(self):
        from fullfinity.modules.portal.routes.portal import PortalController

        customer = await self._contact("cust")
        agent_contact = await self._contact("agent")
        ticket = await self._ticket(customer)

        # Customer's own public message, an agent public reply, and an internal note.
        await self._msg(ticket, customer, "Message", "customer question")
        await self._msg(ticket, agent_contact, "Note", "INTERNAL: customer is on free plan")
        # An agent public reply addressed to the customer (recipient = customer).
        public_reply = await self._msg(ticket, agent_contact, "Message", "agent public reply")
        await public_reply.update(contacts=[["link", customer.id]])

        ctrl = PortalController(request=None)
        msgs = await ctrl._get_document_messages("HelpdeskTicket", ticket.id, True, customer)

        types = {m.message_type for m in msgs}
        self.assertNotIn("Note", types, "internal Note leaked to portal user")
        self.assertNotIn("Tracking", types)
        contents = {m.content for m in msgs}
        self.assertIn("customer question", contents)
        self.assertNotIn("INTERNAL: customer is on free plan", contents)

    async def test_an_internal_user_sees_the_same_customer_thread(self):
        """The gate is on the PAGE, not on who is reading it.

        This used to assert the opposite — that an internal user opening a portal document
        got the full thread, notes included. That made the portal render path show two
        different conversations depending on the reader, and the internal one was the
        customer's page with private material spliced into it. An agent who wants the notes
        has the ticket's own messages in the backend; what the portal URL shows is what the
        customer sees, which is also the only version safe to put on a screen the customer
        might be looking at.
        """
        from fullfinity.modules.portal.routes.portal import PortalController

        customer = await self._contact("cust2")
        agent_contact = await self._contact("agent2")
        ticket = await self._ticket(customer)
        await self._msg(ticket, customer, "Message", "q")
        await self._msg(ticket, agent_contact, "Note", "note")

        ctrl = PortalController(request=None)
        msgs = await ctrl._get_document_messages("HelpdeskTicket", ticket.id, False, None)

        types = {m.message_type for m in msgs}
        self.assertNotIn("Note", types, "an internal note reached the portal render path")
        # Asserted so the check above cannot pass by returning nothing at all.
        self.assertIn("Message", types)
        self.assertEqual({m.content for m in msgs}, {"q"})


class TestReopenOnCustomerReply(HelpdeskPortalBase):
    async def test_customer_reply_within_window_reopens(self):
        customer = await self._contact("cust3")
        ticket = await self._ticket(customer)
        await ticket.action_close()
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close)

        # A customer public reply lands on the ticket → auto-reopen (closed just now).
        await self._msg(ticket, customer, "Message", "actually, still broken")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertFalse(ticket.stage.is_close, "ticket should reopen on a customer reply in-window")

    async def test_customer_reply_after_window_stays_closed(self):
        customer = await self._contact("cust4")
        ticket = await self._ticket(customer)
        await ticket.action_close()
        # Push the close back beyond the default 7-day window.
        await ticket.update(closed_at=utc_now() - timedelta(days=30))

        await self._msg(ticket, customer, "Message", "late reply")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close, "out-of-window reply must not reopen")

    async def test_agent_reply_does_not_reopen(self):
        customer = await self._contact("cust5")
        agent_contact = await self._contact("agent5")
        ticket = await self._ticket(customer)
        await ticket.action_close()

        await self._msg(ticket, agent_contact, "Message", "internal followup as message")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close, "an agent reply must not reopen a closed ticket")


class TestDefaultTeamResolution(HelpdeskPortalBase):
    """A blank Default Team must RESOLVE, not raise — a fresh signup has nobody in
    Settings yet, and both submission doors depend on this answering."""

    async def test_resolves_with_nothing_configured(self):
        team = await get_model("HelpdeskTeam").resolve_default()
        self.assertIsNotNone(team, "an unset Default Team must still resolve to a team")

    async def test_configured_team_wins(self):
        from fullfinity.engine.base import set_param

        Team = get_model("HelpdeskTeam")
        chosen = (await Team.create(name=f"Escalations {uuid.uuid4().hex[:6]}"))[0]
        await set_param("helpdesk_default_team", str(chosen.id))
        try:
            self.assertEqual((await Team.resolve_default()).id, chosen.id)
        finally:
            await set_param("helpdesk_default_team", "")

    async def test_stale_setting_falls_back_instead_of_raising(self):
        """A setting pointing at a deleted team must degrade to the fallbacks, not take
        down the only way a customer can reach support."""
        from fullfinity.engine.base import set_param

        Team = get_model("HelpdeskTeam")
        doomed = (await Team.create(name=f"Temp {uuid.uuid4().hex[:6]}"))[0]
        await set_param("helpdesk_default_team", str(doomed.id))
        await doomed.delete()
        try:
            self.assertIsNotNone(await Team.resolve_default())
        finally:
            await set_param("helpdesk_default_team", "")

    async def test_install_ships_a_team_so_the_last_fallback_lands(self):
        """The reason the resolver can promise an answer: `data/` ships a Support team on
        every install, demo or not."""
        shipped = await get_model("HelpdeskTeam").filter(identifier="helpdesk_team_support").first()
        self.assertIsNotNone(shipped, "helpdesk must ship a default team in data/")


class TestPortalTicketCreation(HelpdeskPortalBase):
    """The portal's own "raise a ticket" door. The gap this covers: the portal listed a
    customer's tickets but gave them no way to open one, so the only self-service route in
    was the logged-OUT /support/new form — which matches people by a typed-in email and so
    files against a lookalike contact instead of the account they are signed into."""

    async def _portal_controller(self):
        from fullfinity.modules.portal.routes.portal import PortalController

        return PortalController(request=None)

    async def test_portal_action_declares_a_create_url(self):
        """The button the customer clicks — without this the page exists but is unreachable."""
        action = await get_model("PortalAction").filter(identifier="portal_tickets").first()
        self.assertIsNotNone(action, "helpdesk must publish tickets to the portal")
        self.assertTrue(action.create_url, "Support must offer a way to raise a ticket")

    async def test_creatable_type_survives_empty_nav_filter(self):
        """A customer with zero tickets must KEEP the Support entry — the button lives on
        that list page, so hiding it at zero records hides the only route to it, in exactly
        the state (no tickets yet) where it matters most."""
        ctrl = await self._portal_controller()
        documents = await ctrl._get_portal_documents()
        tickets = {s: c for s, c in documents.items() if c["model"] == "HelpdeskTicket"}
        self.assertTrue(tickets, "tickets must be a portal document type")

        # A contact with no tickets at all.
        stranger = await self._contact("stranger")
        from fullfinity.modules.portal.utils.sections import section_is_offered

        sections = await ctrl.portal_sections(
            {"user": None, "contact_ids": [stranger.id], "documents": tickets})
        offered = {s["key"] for s in sections if section_is_offered(s)}
        self.assertEqual(
            offered, {f"documents:{slug}" for slug in tickets},
            "a type with a create_url must stay in the nav with nothing in it",
        )

    async def test_portal_user_may_not_create_tickets_directly(self):
        """The form is the ONLY door: the customer's group stays read-only on tickets, so a
        hand-rolled POST to the generic API can't open one on someone else's behalf."""
        access = await get_model("ModelAccess").filter(
            identifier="helpdesk_ticket_access_portal"
        ).first()
        self.assertIsNotNone(access)
        self.assertFalse(access.create_perm, "portal group must not hold create on tickets")
        self.assertFalse(access.write_perm, "portal group must not hold write on tickets")

    async def test_ticket_is_filed_against_the_signed_in_contact(self):
        """The values the ROUTE controls, asserted on the record it builds: the customer's
        own contact (never an emailed claim), the Portal channel, and the team's company
        rather than the customer's — that is whose record rules the agents read by."""
        customer = await self._contact("portal-raiser")
        team = await get_model("HelpdeskTeam").resolve_default(contact=customer)
        self.assertIsNotNone(team)

        ticket = (await get_model("HelpdeskTicket").create(
            name="Printer is offline",
            description="It stopped after the update.",
            contact=customer,
            email=customer.email,
            team=team,
            channel="Portal",
            company=team.company_id,
        ))[0]

        ticket = await self._reload(ticket)
        await ticket.fetch_related("contact", "stage")
        self.assertEqual(ticket.contact.id, customer.id)
        self.assertEqual(ticket.email, customer.email)
        self.assertEqual(ticket.channel, "Portal")
        self.assertEqual(ticket.company_id, team.company_id)
        self.assertIsNotNone(ticket.stage, "a raised ticket must land in the first stage")
        self.assertFalse(ticket.stage.is_close, "a new ticket must not start closed")

    async def test_raised_ticket_is_visible_to_its_raiser_in_the_portal(self):
        """End of the loop: the ticket the customer just opened is one their portal list
        actually returns. A ticket filed somewhere they can't read it is not a fix."""
        ctrl = await self._portal_controller()
        customer = await self._contact("portal-reader")
        ticket = await self._ticket(customer, name="Raised from the portal", channel="Portal")

        documents = await ctrl._get_portal_documents()
        doc_config = next(c for c in documents.values() if c["model"] == "HelpdeskTicket")
        contact_ids = await ctrl._get_contact_ids_for_portal(customer)
        found = await ctrl._scoped_document_query(doc_config, contact_ids).all()

        self.assertIn(ticket.id, [t.id for t in found])

    async def test_another_customers_ticket_stays_invisible(self):
        """The same query, from the other side — raising must not widen what a customer
        can read."""
        ctrl = await self._portal_controller()
        mine = await self._contact("mine")
        theirs = await self._contact("theirs")
        their_ticket = await self._ticket(theirs, name="Not yours", channel="Portal")

        documents = await ctrl._get_portal_documents()
        doc_config = next(c for c in documents.values() if c["model"] == "HelpdeskTicket")
        contact_ids = await ctrl._get_contact_ids_for_portal(mine)
        found = await ctrl._scoped_document_query(doc_config, contact_ids).all()

        self.assertNotIn(their_ticket.id, [t.id for t in found])


class TestReopenIsGuardedAtTheModel(HelpdeskPortalBase):
    """`action_reopen` is in the portal's `allowed_actions`, and that allowlist is ALL the
    POST route checks — a button's `visible:` gate decides what is drawn, not what the route
    accepts. So the state guard has to live on the method."""

    async def test_reopening_an_open_ticket_does_nothing(self):
        customer = await self._contact("reopen-open")
        ticket = await self._ticket(customer)
        await ticket.fetch_related("stage")
        original_stage_id = ticket.stage_id

        # Move it forward the way an agent triaging would, then hand-post a reopen.
        Stage = get_model("HelpdeskStage")
        later = await Stage.filter(is_close=False).order_by("sequence DESC").first()
        if later and later.id != original_stage_id:
            await ticket.update(stage=later)
            ticket = await self._reload(ticket)

            await ticket.action_reopen()

            ticket = await self._reload(ticket)
            self.assertEqual(
                ticket.stage_id, later.id,
                "reopening an already-open ticket dragged it back to the first stage, "
                "silently undoing the agent's triage",
            )

    async def test_reopening_a_closed_ticket_still_works(self):
        """The guard must not break the thing the button is actually for."""
        customer = await self._contact("reopen-closed")
        ticket = await self._ticket(customer)
        await ticket.action_close()
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close)

        await ticket.action_reopen()

        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertFalse(ticket.stage.is_close, "a closed ticket must still reopen")


class TestPortalTicketRoutes(HelpdeskPortalBase):
    """Drive the REAL new-ticket handlers, not their ingredients.

    Everything above asserts pieces the route uses; this asserts the route. It matters
    because the riskiest part of this feature is invisible to a unit test: the handlers
    live on a controller that reaches `_render_portal_page` / `_get_portal_documents` /
    `portal_sections` through `__inherit__` composition. Get that wrong and the module
    imports fine, the tests above still pass, and the page 404s the first time a customer
    clicks the button — which is exactly what happened here on the first attempt
    (`__inherit__ = "portal"`, a base that does not exist; the engine now refuses to
    compose that — see core's test_controller_inherit_base_exists).

    The routes are tested with raising OPEN: who may raise a ticket is
    `HelpdeskTicket.portal_raise_refusal`, which an add-on may restrict (fullfinity.com's
    restricts it to paying customers), and that is not what these tests are about. The one
    test of the refusal sets its own answer.
    """

    async def setUp(self):
        await super().setUp()
        from unittest import mock

        async def open_to_all(_contact):
            return None

        patcher = mock.patch.object(get_model("HelpdeskTicket"), "portal_raise_refusal", staticmethod(open_to_all))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _composed_portal_controller(self):
        """An instance of the COMPOSED portal controller — helpdesk's routes merged onto
        the portal's helpers — with the page render reduced to the content block, the same
        way the portal's own render smoke test does it (the web/theme wrapper needs a full
        web request context and isn't what's under test here).
        """
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db
        from fullfinity.engine.module_registry import get_module_load_order
        from fullfinity.engine.base import elevate
        from fullfinity.modules.portal.routes.portal import build_portal_jinja_env

        # From the Module TABLE, not get_installed_modules(): that reads an in-process cache
        # which is unpopulated for an ephemeral test database and falls back to {"core"} —
        # composing against that would assert on a helpdesk-less MRO and pass for the wrong
        # reason. (The portal's own composition test documents the same trap.)
        with elevate():
            records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}
        self.assertIn("helpdesk", installed, "helpdesk is not installed — nothing to assert")
        self.assertIn("portal", installed, "portal is not installed — nothing to assert")

        # A throwaway composition key, for the reason the portal's own test gives: evicting
        # the real entry would hand the next caller a recomposition it never asked for.
        probe = f"{self.env.db_name}__ticket_route_probe"
        try:
            # "web" is the ONE base controller every web surface composes into — the portal
            # is itself an extension of it, so there is no separate "portal" composition to
            # ask for. Getting this wrong is not a loud failure: an extension naming a base
            # that nobody declared is silently never composed.
            # With the load order, as the server does: it is what puts a dependant module's
            # override ahead of the one it extends. Without it the order is arbitrary.
            composed = compose_controllers_for_db(probe, installed, get_module_load_order()).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)

        self.assertIsNotNone(composed, "no composed 'web' controller")
        self.assertTrue(
            hasattr(composed, "_render_portal_page"),
            "the portal's own methods are not on the composed controller — the helpers "
            "these routes call would be unreachable",
        )
        self.assertTrue(
            hasattr(composed, "portal_ticket_new"),
            "helpdesk's new-ticket routes are not on the composed controller, so the page "
            "would 404. This is the failure mode __inherit__ gets silently wrong: naming a "
            "base that no class declares drops the routes with no error anywhere.",
        )

        controller = composed()

        async def _render_content_only(request, content_block_id, portal_context):
            macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
            content = controller._get_block_content(await controller._get_portal_block(content_block_id))
            self.assertTrue(
                content.strip(),
                f"WebBlock '{content_block_id}' is empty or unregistered — the template is "
                "not reaching the database, so the page would render blank",
            )
            template = build_portal_jinja_env().from_string(macros + "\n" + content)
            return template.render(now=utc_now(), **portal_context)

        controller._render_portal_page = _render_content_only
        return controller

    async def _portal_customer(self):
        """A real core_portal user linked to a contact — the caller these routes are for."""
        Contact = get_model("Contact")
        User = get_model("User")
        Group = get_model("Group")

        contact = (await Contact.create(name=f"Ticket Raiser {uuid.uuid4().hex[:6]}"))[0]
        email = f"raiser-{uuid.uuid4().hex[:8]}@test.fullfinity"
        await User.create(name="Ticket Raiser", email=email, state="Activated", contact=contact)
        user = await User.filter(email__eq=email).first()
        portal_group = await Group.filter(identifier__eq="core_portal").first()
        self.assertIsNotNone(portal_group, "core_portal group is missing")
        # `set`, not `link`: a new user starts from the Default User Template, which
        # includes core_internal — and the portal reads anyone internal as STAFF, so a
        # linked-on portal group leaves a hybrid account that skips contact scoping
        # entirely. The fixture then believes it is a customer and is not one.
        await user.update(groups=[["set", [portal_group.id]]], contact=contact)
        await user.fetch_related("contact")
        # User.create has historically discarded the contact it was handed and minted a
        # fresh one; without this the ticket would be filed against a different contact and
        # every assertion below would pass over the wrong record.
        self.assertEqual(user.contact_id, contact.id, "portal user is not linked to its contact")
        return user, contact

    async def test_get_renders_the_form_island(self):
        user, _contact = await self._portal_customer()
        self.act_as(user)
        controller = await self._composed_portal_controller()

        html = await controller.portal_ticket_new(_JsonRequest())

        self.assertIsInstance(html, str)
        self.assertTrue(html.strip(), "the new-ticket page rendered empty")
        # The island is the form. Asserting the mount + its props is what proves the page is
        # usable — an island whose props never reached the DOM renders an empty box, which
        # looks identical to a working page in any test that only checks the page rendered.
        self.assertIn('data-component="HelpdeskTicketForm"', html, "the form island is not mounted")
        self.assertIn("data-props=", html, "the island mounted with no props")
        self.assertIn("/portal/tickets/new", html, "the island was not told where to post")
        self.assertIn("Subject", html, "the island's labels did not reach it")

    async def test_post_creates_the_ticket_and_returns_its_thread(self):
        user, contact = await self._portal_customer()
        self.act_as(user)
        controller = await self._composed_portal_controller()

        subject = f"Portal raised {uuid.uuid4().hex[:6]}"
        response = await controller.portal_ticket_create(
            _JsonRequest({
                "name": subject,
                "description": "The thing does not work.",
                "priority": "High",
            })
        )

        ticket = await get_model("HelpdeskTicket").filter(name=subject).first()
        self.assertIsNotNone(ticket, "the POST did not create a ticket")
        await ticket.fetch_related("contact", "team")
        self.assertEqual(ticket.contact.id, contact.id, "filed against the wrong contact")
        self.assertEqual(ticket.channel, "Portal")
        self.assertEqual(ticket.priority, "High")
        self.assertIsNotNone(ticket.team, "a ticket must land on a queue")

        # The destination is HANDED BACK, not redirected to: fetch() follows a 303
        # transparently, so a redirect would give the island the thread page's HTML instead
        # of telling it where to send the customer.
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.body)
        self.assertTrue(body.get("ok"))
        self.assertIn(str(ticket.id), body.get("redirect", ""))

    async def test_post_rejects_an_invented_priority_instead_of_trusting_it(self):
        """A hand-posted value must be dropped, not written — the island is a door, not a
        pipe to the model, and nothing stops someone posting this route directly."""
        user, _contact = await self._portal_customer()
        self.act_as(user)
        controller = await self._composed_portal_controller()

        subject = f"Bogus priority {uuid.uuid4().hex[:6]}"
        await controller.portal_ticket_create(
            _JsonRequest({
                "name": subject,
                "description": "x",
                "priority": "Drop everything",
            })
        )

        ticket = await get_model("HelpdeskTicket").filter(name=subject).first()
        self.assertIsNotNone(ticket)
        self.assertNotEqual(ticket.priority, "Drop everything")
        self.assertIn(ticket.priority, ["Low", "Medium", "High", "Urgent"])

    async def test_post_without_a_subject_is_refused_against_that_field(self):
        """A refused submission answers in JSON naming the offending field, so the island can
        put the message under that control. Nothing is re-rendered and nothing the customer
        typed is round-tripped — it never left the browser."""
        user, _contact = await self._portal_customer()
        self.act_as(user)
        controller = await self._composed_portal_controller()

        typed = "I have been typing this for ten minutes"
        response = await controller.portal_ticket_create(
            _JsonRequest({"name": "", "description": typed})
        )

        self.assertEqual(response.status_code, 422, "a refusal must read as a client error")
        body = json.loads(response.body)
        self.assertEqual(body.get("field"), "name", "the message must name the field at fault")
        self.assertTrue(body.get("error"), "a refusal must carry a message the island can show")

    async def test_post_with_no_body_is_refused_rather_than_raising(self):
        """The route is reachable without the island, so a bodyless POST must come back as a
        refusal, not a 500."""
        user, _contact = await self._portal_customer()
        self.act_as(user)
        controller = await self._composed_portal_controller()

        response = await controller.portal_ticket_create(_JsonRequest(None))

        self.assertEqual(response.status_code, 422)
        self.assertEqual(json.loads(response.body).get("field"), "name")

    async def test_a_user_with_no_contact_is_refused(self):
        """Nobody to file against — refused rather than filed against a blank."""
        from fullfinity.engine.exceptions import AccessError

        User = get_model("User")
        email = f"contactless-{uuid.uuid4().hex[:8]}@test.fullfinity"
        await User.create(name="Contactless", email=email, state="Activated")
        user = await User.filter(email__eq=email).first()
        await user.update(contact=None)
        self.act_as(user)
        controller = await self._composed_portal_controller()

        with self.assertRaises(AccessError):
            await controller.portal_ticket_new(_JsonRequest())

    async def test_a_refusal_from_the_model_closes_every_door(self):
        """`HelpdeskTicket.portal_raise_refusal` is the one answer to "may this customer ask for
        help". Whatever it refuses, the navigation, the list's button, the form and the create
        route must all refuse — a button hidden while the route stays open is no gate."""
        from unittest import mock

        user, contact = await self._portal_customer()
        self.act_as(user)
        controller = await self._composed_portal_controller()
        reason = "Support is included with a support contract."

        async def refuse(_contact):
            return reason

        with mock.patch.object(get_model("HelpdeskTicket"), "portal_raise_refusal", staticmethod(refuse)):
            documents = await controller._get_portal_documents()
            [config] = [c for c in documents.values() if c["model"] == "HelpdeskTicket"]
            self.assertEqual(config["create_url"], "")
            self.assertFalse(config["always_visible"])
            self.assertEqual(config["create_refusal"], reason)

            form = await controller.portal_ticket_new(_JsonRequest())
            self.assertEqual(form.status_code, 303, "the form opened for a refused customer")

            response = await controller.portal_ticket_create(_JsonRequest({"name": "Help", "description": "Please"}))
            self.assertEqual(response.status_code, 403)
            self.assertEqual(json.loads(response.body)["error"], reason)

        self.assertFalse(
            await get_model("HelpdeskTicket").filter(contact=contact.id).exists(),
            "the refused request was filed anyway",
        )
