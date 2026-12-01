# SPDX-License-Identifier: Apache-2.0
"""How a customer raises a support ticket: the portal, and only the portal.

`/portal/tickets/new` — the signed-in customer. Nothing asks who they are: the contact comes
off their account, so the ticket lands on their existing identity rather than a lookalike
matched by a typed-in address. Rendered through the portal's own layout (hence `__inherit__`),
so it carries the portal's chrome, theme and translations rather than a second look.

**There is deliberately no public, unauthenticated form.** One existed and was removed: it took
a typed email and either created a Contact from unverified input or attached the ticket to an
EXISTING contact with that address — so anyone who knew a customer's email could file tickets
as them, into that customer's own portal thread. It carried no proof-of-work, no rate limit and
no disposable-address check, while the signup flow beside it has all three. Unauthenticated
intake is served by the team's **email alias** instead, where the sender address is real by
construction and ordinary mail filtering already applies.

The form is a **Preact island** posting JSON to the route below, not an HTML form post. The page
is served by us to a signed-in customer, so there is no audience without JavaScript to design
for, and the island buys inline validation and a rejection that keeps what they typed without a
round trip. Labels are translated server-side and handed over as props — `t()` runs in Jinja,
never in the browser. (The CSAT magic-link page lives in the helpdesk_csat add-on.)
"""

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fullfinity.engine.base import Q, env_ctx, elevate, get_model, t, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.exceptions import AccessError, MissingError


