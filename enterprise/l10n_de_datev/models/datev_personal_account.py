# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

PERSONAL_KINDS = ["Customer", "Vendor"]


def _personal_range(kind: str, account_length: int) -> tuple:
    """The numbers DATEV reserves for a kind of personal account, one digit longer than a
    general ledger account: customers (Debitoren) 10000–69999 and vendors (Kreditoren)
    70000–99999 for four-digit ledger accounts, and the same leading digits for longer."""
    step = 10 ** account_length
    if kind == "Customer":
        return 1 * step, 7 * step - 1
    return 7 * step, 10 * step - 1


class DatevPersonalAccount(Model):
    """A contact's personal account (Personenkonto) in one company's DATEV books — the
    Debitor or Kreditor number its receivables or payables are posted to.

    Stored, never derived per export: the adviser's DATEV keeps the open items, dunning
    and payment history under this number, so a contact must come back under the SAME
    number in every later export. Each contact is given the next free number of its range
    the first time one of its postings is exported (customers from 10000, vendors from
    70000 with four-digit ledger accounts); set one yourself beforehand to match an
    account that already exists at the adviser. Per company, because each company is its
    own DATEV client and numbers its own contacts.
    """

    _verbose_name = "DATEV Personal Account"
    _name_field = "contact"
    _order_by = ["number ASC"]
    _unique_together = [("company", "kind", "contact"), ("company", "number")]

    company = ManyToOne(
        "Company",
        related_name="datev_personal_accounts",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    contact = ManyToOne(
        "Contact",
        related_name="datev_personal_accounts",
        required=True,
        on_delete="CASCADE",
        description="Contact",
    )
    kind = Selection(PERSONAL_KINDS, required=True, default="Customer", description="Account Kind")
    number = Integer(
        required=True,
        description="Account Number",
        hint="Customers from 10000 to 69999 and vendors from 70000 to 99999 with four-digit "
        "ledger accounts; one more digit for each digit more.",
    )

    @Model.validate("number")
    async def validate_number(self):
        if self.number <= 0:
            raise ValidationError(t("An account number is a positive number."))

    def range_for(cls, kind: str, account_length: int) -> tuple:
        """(lowest, highest) number of a kind of personal account for a ledger account length."""
        return _personal_range(kind, account_length)

    async def assign(cls, company_id: int, wanted: set, account_length: int) -> dict:
        """{(kind, contact id): number} for every (kind, contact id) in `wanted`, giving each
        contact without one the next free number of its range — the one place a number is
        handed out, so two exports never number a contact twice."""
        found = {}
        with as_company(company_id):
            existing = await cls.filter(company=company_id).all()
            used = {kind: {row.number for row in existing if row.kind == kind} for kind in PERSONAL_KINDS}
            for row in existing:
                found[(row.kind, row.contact_id)] = row.number
            missing = sorted(key for key in wanted if key not in found)
            for kind, contact_id in missing:
                low, high = _personal_range(kind, account_length)
                taken = [number for number in used[kind] if low <= number <= high]
                number = max(taken) + 1 if taken else low
                if number > high:
                    raise UserError(t(
                        "Every DATEV account number from {low} to {high} is in use, so there is "
                        "none left for another contact.",
                        low=low, high=high,
                    ))
                await cls.create(company=company_id, contact=contact_id, kind=kind, number=number)
                used[kind].add(number)
                found[(kind, contact_id)] = number
        return found
