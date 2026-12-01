# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class CompanyIntercompany(Model):
    """Which inter-company documents a company receives, and how a contact is recognised as
    one of the database's own companies."""

    __inherit__ = "Company"

    # The RECEIVING company decides: a draft bill appears in its books because it asked for
    # them, never because another company chose to send it one.
    intercompany_receive_bills = Boolean(
        default=True,
        description="Bills from Group Invoices",
        hint="When another company in this database posts an invoice or credit note to this company, "
        "create the matching draft bill or debit note here.",
    )

    async def intercompany_company_of(cls, contact_id, excluding_company_id=None):
        """The company a contact stands for (Company.intercompany_contact), or None.

        A document is often addressed to a person or an address under the company's contact
        rather than to the contact itself, so the contact's parents are followed too. Read
        elevated: the company being traded with is, by its nature, often one the person
        raising the document cannot see.
        """
        Contact = get_model("Contact")
        Company = get_model("Company")
        seen = set()
        with elevate():
            while contact_id and contact_id not in seen:
                seen.add(contact_id)
                company = await Company.filter(intercompany_contact=contact_id).first()
                if company:
                    return None if company.id == excluding_company_id else company
                contact = await Contact.filter(id=contact_id).include_archived().first()
                contact_id = contact.parent_id if contact else None
        return None