class HelpdeskPortalController(Controller):
    _name = "helpdesk_portal"
    # `web`, NOT `portal` — even though the helpers used below (`_render_portal_page`,
    # `_get_portal_documents`, `_nav_documents`, the contact-scoping) are the portal's.
    #
    # There is exactly ONE base controller, `web`; the portal is itself an extension of it
    # (`PortalController.__inherit__ = "web"`), so every web surface composes into a single
    # class per database and the portal's methods are reachable through it. Naming `portal`
    # here registers an extension of a base that does not exist: composition only walks
    # names that some class declared as a base, so the bucket is never consumed, the routes
    # are never merged, and the page 404s — with nothing raised at import, load or compose
    # time. Pinned by TestPortalTicketRoutes, which is what caught it.
    __inherit__ = "web"

    # ------------------------------------------------- raise a ticket from the portal
    async def _portal_raise_refusal(self, doc_config: dict) -> str | None:
        """Tickets answer through `HelpdeskTicket.portal_raise_refusal`, so a module that
        restricts who may ask for help extends the MODEL and is obeyed by the navigation, the
        list page's button and both routes below at once. Every other type is passed on."""
        if doc_config["model"] != "HelpdeskTicket":
            return await super()._portal_raise_refusal(doc_config)
        user = env_ctx.get().user
        await user.fetch_related("contact")
        return await get_model("HelpdeskTicket").portal_raise_refusal(user.contact)

    async def _ticket_portal_config(self) -> tuple[dict, dict]:
        """Our own PortalAction plus the full navigation map, or refuse.

        Found by MODEL rather than by slug: the slug is derived from an identifier a
        deployment can rename, and a renamed identifier must not silently turn this page
        into a 404 — it should still be the tickets page.
        """
        portal_documents = await self._get_portal_documents()
        for doc_config in portal_documents.values():
            if doc_config["model"] == "HelpdeskTicket":
                return doc_config, portal_documents
        # Deactivating the PortalAction is how an install turns the portal's Support
        # section off; the form has to go with it rather than outliving the section
        # it posts into.
        raise MissingError(t("Support requests are not available in the portal."))

    def _priority_choices(self) -> list:
        """The Selection's own choices — so adding a priority to the model offers it on this
        form and passes its validation, with no second list to keep in step."""
        return (
            env_ctx.get().model_registry.get("HelpdeskTicket", {})
            .get("fields", {})
            .get("priority", {})
            .get("choices", [])
        )

    async def _ticket_form_context(self, doc_config: dict, portal_documents: dict) -> dict:
        """Everything the new-ticket page renders from.

        The form itself is an island, so this hands over its props rather than field values:
        the customer's in-progress text lives in the browser and is never round-tripped.
        Labels are resolved through `t()` HERE because the island cannot translate — `t()`
        is a server-side helper reading the request's language, and there is no dictionary
        in the browser to look one up in.
        """
        env = env_ctx.get()
        user = env.user
        contact_ids = await self._get_contact_ids_for_portal(user.contact) if user.contact else None

        with elevate():
            # Framework config, identical for every customer and carrying nobody's data —
            # elevated for the same reason the portal reads its own navigation that way.
            ticket_types = await get_model("HelpdeskTicketType").filter().order_by("name ASC").all()

        return {
            "current_template": doc_config,
            "user": user,
            "contact": user.contact,
            "is_portal_user": await self._is_portal_user(user),
            "portal_documents": await self._nav_documents(
                portal_documents, contact_ids, current_slug=doc_config["identifier"]
            ),
            "ticket_form_props": {
                # Posting back to the address the PortalAction declares keeps the button that
                # brought the customer here and the route that receives them in one place.
                "createUrl": doc_config["create_url"],
                "cancelUrl": f"/portal/{doc_config['identifier']}",
                "types": [{"id": type.id, "name": type.name} for type in ticket_types],
                "priorities": self._priority_choices(),
                "labels": {
                    "subject": t("Subject"),
                    "type": t("Type"),
                    "typeUnsure": t("Not sure"),
                    "priority": t("Priority"),
                    "description": t("How can we help?"),
                    "descriptionHint": t("The more detail you give us, the faster we can help."),
                    "submit": t("Submit Request"),
                    "submitting": t("Sending…"),
                    "cancel": t("Cancel"),
                    "subjectRequired": t("Please give your request a subject."),
                    "descriptionRequired": t("Please describe what you need help with."),
                    "failed": t("We could not send your request. Please try again."),
                },
            },
        }

    async def _portal_ticket_contact(self):
        """The signed-in customer's contact — who the ticket is filed against.

        Taken from the account, never from the form: an email typed into a box is a claim,
        and honouring it would let a signed-in customer file (and then read) a ticket
        against somebody else's contact.
        """
        env = env_ctx.get()
        user = env.user
        await user.fetch_related("contact")
        if not user.contact:
            raise AccessError(t("No contact linked to your account."))
        return user.contact

    @route("/portal/tickets/new", methods=["GET"], auth="user", response_class=HTMLResponse)
    async def portal_ticket_new(self, request: Request):
        """The portal's "New Ticket" form."""
        doc_config, portal_documents = await self._ticket_portal_config()
        await self._portal_ticket_contact()
        if doc_config["create_refusal"]:
            # Back to the list, which says why in place of the button — a bookmarked form
            # must not open for someone the list would not offer it to.
            return RedirectResponse(url=f"/portal/{doc_config['identifier']}", status_code=303)
        context = await self._ticket_form_context(doc_config, portal_documents)
        return await self._render_portal_page(request, "helpdesk_portal_ticket_new", context)

    @route("/portal/tickets/new", methods=["POST"], auth="user")
    async def portal_ticket_create(self, request: Request):
        """Raise the ticket. Answers the island in JSON, never a rendered page.

        Rejections come back as `{"error": ..., "field": ...}` with a 4xx, so the island can
        put the message against the control that caused it and leave everything the customer
        typed exactly where it is. That is the whole reason this is not a form post: the old
        version re-rendered the page to report a blank subject, which works but throws away
        focus and scroll position on every mistake.
        """
        doc_config, _portal_documents = await self._ticket_portal_config()
        contact = await self._portal_ticket_contact()
        if doc_config["create_refusal"]:
            # The refusal is the page's, not the island's to work around: hiding the button
            # is presentation, and this is the gate.
            return JSONResponse({"error": doc_config["create_refusal"], "field": None}, status_code=403)

        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        subject = str(payload.get("name") or "").strip()
        description = str(payload.get("description") or "").strip()
        priority = str(payload.get("priority") or "").strip()
        ticket_type_id = str(payload.get("ticket_type") or "").strip()

        def reject(message: str, field: str = None):
            # 422, not 200-with-an-error: a refused submission is a client error, so it reads
            # as one in logs and monitoring instead of hiding inside a success.
            return JSONResponse({"error": message, "field": field}, status_code=422)

        if not subject:
            return reject(t("Please give your request a subject."), "name")
        if not description:
            return reject(t("Please describe what you need help with."), "description")

        # Reading the queue map is not the customer's to do.
        with elevate():
            team = await get_model("HelpdeskTeam").resolve_default(contact=contact)
        if not team:
            return reject(t("Support isn't set up yet. Please email us instead."))

        with elevate():
            # A portal user has read-only rights on tickets by design (see security.yaml) —
            # they may raise one through this form and nowhere else, so the create is the
            # route's, on fully server-controlled values, not a write permission handed to
            # the customer's group.
            vals = {
                "name": subject,
                "description": description,
                "contact": contact,
                "email": contact.email,
                "team": team,
                # The channel the ticket ARRIVED by, which is what makes portal-raised
                # tickets separable from web-form and inbound-email ones in reporting.
                "channel": "Portal",
                # The raising customer's company would be the wrong answer: the ticket is
                # worked by the team that owns it, and its company is what the agents'
                # record rules resolve against.
                "company": team.company_id,
            }

            # Both are the customer's to choose, and both are validated against what the
            # install actually offers — a hand-posted id or an invented priority is
            # dropped rather than trusted.
            if priority in self._priority_choices():
                vals["priority"] = priority
            # Form input is text, so it is checked before casting — anything else posted
            # here is dropped rather than raising in the customer's face.
            if ticket_type_id.isdigit():
                ticket_type = await get_model("HelpdeskTicketType").filter(id=int(ticket_type_id)).first()
                if ticket_type:
                    vals["ticket_type"] = ticket_type

            ticket = (await get_model("HelpdeskTicket").create(**vals))[0]

        # Straight to the thread: the customer's next question is "did that reach anyone",
        # and the ticket page answers it with a stage, a reference and a reply box. The island
        # performs the navigation, so the destination is handed back rather than redirected to
        # — a 303 on a fetch() is followed transparently and would hand the island the thread
        # page's HTML instead of telling it where to go.
        return JSONResponse({
            "ok": True,
            "redirect": f"/portal/{doc_config['identifier']}/{ticket.id}",
        })
