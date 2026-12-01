# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError


class QuotationCustomerWizard(Model):
    """Resolve the customer before a quotation is created from an opportunity.

    An opportunity often holds its customer as free text (``company_name`` /
    ``contact_name`` / ``email_from`` …) with no linked ``Contact`` yet — the
    "new customer" case. Rather than fail on the quotation's required ``contact``
    field, ``CrmLead.action_create_quotation`` opens this wizard, prefilled from
    the opportunity's free-text fields. On confirm it either links a chosen
    existing customer, or mints the customer records:

    - a **Company** contact from ``company_name``,
    - a **Person** contact (placed *under* that company when both are given, else
      standalone) from ``contact_name``,

    links the resulting contact onto the opportunity, then builds the quotation.
    """

    _verbose_name = "New Customer"
    _transient = True

    # === Source ===
    opportunity = ManyToOne(
        "CrmLead",
        related_name="quotation_customer_wizards",
        required=True,
        description="Opportunity",
        on_delete="CASCADE",
    )

    # === Mode ===
    customer_mode = Selection(
        choices=["Create New Customer", "Use Existing Customer"],
        default="Create New Customer",
        max_length=50,
        description="Customer",
    )
    existing_customer = ManyToOne(
        "Contact",
        related_name="quotation_customer_wizards",
        description="Existing Customer",
        on_delete="CASCADE",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )

    # === New customer details (prefilled from the opportunity) ===
    company_name = Char(
        max_length=255,
        description="Company Name",
        hint="Creates a company record. Leave blank for an individual customer.",
    )
    contact_name = Char(max_length=255, description="Contact Name")
    email = Char(
        max_length=255,
        description="Email",
        hint="Kept on the company and on the contact person; change either afterwards.",
    )
    phone = Char(max_length=50, phone=True, description="Phone")
    job_position = Char(max_length=255, description="Job Position")
    website = Char(url=True, max_length=255, description="Website")

    street = Char(max_length=255, description="Street")
    street2 = Char(max_length=255, description="Street 2")
    city = Char(max_length=255, description="City")
    zip = Char(max_length=50, description="Zip")
    state = ManyToOne(
        "CountryState",
        related_name="quotation_customer_wizards",
        description="State",
        on_delete="SET NULL",
    )
    country = ManyToOne(
        "Country",
        related_name="quotation_customer_wizards",
        description="Country",
        on_delete="SET NULL",
    )

    # =========================================================================
    # DEFAULTS
    # =========================================================================

    async def _default_get(cls, context: dict = None) -> dict:
        """Prefill the new-customer fields from the source opportunity."""
        defaults = await super()._default_get(context)
        context = context or {}

        lead_id = context.get("active_id")
        if not lead_id:
            active_ids = context.get("active_ids") or []
            lead_id = active_ids[0] if active_ids else None
        if not lead_id:
            return defaults

        CrmLead = get_model("CrmLead")
        lead = await CrmLead.filter(id=lead_id).prefetch_related("state", "country").first()
        if not lead:
            return defaults

        defaults["opportunity"] = lead.id
        defaults["company_name"] = lead.company_name or ""
        defaults["contact_name"] = lead.contact_name or ""
        defaults["email"] = lead.email_from or ""
        defaults["phone"] = lead.phone or lead.mobile or ""
        defaults["job_position"] = lead.job_position or ""
        defaults["website"] = lead.website or ""
        defaults["street"] = lead.street or ""
        defaults["street2"] = lead.street2 or ""
        defaults["city"] = lead.city or ""
        defaults["zip"] = lead.zip or ""
        defaults["state"] = lead.state.id if lead.state else None
        defaults["country"] = lead.country.id if lead.country else None
        return defaults

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_confirm(self):
        """Link/create the customer, stamp it on the opportunity, build the quote."""
        await self.fetch_related("opportunity", "existing_customer", "state", "country")

        lead = self.opportunity
        if not lead:
            raise UserError("No opportunity specified.")

        if self.customer_mode == "Use Existing Customer":
            if not self.existing_customer:
                raise UserError(
                    "Select an existing customer, or switch to Create New Customer."
                )
            customer = self.existing_customer
        else:
            customer = await self._create_customer(lead)

        # Link the resolved customer onto the opportunity so the quotation — and any
        # future one — inherits it, mirroring a manually-set customer.
        await lead.update(contact=customer.id, contact_type="Existing Customer")

        # Reload with the freshly linked contact, then reuse the opportunity's own
        # quotation builder (now that its required customer is satisfied).
        CrmLead = get_model("CrmLead")
        lead = await CrmLead.filter(id=lead.id).first()
        return await lead._create_quotation_order()

    async def _create_customer(self, lead):
        """Create the customer Contact(s) from the wizard's new-customer fields.

        Returns the record the quotation should bill: the person when one is named
        (under the company when both are given), otherwise the company.
        """
        Contact = get_model("Contact")

        company_name = (self.company_name or "").strip()
        contact_name = (self.contact_name or "").strip()
        if not company_name and not contact_name:
            raise UserError("Enter a company name or a contact name for the new customer.")

        company_id = lead.company_id
        state_id = self.state.id if self.state else None
        country_id = self.country.id if self.country else None

        company_contact = None
        if company_name:
            company_contact = await Contact.create(
                name=company_name,
                entity_type="Company",
                is_customer=True,
                # The one address entered here is the company's primary contact address,
                # so the company carries it too — a quotation raised against the company
                # is emailable straight away, without anyone opening the contact tree.
                # It is a starting point, not a mirror: editing either record later is
                # what the user expects, and neither follows the other.
                email=self.email or None,
                phone=self.phone or None,
                website=self.website or None,
                street=self.street or None,
                street2=self.street2 or None,
                city=self.city or None,
                zip=self.zip or None,
                state=state_id,
                country=country_id,
                company=company_id,
            )

        if not contact_name:
            return company_contact[0]

        # A person under a company inherits the company's address; a standalone
        # person carries its own.
        standalone = company_contact is None
        person = await Contact.create(
            name=contact_name,
            entity_type="Person",
            parent=company_contact.id if company_contact else None,
            is_customer=True,
            email=self.email or None,
            phone=self.phone or None,
            job_position=self.job_position or None,
            website=(self.website or None) if standalone else None,
            street=(self.street or None) if standalone else None,
            street2=(self.street2 or None) if standalone else None,
            city=(self.city or None) if standalone else None,
            zip=(self.zip or None) if standalone else None,
            state=state_id if standalone else None,
            country=country_id if standalone else None,
            company=company_id,
        )
        return person[0]
