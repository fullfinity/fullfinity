# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.fields import model_label
from fullfinity.engine.logging import logger

class EmailRoute(Model):
    """An inbound email routing rule: emails sent to a given address (local-part,
    e.g. ``leads`` → leads@yourdomain) create a record in a target model and log
    the email as that record's first collaboration message.

    Generic — the target can be CrmLead, a support ticket, or any model. Reply
    threading onto existing records is handled separately (by tracking id); this
    routes only *new* inbound emails that don't match an existing thread.
    """

    _verbose_name = "Email Route"
    _name_field = "address"

    address = Char(
        max_length=100,
        required=True,
        index=True,
        description="Address",
        hint="'leads' takes mail to leads@ any domain your mailboxes receive; a full address "
             "(leads@acme.com) takes only that address — what tells companies sharing one "
             "mailbox apart.",
    )
    target_model = ManyToOne(
        "ModelRegistry",
        related_name="email_routes",
        on_delete="CASCADE",
        required=True,
        description="Creates",
        hint="The kind of record an email to this address becomes",
        # A route creates a stored record: a junction table has nothing to name, and a
        # transient model keeps nothing once the request ends.
        filter="Q(is_through_table=False) & Q(is_transient=False)",
    )
    target_name_field = Char(
        max_length=100,
        default="name",
        description="Subject Field",
        hint="Field on the target model that receives the email subject",
    )
    defaults = JSON(description="Default Values", hint="Default field values for created records (JSON)")
    read_attachments = Boolean(
        default=False,
        description="Read the Attachment",
        hint="For mail whose meaning is in its attachment rather than its subject — a supplier's "
             "bill, a signed order. The target model reads it and creates the record itself.",
    )
    company = ManyToOne("Company", related_name="email_routes", on_delete="CASCADE", description="Company")
    active = Boolean(default=True, description="Active")
    # Written by EmailRoute.sync_alias when the route belongs to a record's Email Alias (a helpdesk
    # team, a project…): change the alias there — this route follows it, and an edit made here
    # would be overwritten the next time the alias is saved.
    managed_by = Char(
        max_length=255,
        readonly=True,
        description="Managed By",
        hint="The record whose Email Alias this route belongs to. Change the alias there.",
    )
    conflict = Char(
        max_length=255,
        store=False,
        calculate="_compute_conflict",
        description="Conflict",
        hint="Mail this route should take that another active route takes instead, or that no "
             "route can be chosen for.",
    )
    @Model.calculate("address", "company", "active")
    async def _compute_conflict(self):
        """Why this route will not receive the mail it is written for, if it will not.

        - another active route with the same address and company exists: only the oldest of them
          takes the mail, so the rest never receive any;
        - another company has the same bare address: a mailbox both read cannot tell their mail
          apart, and leaves it unread for a person. Full addresses (support@acme.com) can.
        One read of the active routes for the whole page."""
        for record in self:
            record.conflict = ""
        active = await get_model("EmailRoute").filter(active=True).order_by("id ASC").all()
        by_address = {}
        for route in active:
            by_address.setdefault((route.address or "").strip().lower(), []).append(route)
        rival_companies = {r.company_id for routes in by_address.values() if len(routes) > 1
                           for r in routes if r.company_id}
        names = {}
        if rival_companies:
            names = {c.id: c.name for c in await get_model("Company").filter(id__in=list(rival_companies)).all()}
        for record in self:
            if not record.active:
                continue
            key = (record.address or "").strip().lower()
            others = [r for r in by_address.get(key, []) if r.id != record.id]
            older_twin = next((r for r in others if r.company_id == record.company_id and r.id < record.id), None)
            if older_twin:
                record.conflict = t("Another route takes this address first, so this one receives nothing.")
                continue
            if "@" in key or not record.company_id:
                continue
            clash = next((r for r in others if r.company_id and r.company_id != record.company_id), None)
            if clash:
                record.conflict = t("{company} has a route for the same address. Write each route as a "
                                    "full address, such as support@acme.com, so their mail can be "
                                    "told apart.",
                                    company=names.get(clash.company_id, ""))

    @Model.validate("defaults", "target_model")
    async def validate_defaults(self):
        """Every default names a real field of the target. A key that is not one was dropped
        without a word when the record was created — typed JSON that silently did nothing."""
        if not self.defaults or not self.target_model_id:
            return
        if not isinstance(self.defaults, dict):
            raise ValidationError(t("Default values must be field names with their values."))
        await self.fetch_related("target_model")
        try:
            fields = get_model(self.target_model.name).get_fields()
        except ORMError:
            return  # an unloadable target is refused by validate_target
        unknown = sorted(k for k in self.defaults if k not in fields)
        if unknown:
            raise ValidationError(t("{model} has no field named {names}.",
                                    model=self.target_model.label, names=summarize_list(unknown)))

    @Model.validate("target_model", "target_name_field")
    async def validate_target(self):
        """The model must be one a record can be created in here, and the subject must land
        in one of its text fields.

        The picker already offers only stored models, but the field is writable through the
        API and seed data too, and an install can leave a registry row whose model is not
        loaded in this database. A route that names either kind could never create anything,
        and inbound mail would silently go nowhere — so it is refused at the write instead.
        """
        if not self.target_model_id:
            return
        await self.fetch_related("target_model")
        registry = self.target_model
        if registry.is_through_table or registry.is_transient:
            raise ValidationError(
                t("{model} keeps no records of its own, so an email cannot create one.",
                  model=registry.label)
            )
        try:
            target = get_model(registry.name)
        except ORMError:
            raise ValidationError(
                t("{model} is not available in this database.", model=registry.label)
            )
        name_field = self.target_name_field or "name"
        field = target.get_fields().get(name_field)
        if field is None or not isinstance(field, (Char, Text)):
            raise ValidationError(
                t("The subject must go into a text field of {model}.", model=registry.label)
            )

    async def _target_model_name(self):
        """The class name of the model this route creates records in."""
        await self.fetch_related("target_model")
        return self.target_model.name

    async def sender_contact(cls, sender_email):
        """The Contact an inbound email is FROM: matched by address, else created.

        Always a real Contact, so the sender is a first-class participant — the record's
        `contact` (following it via _follow_fields) and the author of their messages. There is no
        "raw email with no Contact" case for the collaboration layer to special-case. The one
        answer for both a new email (route_inbound) and a reply threaded onto an existing record
        (IncomingMailServer.create_message_record): a reply that carried no author could not be
        recognised as the customer's, so emailing back never reopened a closed ticket.
        """
        if not sender_email:
            return None
        Contact = get_model("Contact")
        contact = await Contact.filter(email=sender_email).first()
        if not contact:
            contact = (await Contact.create(name=sender_email, email=sender_email))[0]
        return contact

    async def route_inbound(cls, recipients, sender_email, subject, body, attachments=None,
                            company_id=None):
        """Create a target record for the route the email was sent to. Returns (route, record)
        or (None, None) if nothing matched — the mail is then left unread for a person.

        recipients: list of raw recipient addresses (To/Cc/Delivered-To).
        attachments: `[(filename, bytes), …]` from the email, kept on the created record.
        company_id: the company of the mailbox the email was read from, if it has one.

        Which route, when several companies have one: a full-address route (support@acme.com)
        matches only that address and wins over a bare one (support, any domain). A mailbox
        that belongs to a company reads only that company's routes and the shared ones, its own
        first. A shared mailbox whose bare `support` matches routes of more than one company
        cannot tell which was meant, so it decides nothing and leaves the mail for a person —
        this used to take whichever route sorted first, and a ticket for one company was
        opened in another's helpdesk without a word.
        """
        addresses = set()
        local_parts = set()
        for addr in recipients or []:
            if not addr or "@" not in addr:
                continue
            full = addr.strip().lower()
            addresses.add(full)
            local_parts.add(full.split("@")[0])
        if not addresses:
            return None, None

        candidates = []
        for candidate in await cls.filter(active=True).all():
            key = (candidate.address or "").strip().lower()
            exact = "@" in key
            if not ((exact and key in addresses) or (not exact and key in local_parts)):
                continue
            if company_id and candidate.company_id not in (company_id, None):
                continue  # another company's route never takes this mailbox's mail
            candidates.append((
                0 if exact else 1,                                # full address first
                0 if candidate.company_id else 1,                 # a company's own over shared
                candidate.id,
                candidate,
            ))
        if not candidates:
            return None, None
        candidates.sort(key=lambda c: c[:3])
        best = candidates[0]
        # Ambiguous only between two DIFFERENT companies' routes: a shared route (no company)
        # is the fallback for everyone, and a company's own route is the more specific answer.
        rivals = {c[3].company_id for c in candidates if c[:2] == best[:2] and c[3].company_id}
        if len(rivals) > 1:
            logger.warning(
                "Inbound mail to %s matches routes of %d companies; left unread. Write the "
                "routes as full addresses (support@company-domain) to tell them apart.",
                ", ".join(sorted(addresses)), len(rivals),
            )
            return None, None
        route = best[3]

        # The record belongs to the route's company — created AS that company, not whichever
        # one the mail job happens to be running for.
        with as_company(route.company_id):
            return await cls._route_to(route, sender_email, subject, body, attachments)

    async def _route_to(cls, route, sender_email, subject, body, attachments):
        model_name = await route._target_model_name()
        try:
            Target = get_model(model_name)
        except ORMError:
            logger.warning("EmailRoute '%s' targets unknown model '%s'", route.address, model_name)
            return None, None

        # Mail whose meaning is in its ATTACHMENT needs something other than "create a
        # record named after the subject line" — and the model being created is the only
        # thing that knows how to read its own documents. It also decides what to do with
        # the sender, who for a forwarded document is usually not the party the record is
        # about. Opt-in is the route's own flag rather than a look at what methods the
        # model happens to have, so a renamed method fails loudly instead of silently
        # falling back to creating a record from the subject line.
        if route.read_attachments:
            record = await cls._create_from_email(
                Target, model_name, route, sender_email, subject, body, attachments
            )
            return (route, record) if record else (None, None)

        vals = dict(route.defaults or {})
        vals[route.target_name_field or "name"] = subject or "(no subject)"

        sender_contact = await cls.sender_contact(sender_email)

        # Populate common inbound fields when the target model has them.
        fields = Target.get_fields()
        if "contact" in fields and sender_contact and "contact" not in vals:
            vals["contact"] = sender_contact.id
        if "email_from" in fields and sender_email:
            vals.setdefault("email_from", sender_email)
        if "email" in fields and sender_email:
            vals.setdefault("email", sender_email)
        if "description" in fields and body:
            vals.setdefault("description", body)
        if "company" in fields and route.company_id:
            vals.setdefault("company", route.company_id)

        # create() always returns a RecordList; take the single created record.
        record = (await Target.create(**vals))[0]
        await cls.file_email(model_name, record.id, sender_email, subject, body, attachments)

        logger.info("EmailRoute '%s' created %s #%s from inbound email", route.address, model_name, record.id)
        return route, record

    async def file_email(cls, model_name, record_id, sender_email, subject, body, attachments=None):
        """File an inbound email on the record it created: logged as the record's first message,
        authored by the sender, with its attachments kept on the record.

        The one way a routed email lands on a record — the standard route uses it, and so does a
        model's own `create_from_email`, which builds the record differently but files the email
        the same way."""
        await get_model("Message").create(
            content=body or "",
            name=subject or "",
            author=await cls.sender_contact(sender_email),
            from_email=sender_email,
            message_type="Message",
            model=model_name,
            document=record_id,
        )
        await cls._keep_attachments(attachments, model_name, record_id)

    async def sync_alias(cls, owner, target, defaults, name_field="name", read_attachments=False):
        """Keep `owner.email_route` in lock-step with `owner.email_alias`.

        An alias field on a record (a helpdesk team, a project, a sales team, a job position)
        is a route maintained for it: mail to the alias creates a `target` record carrying
        `defaults` (the owner's link), filed under the owner's company. Clearing the alias
        deactivates the route rather than deleting it, so the mail it already routed keeps its
        trail. The owner declares `email_alias` (Char) and `email_route` (ManyToOne EmailRoute).
        """
        await owner.fetch_related("email_route")
        alias = (owner.email_alias or "").strip().lower()
        route = owner.email_route
        if not alias:
            if route and route.active:
                await route.update(active=False)
            return
        company_id = owner.company_id
        managed_by = f"{model_label(type(owner))}: {owner.name or ''}".strip()
        if route:
            await route.update(address=alias, active=True, defaults=defaults, company=company_id,
                               read_attachments=read_attachments, managed_by=managed_by)
            return
        registry = await get_model("ModelRegistry").filter(name=target).get()
        route = (await cls.create(
            address=alias, target_model=registry.id, target_name_field=name_field,
            defaults=defaults, company=company_id, active=True, read_attachments=read_attachments,
            managed_by=managed_by,
        ))[0]
        await owner.update(email_route=route.id)

    async def _create_from_email(cls, Target, model_name, route, sender_email, subject, body, attachments):
        """Let the target model build the record from the whole email.

        A model opts in by defining `create_from_email` — an ordinary method added
        through `__inherit__`, which is how everything else in the system extends a
        model. There is nothing to register and nothing to keep populated.

        A failure here must not take the mailbox down with it: one unreadable document
        should leave that email unprocessed, not stop every later one from being fetched.
        Returning nothing is what leaves the mail unread for a person to look at.

        Unprocessed means NOTHING kept: the reader runs under a savepoint, so a reader that
        created its record and then failed (a bill drafted, then an attachment refused) leaves
        no record behind. Without it the half-made record stayed while the mail went back to
        unread — and the next fetch read it again, making a duplicate bill every time.
        """
        # Looked up on its own, so the AttributeError answered here can only mean "this model
        # has no reader" — not an AttributeError raised somewhere INSIDE a reader, which the
        # old single try reported as a missing method.
        try:
            reader = Target.create_from_email
        except AttributeError:
            logger.warning(
                "EmailRoute '%s' is set to read attachments, but %s does not define "
                "create_from_email — no app installed here can read this mail.",
                route.address, model_name,
            )
            return None
        try:
            async with savepoint():
                return await reader(
                    sender_email=sender_email, subject=subject, body=body,
                    attachments=attachments or [], route=route,
                )
        except Exception:
            logger.exception("EmailRoute '%s': %s could not read the inbound mail",
                             route.address, model_name)
            return None

    async def _keep_attachments(cls, attachments, model_name, record_id):
        """Store the email's attachments against the record it created.

        Without this an email that carried a document arrives as a subject line and the
        document is gone — the sender has no idea, because to them they sent it.

        A file that cannot be stored RAISES. It used to be logged and dropped, so the ticket
        or lead was created without the document and the mail marked read — lost for good,
        exactly the failure this method exists to prevent. Raising undoes the whole email
        (the mailbox fetch processes each one under its own savepoint) and leaves it unread,
        so it is retried, and is there in the mailbox for a person if it keeps failing.
        """
        import base64

        Attachment = get_model("Attachment")
        for filename, content in attachments or []:
            await Attachment.create_from_file(
                base64.b64encode(content).decode(), filename,
                model=model_name, record=record_id,
            )
