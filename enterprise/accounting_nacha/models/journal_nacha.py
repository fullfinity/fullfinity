# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ._nacha import NachaOriginator


class JournalNacha(Model):
    """A bank journal's ACH origination settings — the values the bank gave the company when
    it set up ACH origination. Banks differ, so each is explicit; a blank one falls back to
    what it usually is (shown on the form), and the file refuses only what nothing can supply.
    """

    __inherit__ = "Journal"

    nacha_immediate_destination = Char(
        max_length=9,
        description="Immediate Destination",
        hint="Routing number of the bank that receives the file. Blank: the journal bank account's routing number.",
    )
    nacha_destination_name = Char(
        max_length=23,
        description="Destination Name",
        hint="That bank's name. Blank: the journal bank account's bank name.",
    )
    nacha_immediate_origin = Char(
        max_length=10,
        description="Immediate Origin",
        hint="How the bank identifies your company — usually 1 followed by your EIN. Blank: 1 + the company's Tax ID.",
    )
    nacha_origin_name = Char(
        max_length=23, description="Origin Name", hint="Blank: the company name.",
    )
    nacha_company_id = Char(
        max_length=10,
        description="Company Identification",
        hint="Your company ID in each batch. Blank: the Immediate Origin.",
    )
    nacha_company_name = Char(
        max_length=16,
        description="Company Name on Statements",
        hint="How your company appears on the payee's bank statement. Blank: the company name.",
    )
    nacha_entry_description = Char(
        max_length=10,
        default="VENDOR PAY",
        description="Entry Description",
        hint="Shown on the payee's statement next to your name.",
    )
    nacha_balanced = Boolean(
        default=False,
        description="Balanced File",
        hint="Add an offsetting debit to this journal's bank account in each batch. Only if your bank asks for it.",
    )
    nacha_require_prenote = Boolean(
        default=False,
        description="Require Prenote",
        hint="Pay a vendor account by ACH only after a zero-dollar prenote to it has gone unreturned for three banking days.",
    )

    async def _nacha_originator(self):
        """The originator this journal sends files as, every blank resolved."""
        await self.fetch_related("bank_account", "company")
        account = self.bank_account
        company = self.company
        destination = self.nacha_immediate_destination or (account.routing_number if account else None)
        if not destination:
            raise UserError(t(
                "Journal {journal}: set its bank account (with a routing number) or its Immediate Destination.",
                journal=self.name,
            ))
        origin = self.nacha_immediate_origin
        if not origin:
            ein = "".join(ch for ch in (company.tax_number or "") if ch.isdigit())
            if len(ein) != 9:
                raise UserError(t(
                    "Journal {journal}: set the Immediate Origin your bank gave you (usually 1 followed by your EIN).",
                    journal=self.name,
                ))
            origin = "1" + ein
        if self.nacha_balanced and not (account and account.routing_number and account.account_number):
            raise UserError(t(
                "Journal {journal}: a balanced file debits the journal's bank account, which needs a routing and account number.",
                journal=self.name,
            ))
        return NachaOriginator(
            immediate_destination=destination,
            destination_name=self.nacha_destination_name or (account.bank_name if account else "") or "",
            immediate_origin=origin,
            origin_name=self.nacha_origin_name or company.name,
            company_id=self.nacha_company_id or origin,
            company_name=self.nacha_company_name or company.name,
            entry_description=self.nacha_entry_description or "VENDOR PAY",
            odfi_routing=destination,
            balanced=self.nacha_balanced,
            offset_routing=account.routing_number if account else "",
            offset_account=account.account_number if account else "",
            offset_account_type=account.account_type if account else "Checking",
        )
