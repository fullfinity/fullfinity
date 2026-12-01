# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""One bank account discovered under a `BankFeedConnection`.

Each feed account is mapped to a `Journal` (the company's bank/cash account in the
ledger). Once mapped and enabled, the scheduled sync pulls its booked transactions into
rolling monthly `BankStatement`s for reconciliation. `sync_cursor` holds the provider's
incremental cursor (Plaid `/transactions/sync`, Salt Edge `from_id`); providers without
a server cursor pull an overlapping date window from `last_synced` and dedup instead.
"""

from datetime import date

from fullfinity.engine.base import *


class BankFeedAccount(Model):
    _verbose_name = "Bank Feed Account"
    # `status` is the feed's health (Active/Expired/Error), set by the scheduled sync and by
    # reconnecting — not a workflow. Nothing locks: every state is one a sync or a
    # reconnect moves on from, and the mapping stays editable throughout.
    _controlled_edits = []
    _order_by = ["id ASC"]

    connection = ManyToOne(
        "BankFeedConnection",
        related_name="accounts",
        required=True,
        on_delete="CASCADE",
        description="Connection",
    )
    company = ManyToOne(
        "Company",
        related_name="bank_feed_accounts",
        on_delete="CASCADE",
        description="Company",
        related_field="connection__company",
    )
    external_id = Char(max_length=255, description="Provider Account Id", required=True)
    name = Char(max_length=200, description="Account Name")
    iban = Char(max_length=64, description="IBAN")
    account_number = Char(max_length=64, description="Account Number")
    account_type = Char(max_length=60, description="Type", hint="e.g. checking, savings, credit card")
    # The provider states the account's currency; an account that does not say is in the
    # company's.
    currency = ManyToOne(
        "Currency",
        related_name="bank_feed_accounts",
        on_delete="RESTRICT",
        description="Currency",
        default=lambda self: get_company_currency(self),
    )
    balance = Monetary(description="Balance", currency_field="currency")
    balance_date = Datetime(description="Balance As Of")
    # Blank until a sync has a provider balance to compare: blank is "not checked", 0 is
    # "agrees".
    balance_difference = Monetary(
        description="Unreconciled Difference",
        hint="The bank's booked balance less the running balance of this account's latest "
        "statement, at the last sync. Anything but zero is a transaction missing from the "
        "statements, booked twice, or booked at the wrong amount.",
        currency_field="currency",
        nullable=True,
    )
    sync_error = Text(description="Last Sync Problem")
    changes_to_review = Text(
        description="Bank Changes to Review",
        hint="Transactions the bank changed or withdrew after they were reconciled. The feed "
        "leaves reconciled lines as they are; reverse each one deliberately, then clear this.",
    )

    journal = ManyToOne(
        "Journal",
        related_name="bank_feed_accounts",
        on_delete="SET NULL",
        description="Bank/Cash Account",
        hint="The ledger journal this feed posts into. Leave blank to stop syncing this "
        "account.",
        filter="Q(type__in=['Bank','Cash'])",
    )

    sync_cursor = Text(description="Sync Cursor")
    last_synced = Datetime(description="Last Synced On")
    next_sync_after = Datetime(
        description="Next Sync After",
        hint="Throttle gate — the scheduled sync skips this account until this time "
        "(aggregators cap how often an account may be pulled).",
    )
    enabled = Boolean(default=True, description="Sync Enabled")
    status = Selection(
        choices=["Active", "Expired", "Error"],
        default="Active",
        max_length=20,
        description="Status",
    )

    async def _auto_map_journal(self):
        """Best-effort auto-map to an existing bank/cash journal when the IBAN or
        account number matches one already recorded on a journal (see the Journal
        bank-feed extension). Only maps when unambiguous — never guesses."""
        if self.journal:
            return
        Journal = get_model("Journal")
        await self.fetch_related("company", "company__currency", "currency")
        company = self.company
        for field, value in (("iban", self.iban), ("account_number", self.account_number)):
            if not value:
                continue
            candidates = await Journal.filter(
                Q(**{field: value}) & Q(type__in=["Bank", "Cash"]) & Q(company=company)
            ).prefetch_related("currency").all()
            # Only a journal in the account's own currency is a match: sync refuses to book
            # one currency's amounts onto another's statements.
            matches = [journal for journal in candidates if self._same_currency(journal)]
            if len(matches) == 1:
                self.journal = matches[0]
                await self.save()
                return

    def _same_currency(self, journal) -> bool:
        """Whether `journal` keeps its books in this account's currency (a journal with no
        currency of its own is in the company's)."""
        company_currency = self.company.currency if self.company else None
        mine = self.currency or company_currency
        theirs = journal.currency or company_currency
        return not (mine and theirs) or mine.id == theirs.id

    @Model.validate("journal", "currency")
    async def validate_journal_currency(self):
        """Refuse mapping the feed onto a journal in another currency — every amount would
        land on that journal's statements, and post to its bank account, as if it were in
        the journal's currency."""
        if not self.journal:
            return
        await self.fetch_related("journal", "journal__currency", "currency", "company", "company__currency")
        if not self._same_currency(self.journal):
            company_currency = self.company.currency if self.company else None
            raise ValidationError(
                t(
                    "This bank account is in {currency}, but {journal} keeps its books in "
                    "{journal_currency}. Choose a journal in {currency}.",
                    currency=(self.currency or company_currency).name,
                    journal=self.journal.display_name,
                    journal_currency=(self.journal.currency or company_currency).name,
                )
            )
