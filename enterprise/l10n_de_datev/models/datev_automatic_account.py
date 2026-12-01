# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import re

from fullfinity.engine.base import *

from .configuration_datev import DATEV_CHARTS


class DatevAutomaticAccount(Model):
    """An automatic account of a DATEV chart (an AM/AV account): DATEV books the VAT of a
    posting to it by itself, at the tax its function carries.

    Whether an account is automatic is a fact of the adviser's DATEV chart, keyed by the
    account NUMBER — 8400 is "Erlöse 19 % USt" in SKR 03 whatever a ledger calls it. So it
    is recorded here by chart and number range, not on our accounts, and read at export
    against the number the company's account carries (its per-company code).

    It changes the posting: an automatic account takes the gross amount with no tax key
    (a key beside it is refused — DATEV would book the tax twice); a posting to it without
    VAT carries key 40, which suspends the automatic; a posting with a different tax cannot
    be expressed at all, and the export says so.

    The standard automatic accounts of SKR 03 and SKR 04 ship with the module. An adviser
    may set up more in a client's chart — add them here; a company-less row applies to every
    company using that chart.
    """

    _verbose_name = "DATEV Automatic Account"
    _order_by = ["chart ASC", "account_from ASC"]

    name = Char(max_length=255, required=True, description="Account Name")
    chart = Selection(DATEV_CHARTS, required=True, default="SKR 03", description="Chart of Accounts")
    account_from = Char(max_length=9, required=True, description="Account")
    account_to = Char(
        max_length=9,
        description="Up to Account",
        hint="For a range of automatic accounts (8400 to 8409). Leave blank for one account.",
    )
    tax_key = Char(
        max_length=4,
        required=True,
        description="Tax Key",
        hint="The DATEV tax key whose function the account carries — 3 for an account "
        "booking 19% output VAT.",
    )
    company = ManyToOne(
        "Company",
        related_name="datev_automatic_accounts",
        on_delete="CASCADE",
        description="Company",
        hint="Leave blank for every company keeping its books in this chart.",
    )

    @Model.validate("account_from", "account_to", "tax_key")
    async def validate_numbers(self):
        for value in (self.account_from, self.account_to):
            if value and not re.fullmatch(r"[0-9]{1,9}", value):
                raise ValidationError(t("An account number is digits only."))
        if self.account_to and int(self.account_to) < int(self.account_from):
            raise ValidationError(t("The range ends before it begins."))
        if not re.fullmatch(r"[0-9]{1,4}", self.tax_key or ""):
            raise ValidationError(t("A DATEV tax key is one to four digits."))

    async def keys_for(cls, chart: str, company_id: int) -> list:
        """[(from, to, tax key)] of the chart's automatic accounts for the company — read
        once per export, then looked up per posting."""
        with as_company(company_id):
            rows = await cls.filter(
                Q(chart=chart) & (Q(company__isnull=True) | Q(company=company_id))
            ).all()
        return [
            (int(row.account_from), int(row.account_to or row.account_from), row.tax_key)
            for row in rows
        ]
