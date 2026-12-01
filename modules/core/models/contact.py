# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Contact(Model):
    _verbose_name = "Contact"
    # A person: every relation to this model shows their picture beside the name.
    _avatar_field = "image"
    _global_search = True
    _collaborate = True
    _track = True

    name = Char(max_length=255, index=True, description="Name", required=True)

    image = File(description="Image")
    parent = ManyToOne(
        "Contact",
        related_name="contacts",
        description="Related Company",
        on_delete="CASCADE",
        # A child hangs off a company or a person; an Address is itself a child and cannot
        # own one.
        filter="Q(entity_type__in=['Company', 'Person'])",
        searchable=True,
    )
    reference = Char(max_length=255, index=True, description="Reference", searchable=True)
    language = ManyToOne(
        "Language",
        related_name="contacts",
        on_delete="SET NULL",
        description="Language",
    )
    tax_number = Char(max_length=50, description="Tax ID", searchable=True)
    website = Char(url=True, max_length=255, description="Website")
    formatted_address = Text("Formatted Address", calculate="format_address", store=False)
    active = Boolean(default=True, description="Active")
    job_position = Char(max_length=255, description="Job Position")
    street = Char(max_length=255, description="Street")
    street2 = Char(max_length=255, description="Street 2")
    zip = Char(max_length=50, description="Zip")
    city = Char(max_length=255, description="City")
    state = ManyToOne(
        "CountryState",
        related_name="contacts",
        description="State",
        on_delete="SET NULL",
    )
    # What an address is USED FOR. Independent booleans, not enum members, because the
    # same address is very often both billed and shipped to — one row, two flags. They
    # are what the order/invoice address auto-pick reads.
    is_billing = Boolean(default=False, description="Billing Address")
    is_shipping = Boolean(default=False, description="Shipping Address")
    # Whether the address belongs in the customer's reusable address book. A one-off
    # address captured at checkout ("don't save this") is a real row — an order must
    # keep pointing at where it shipped — it just isn't offered again next time.
    saved = Boolean(default=True, description="Saved to Address Book")
    # Commercial status belongs to the commercial entity (the top-level company). A
    # contact with a related company mirrors that company's flags; a parentless contact
    # owns its own. The mirror is kept current by create()/update() (see below), so on a
    # child these are effectively read-only reflections of the company.
    is_customer = Boolean(default=False, description="Is a Customer?")
    is_vendor = Boolean(default=False, description="Is a Vendor?")
    country = ManyToOne("Country", related_name="contacts", description="Country", on_delete="SET NULL")
    latitude = Float(nullable=True, description="Latitude")
    longitude = Float(nullable=True, description="Longitude")
    email = Char(max_length=255, description="Email", searchable=True)
    phone = Char(max_length=150, phone=True, description="Phone", searchable=True)
    # What this row IS. Kept deliberately closed and small: code branches on it, so a
    # user must not be able to add or rename a member. Orthogonal to what an address is
    # USED FOR — see is_billing/is_shipping below. (A single enum mixing the two forces
    # a duplicate row for an address that is both billed and shipped to.)
    entity_type = Selection(
        choices=["Company", "Person", "Address"],
        default="Company",
        max_length=50,
        description="Entity Type",
    )
    industry = ManyToOne(
        "Industry",
        related_name="contacts",
        description="Industry",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="contacts",
        description="Company",
        on_delete="CASCADE",
        hint="Leave blank to share this contact with every company",
    )
    # NO default. A contact is master data: a group's companies normally trade with the
    # same customers and vendors, and a blank company means exactly that — available to all of them.
    #
    # This used to default to the creating user's company, which quietly made every
    # contact private to whoever happened to create it. The effect on a
    # multi-company database is that the second company has no contacts at all and
    # cannot transact, because a document may only reference records of its own company
    # or company-less ones. Restricting a contact to one company is still possible — it
    # just has to be meant.
    categories = ManyToMany(
        "ContactCategory",
        related_name="contacts",
        through="FkContactCategory",
        description="Categories",
    )
    state_country = Char(
        max_length=150,
        calculate="get_state_country",
        store=False,
        description="Country",
    )
    # The address on ONE line, for places a card or a picker row has no room to breathe.
    # `formatted_address` is the same information joined with <br> for a form panel, and
    # `state_country` omits the street and the city entirely — neither reads as a card
    # subtitle. Unlike formatted_address this never falls back to the parent company's
    # address: on a card it must describe THIS row or say nothing.
    address_summary = Char(
        max_length=255,
        calculate="get_address_summary",
        store=False,
        description="Address",
    )
    # Whether this person can already sign in. Carried on the contact purely so the form
    # can hide "Create Portal Account" once there is nothing left to create — the linked
    # User is the actual record of the account.
    has_portal_account = Boolean(
        calculate="get_has_portal_account",
        store=False,
        description="Has Portal Account",
    )

    @Model.ui_effect("entity_type")
    async def onchange_entity_type(self):
        if self.entity_type == "Company":
            self.parent = None

    async def _mirror_commercial_flags_from_company(cls, records):
        """Set each record's commercial flags from its related company. No-op for a
        parentless contact (it keeps its own). Used when a contact is created under, or
        reparented to, a company.

        **Every** child follows, addresses included. The flag says which commercial tree
        a row belongs to, not what may be selected as a party: a customer whose people
        and delivery addresses read as "not a customer" is the same record answering the
        question two ways, and it is the search and the reporting that pay for it.

        What a place must not do is turn up where a payer is chosen, so a picker that
        selects a party excludes `entity_type='Address'` itself — uniformly, and pinned
        by `core/tests/test_party_pickers.py` so a new one cannot forget."""
        Contact = get_model("Contact")
        children_by_parent = {}
        for record in records:
            await record.fetch_related("parent")
            if record.parent:
                children_by_parent.setdefault(record.parent.id, []).append(record)
        for parent_id, children in children_by_parent.items():
            parent = await Contact.filter(id=parent_id).first()
            if not parent:
                continue
            stale = [
                c for c in children
                if c.is_customer != parent.is_customer or c.is_vendor != parent.is_vendor
            ]
            if stale:
                await Contact.update(stale, is_customer=parent.is_customer, is_vendor=parent.is_vendor)

    async def _push_commercial_flags_to_children(cls, records):
        """Propagate a contact's commercial flags to every contact under it — people and
        addresses alike (see `_mirror_commercial_flags_from_company`). Re-enters update()
        for the affected children, which cascades further down the tree; the 'only when
        different' guard keeps it terminating and cheap."""
        Contact = get_model("Contact")
        for record in records:
            children = await Contact.filter(parent=record).all()
            stale = [
                c for c in children
                if c.is_customer != record.is_customer or c.is_vendor != record.is_vendor
            ]
            if stale:
                await Contact.update(stale, is_customer=record.is_customer, is_vendor=record.is_vendor)

    async def _push_active_to_children(cls, records, active):
        """Archiving a contact archives everything under it; unarchiving brings it back.

        A company that has stopped trading takes its people and its sites with it —
        leaving them behind is what puts a closed customer's staff in the recipient
        pickers and its depots in the address pickers, on a record nobody can raise a
        document against any more. Archived children keep every reference they had, so
        the documents that name them are untouched (archiving hides a row; it does not
        detach it).

        Re-enters update() for each child, so a nested tree settles in one pass and each
        child's own linked user is deactivated by the branch above. The 'only when
        different' guard is what terminates it.

        Symmetric by design, and that has one consequence worth knowing: a person archived
        on their own before the company was archived comes back when the company is
        unarchived. Restoring the company restores the company — the alternative is
        remembering who was already archived, which is state nobody asked for and which
        goes stale the moment someone edits a row by hand.
        """
        Contact = get_model("Contact")
        for record in records:
            # include_archived: on the way back up, every child is archived — the default
            # query would find none of them and the unarchive would stop at the parent.
            children = await Contact.filter(parent=record).include_archived().all()
            stale = [c for c in children if c.active != active]
            if stale:
                await Contact.update(stale, active=active)

    async def get_state_country(self) -> str:
        for record in self:
            name = ""
            await record.fetch_related("state", "country")
            if record.state:
                name = record.state.name
                if record.country:
                    if name != "":
                        name = name + ", "
                    name = name + record.country.name
            record.state_country = name

    async def get_address_summary(self) -> str:
        """The record's own address as a single comma-joined line: "street, city, country"."""
        for record in self:
            await record.fetch_related("country")
            parts = [
                record.street,
                record.city,
                record.country.name if record.country else None,
            ]
            record.address_summary = ", ".join(p for p in parts if p)

    async def resolve_purpose_addresses(self):
        """The `(invoice_address, delivery_address)` records a document should default to
        for this contact. Never returns None — the contact itself is the last resort, so a
        document always has somewhere to bill and ship.

        Own address book first, the related company's second. A person at a company usually
        bills to head office, which the fallback gives for free; when that person keeps
        addresses of their own — a site to deliver to, a desk to invoice — those are the
        more specific answer and win. Each purpose resolves independently, so a person with
        only a delivery address of their own still bills to the company's.

        One-off addresses captured at checkout (`saved=False`) are excluded throughout: the
        document that used one still points at it, but it is not offered as a default again.
        """
        Contact = get_model("Contact")

        async def pick(owner):
            invoice_addr = None
            delivery_addr = None
            for addr in await Contact.filter(parent=owner, saved=True).all():
                # Two independent tests, not a chain: one address is very often both billed
                # and shipped to, and it must be allowed to fill both slots.
                if addr.is_billing and not invoice_addr:
                    invoice_addr = addr
                if addr.is_shipping and not delivery_addr:
                    delivery_addr = addr
            return invoice_addr, delivery_addr

        invoice_addr, delivery_addr = await pick(self)

        if not (invoice_addr and delivery_addr):
            await self.fetch_related("parent")
            if self.parent:
                parent_invoice, parent_delivery = await pick(self.parent)
                invoice_addr = invoice_addr or parent_invoice
                delivery_addr = delivery_addr or parent_delivery

        return (invoice_addr or self), (delivery_addr or self)

    async def commercial_entity_ids(cls, contact_ids) -> dict:
        """`{contact_id: commercial_entity_id}` — the top of each contact's tree, THE answer
        to "who is this contact trading as?".

        A person or address under a company trades as that company; a parentless contact
        trades as itself. The commercial flags already follow this rule (each child mirrors
        its parent, so the top's flags reach every level), and so do payment terms and the
        loyalty card a contact earns on. Asked for a whole set at once: one query per LEVEL
        of the tree, however many contacts are asked about.
        """
        ids = {cid for cid in contact_ids if cid}
        answer = {cid: cid for cid in ids}
        frontier = set(ids)
        seen = set()
        while frontier:
            seen |= frontier
            rows = await cls.filter(id__in=list(frontier)).include_archived().all()
            parent_of = {row.id: row.parent_id for row in rows if row.parent_id}
            if not parent_of:
                break
            for cid, top in answer.items():
                if top in parent_of:
                    answer[cid] = parent_of[top]
            # `seen` stops a parent loop someone built by hand from walking forever: the
            # tree has no cycle guard, and a loop has no top — its last row stands in.
            frontier = set(parent_of.values()) - seen
        return answer

    async def commercial_entity(self):
        """The contact this one trades as — its top-level company, or itself."""
        Contact = get_model("Contact")
        top_id = (await Contact.commercial_entity_ids([self.id]))[self.id]
        if top_id == self.id:
            return self
        return await Contact.filter(id=top_id).include_archived().first()

    async def resolve_mail_recipient(self):
        """The contact a document addressed to this one should actually be emailed to.

        Itself whenever it has an email — that is the whole answer for a person, and for a
        company that publishes an address of its own. A **company** is otherwise reached
        through its people: an email address belongs to a human, so a company row created
        from a lead, an import or the quotation wizard routinely carries none while the
        person underneath it does. Without this the document simply cannot be sent, which
        is what "No email recipients found" meant on a quotation billed to a company whose
        contact person held the address all along.

        Returns `None` when nothing is reachable — the caller decides whether that is an
        error (a manual send) or a silent skip (a background notification).

        **One person, not the company's whole staff — and the name says so.** A company's
        contacts are not a mailing list, and a quotation is sent to somebody. This answers
        "who represents this party", which is a different question from "who is the
        audience" — the audience is the record's followers, and a document that genuinely
        addresses several people builds its own list instead of coming here. The plural
        name this used to carry, over a list that was capped at one, only invited callers
        to expect a mailing list they were never going to get.

        The earliest-created person with an address is the pick: stable and explainable
        rather than correct, since there is no primary-contact concept to consult. Every
        caller must therefore either show it before sending (the composer does) or accept
        an arbitrary-but-reachable person over nobody at all (the follow-up run does).

        Addresses (`entity_type="Address"`) are never recipients: a delivery address is a
        place, and the address book keeps its own email for couriers, not for the customer.
        """
        if self.email:
            return self
        if self.entity_type != "Company":
            return None

        Contact = get_model("Contact")
        people = await Contact.filter(
            parent=self.id, entity_type="Person", email__isnull=False
        ).order_by("id ASC").all()
        # `email__isnull=False` still admits the empty string — a cleared field in the UI.
        for person in people:
            if person.email:
                return person
        return None

    async def send_message_contacts(self):
        """This party as the `contacts` list of a `send_message` action result.

        The composer's seed shape in one place: every document that opens the composer
        needs the same `[{id, name, email}]`, and building it at each call site had already
        drifted (four spelled the name `name`, one `display_name`). `[]` when nobody is
        reachable — the composer then shows no recipient chip, which is the honest display
        of "we could not work out who to email" and leaves the user to name one.
        """
        recipient = await self.resolve_mail_recipient()
        if not recipient:
            return []
        # `name`, not `display_name`: the chip names the person being emailed, and a
        # person's display name prefixes their company ("Acme Corp, Ada Byron"), which
        # repeats what the document already says and crowds the row.
        return [{"id": recipient.id, "name": recipient.name, "email": recipient.email or ""}]

    async def format_address(self) -> str:
        """Returns an HTML representation of the formatted address.
        For Person contacts with a parent, uses the parent's address."""
        for record in self:
            await record.fetch_related("parent")

            # Use parent's address for Person contacts with a parent set
            source = record
            if record.parent and record.entity_type == "Person":
                source = record.parent
                await source.fetch_related("state", "country")
            else:
                await record.fetch_related("state", "country")

            # List to hold parts of the address
            address_lines = []

            # Append street and street2 if they are not None
            if source.street:
                address_lines.append(source.street)
            if source.street2:
                address_lines.append(source.street2)

            # Prepare the line for city, state code, and zip
            city_state_zip = []
            if source.city:
                city_state_zip.append(source.city)

            state_zip = []
            if source.state:
                if source.state.code:
                    state_zip.append(source.state.code)
                else:
                    state_zip.append(source.state.name)
            if source.zip:
                state_zip.append(source.zip)

            # Join state code and zip with a dash
            if state_zip:
                city_state_zip.append(" - ".join(state_zip))

            if city_state_zip:
                address_lines.append(", ".join(city_state_zip))

            # Append country name if not None
            if source.country and source.country.name:
                address_lines.append(source.country.name)
            record.formatted_address = "<br>".join(address_lines) if address_lines else ""

    @Model.calculate("user")
    async def get_has_portal_account(self):
        for record in self:
            record.has_portal_account = bool(record.user)

    async def action_create_portal_account(self):
        """Give this contact a login and email them the invitation to set a password.

        The shortcut for the everyday case — an existing customer or supplier asking to see
        their own documents — so it doesn't require going to Users, creating an account by
        hand and remembering to link the contact back (a second, unlinked Contact is what
        that usually produced).
        """
        await self.fetch_related("user")
        if self.user:
            raise UserError(t("{name} already has a portal account.", name=self.name))
        if not self.email:
            raise UserError(
                t("Add an email address to this contact first — the invitation is sent there.")
            )

        User = get_model("User")
        # Access revoked earlier archived the login rather than deleting it, so re-granting
        # restores that same account. Minting a second one would fail anyway — the archived
        # account still holds the email address — and would strand everything the first one
        # authored under a login nobody can sign in to.
        revoked = await User.filter(contact=self.id).include_archived().first()
        if revoked:
            await revoked.update(active=True, email=self.email)
            await revoked.send_invite()
            return {
                "type": "notify",
                "message": t("Portal access restored — invitation sent to {email}.", email=self.email),
                "color": "green",
            }

        # Archived accounts count: the address is still spoken for, and a second account on
        # the same address would make the login ambiguous.
        taken = await User.filter(email=self.email).include_archived().first()
        if taken:
            raise UserError(
                t("Another account already signs in with {email}.", email=self.email)
            )

        portal_group = await get_model("Group").filter(identifier="core_portal").first()
        if not portal_group:
            raise ConfigurationError(
                "The core_portal group is missing — reinstall or update the core module."
            )

        user = await User.create(
            name=self.name,
            email=self.email,
            # Link to THIS contact rather than letting User.create mint a new one, so their
            # orders, invoices and messages stay on the record you started from.
            contact=self.id,
            state="Pending",
            # Portal only, deliberately overriding the Default User Template: a customer
            # must never inherit the group set a new colleague gets.
            groups=[["link", [portal_group.id]]],
        )
        await user[0].send_invite()
        return {
            "type": "notify",
            "message": t("Portal invitation sent to {email}.", email=self.email),
            "color": "green",
        }

    async def action_revoke_portal_account(self):
        """Take the contact's portal login away, from the record that granted it.

        The counterpart to `action_create_portal_account`. Without it, granting access was
        a click and withdrawing it meant going to Users and archiving the right account by
        hand — so in practice access was rarely withdrawn at all.

        The account is ARCHIVED, not deleted: it authored orders, messages and documents
        that must keep naming their author, and re-granting later restores the same login
        rather than minting a second one on the same address.
        """
        await self.fetch_related("user")
        if not self.user:
            raise UserError(t("{name} has no portal account to revoke.", name=self.name))

        await self.user.update(active=False)
        return {
            "type": "notify",
            "message": t("Portal access revoked for {name}.", name=self.name),
            "color": "orange",
        }

    async def action_manage_company_address(self):
        """Navigate to the parent company's form to manage its address."""
        from fullfinity.engine.action_builder import get_action

        await self.fetch_related("parent")
        return await get_action(
            model="Contact",
            record_id=self.parent.id,
        )

    async def create(cls, records):
        result = await super().create(records)

        # A contact created under a related company mirrors that company's commercial flags.
        await cls._mirror_commercial_flags_from_company(result)

        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)

        # Sync active state to linked user, then to everything under the contact.
        if "active" in vals:
            for record in records:
                await record.fetch_related("user")
                if record.user and record.user.active != vals["active"]:
                    await record.user.update(active=vals["active"])
            await cls._push_active_to_children(records, vals["active"])

        # Keep the customer/vendor mirror in sync. A company's status change pushes down
        # to its contacts; a reparented contact pulls its new company's status.
        if "is_customer" in vals or "is_vendor" in vals:
            await cls._push_commercial_flags_to_children(records)
        if "parent" in vals:
            await cls._mirror_commercial_flags_from_company(records)

        return result

    async def for_public_submission(cls, name, email, phone, company_id):
        """The contact for something an ANONYMOUS visitor submitted — a booking, a
        registration — identified only by the email address they typed.

        Anyone can type any address, so a contact is reused only where that is safe: one
        the submitting company may reference (its own or a shared one) and that has no
        login. Adopting a contact that HAS a login would hang a stranger's submission, and
        the details they typed, off that person's account; adopting another company's
        contact would cross the company boundary. Such a visitor gets a new contact.

        The one answer for every public form: two copies of it used to differ (one matched
        any contact by email alone, across companies and logins).
        """
        User = get_model("User")
        with as_company(company_id):
            candidates = await cls.filter(
                Q(email__iexact=email) & (Q(company=company_id) | Q(company__isnull=True))
            ).order_by("id ASC").all()
            if candidates:
                with_login = {
                    u.contact_id for u in await User.filter(
                        contact__in=[c.id for c in candidates],
                    ).include_archived().all()
                }
                existing = next((c for c in candidates if c.id not in with_login), None)
                if existing:
                    return existing
            created = await cls.create([{"name": name, "email": email, "phone": phone or None}])
        return created[0]

    async def get_display_name(self):
        """A contact under a related company reads as "{Company}, {Contact}"; a
        parentless contact (a company itself) is just its own name.

        Compute methods receive the full RecordList as `self` (for batched hydration), so we
        MUST iterate and set each record — writing to `self.display_name` directly would set
        the attribute on the RecordList wrapper, not the individual records, leaving their
        display_name empty under a multi-record query (the base get_display_name iterates too).
        """
        for record in self:
            # Restricted foreign-company marker: keep the "🔒 <Company>" label instead of
            # recomputing the real name. This also fires on the recursive parent call below,
            await record.fetch_related("parent")
            name = record.name or str(record.id)
            if record.parent:
                await record.parent.get_display_name()
                record.display_name = f"{record.parent.display_name}, {name}"
            else:
                record.display_name = name


class ContactCategory(Model):
    _verbose_name = "Contact Category"
    name = Char(max_length=50, required=True)
    color = Char(max_length=7, description="Tag Color", hint="A swatch from the tag palette.")
    active = Boolean(default=True, description="Active")


class FkContactCategory(Model):
    contact = ManyToOne(
        "Contact",
        related_name="contact_categories",
        description="Contact",
        on_delete="CASCADE",
    )
    contact_category = ManyToOne(
        "ContactCategory",
        related_name="contactcategory_contacts",
        description="Category",
        on_delete="CASCADE",
    )


class Industry(Model):
    _verbose_name = "Industry"
    name = Char(max_length=50)
    active = Boolean(default=True, description="Active")
