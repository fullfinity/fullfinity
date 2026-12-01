# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Bank-account identity on the ledger `Journal`.

A company's bank account is modelled as a `Journal` of type Bank/Cash, but the base
journal has no IBAN / account-number fields. Bank feeds need them to correlate an
aggregator's account to the right journal (auto-mapping a `BankFeedAccount` on connect),
and they're generally useful metadata to record on a bank account. These are additive,
optional fields — a plain schema addition, no migration hook.
"""

from fullfinity.engine.base import *


class JournalBankFeed(Model):
    __inherit__ = "Journal"

    iban = Char(
        max_length=64,
        description="IBAN",
        hint="Used to auto-match this journal to a connected bank feed account.",
    )
    account_number = Char(
        max_length=64,
        description="Account Number",
        hint="Bank account number (or masked tail) — used to auto-match a bank feed account.",
    )
    bank_name = Char(max_length=150, description="Bank Name")
    bic = Char(max_length=16, description="BIC / SWIFT")
    routing_number = Char(
        max_length=34,
        description="Routing / Sort Code",
        hint="Routing number (US), sort code (UK), or local bank/branch code.",
    )
