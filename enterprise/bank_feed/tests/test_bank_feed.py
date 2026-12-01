# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the bank-feed backbone — the statement-sync core.

Exercises `sync_bank_account`: pulling provider transactions into a rolling monthly
`BankStatement`, the signed-amount mapping, pending-line skipping, and idempotent dedup
on re-sync (via `IntegrationMapper`). The provider hook is mocked, so no network.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module bank_feed
"""

from datetime import date
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ValidationError
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.bank_feed.models._statement_sync import sync_bank_account


def _payload():
    return {
        "transactions": [
            {"external_id": "tx-1", "date": date(2026, 7, 3), "amount": 150.0,
             "currency": "USD", "description": "Salary", "reference": "tx-1", "pending": False},
            {"external_id": "tx-2", "date": date(2026, 7, 5), "amount": -40.0,
             "currency": "USD", "description": "Groceries", "reference": "tx-2", "pending": False},
            {"external_id": "tx-3", "date": date(2026, 7, 6), "amount": -10.0,
             "currency": "USD", "description": "Pending hold", "reference": "tx-3", "pending": True},
        ],
        "cursor": "cursor-1", "balance": 1100.0, "balance_currency": "USD",
    }


async def _fake_fetch(self, account, *, date_from):
    return _payload()


class BankFeedSyncTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Company = get_model("Company")
        Currency = get_model("Currency")
        Journal = get_model("Journal")
        BankFeedConnection = get_model("BankFeedConnection")
        BankFeedAccount = get_model("BankFeedAccount")

        cls.company = await Company.filter().first()
        cls.usd = await Currency.filter(name="USD").first()
        # A seeded Bank/Cash journal always resolves after accounting installs.
        cls.journal = await Journal.resolve_default(cls.company.id, ["Bank", "Cash"])
        assert cls.journal is not None, "a bank/cash journal must exist"

        cls.integration = await Integration.create(
            name="Test Bank Feed", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"),
        )
        cls.connection = await BankFeedConnection.create(
            name="Test Bank", company=cls.company.id, integration=cls.integration.id,
            status="Connected",
        )
        cls.connection = await BankFeedConnection.filter(id=cls.connection.id).first()
        cls.account = await BankFeedAccount.create(
            connection=cls.connection.id, external_id="acct-1", name="Checking",
            currency=cls.usd.id if cls.usd else None, journal=cls.journal.id,
        )
        cls.account = await BankFeedAccount.filter(id=cls.account.id).first()

    async def test_sync_creates_statement_lines_and_dedups(self):
        Integration = get_model("Integration")
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        account = await get_model("BankFeedAccount").filter(id=self.account.id).first()

        # The journal is the company's own Bank journal, which may already hold statements
        # (the demo's) — only what this sync adds is under test.
        before = {s.id for s in await BankStatement.filter(journal=self.journal).all()}
        with patch.object(Integration, "fetch_bank_transactions", _fake_fetch):
            created = await sync_bank_account(account)

        self.assertEqual(created, 2)  # pending tx-3 skipped
        stmts = [s for s in await BankStatement.filter(journal=self.journal).all() if s.id not in before]
        self.assertEqual(len(stmts), 1)
        stmt = stmts[0]
        self.assertEqual(stmt.date_from, date(2026, 7, 1))
        self.assertEqual(stmt.date_to, date(2026, 7, 31))

        lines = await BankStatementLine.filter(statement=stmt).order_by("date ASC").all()
        self.assertEqual(len(lines), 2)
        by_ref = {l.reference: l for l in lines}
        self.assertEqual(by_ref["tx-1"].amount, 150.0)   # inflow → positive
        self.assertEqual(by_ref["tx-2"].amount, -40.0)   # outflow → negative

        # cursor + balance persisted; throttle gate set forward.
        account = await get_model("BankFeedAccount").filter(id=self.account.id).first()
        self.assertEqual(account.sync_cursor, "cursor-1")
        self.assertEqual(account.balance, 1100.0)
        self.assertIsNotNone(account.next_sync_after)

        # Re-sync with the same payload → no duplicates (IntegrationMapper dedup).
        with patch.object(Integration, "fetch_bank_transactions", _fake_fetch):
            created_again = await sync_bank_account(account)
        self.assertEqual(created_again, 0)
        lines = await BankStatementLine.filter(statement=stmt).all()
        self.assertEqual(len(lines), 2)

    async def test_no_journal_no_sync(self):
        # An unmapped account never syncs (guarded in the cron filter and here).
        BankFeedAccount = get_model("BankFeedAccount")
        Integration = get_model("Integration")
        acct = await BankFeedAccount.create(
            connection=self.connection.id, external_id="acct-2", name="Unmapped",
        )
        acct = await BankFeedAccount.filter(id=acct.id).first()

        async def fake_fetch(self, acc, *, date_from):
            raise AssertionError("fetch must not be called for an unmapped account")

        with patch.object(Integration, "fetch_bank_transactions", fake_fetch):
            created = await sync_bank_account(acct)
        self.assertEqual(created, 0)


class BankFeedLedgerTest(TestCase):
    """What the feed books has to agree with the bank: statements chain, a reconciled
    statement stays closed, the provider balance is held against the statements, and
    nothing in the wrong currency is booked."""

    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Journal = get_model("Journal")
        Integration = get_model("Integration")
        BankFeedConnection = get_model("BankFeedConnection")

        cls.company = await Company.filter().first()
        await cls.company.fetch_related("currency")
        cls.currency = cls.company.currency
        cls.other_currency = await get_model("Currency").filter(
            name__in=["EUR", "GBP", "USD"]
        ).include_archived().filter(id__ne=cls.currency.id).first()
        template = await Journal.resolve_default(cls.company.id, ["Bank", "Cash"])
        await template.fetch_related("default_account")
        cls.journal = (
            await Journal.create(
                name="Feed Ledger Bank", type="Bank", company=cls.company.id,
                default_account=template.default_account.id, currency=cls.currency.id,
                numbering_sequence=template.numbering_sequence_id,
            )
        )[0]
        cls.integration = (
            await Integration.create(name="Ledger Test Feed", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"))
        )[0]
        cls.connection = (
            await BankFeedConnection.create(
                name="Ledger Bank", company=cls.company.id, integration=cls.integration.id,
                status="Connected",
            )
        )[0]

    async def _account(self, external_id, **vals):
        BankFeedAccount = get_model("BankFeedAccount")
        vals.setdefault("journal", self.journal.id)
        vals.setdefault("currency", self.currency.id)
        account = await BankFeedAccount.create(
            connection=self.connection.id, external_id=external_id, name="Ledger Checking", **vals
        )
        return await BankFeedAccount.filter(id=account[0].id).first()

    async def _sync(self, account, transactions, balance=None):
        payload = {"transactions": transactions, "cursor": None, "balance": balance,
                   "balance_currency": None}

        async def fake_fetch(self, acc, *, date_from):
            return payload

        with patch.object(get_model("Integration"), "fetch_bank_transactions", fake_fetch):
            created = await sync_bank_account(account)
        return created, await get_model("BankFeedAccount").filter(id=account.id).first()

    def _txn(self, ext, day, amount, currency=None):
        return {"external_id": ext, "date": day, "amount": amount, "description": ext,
                "currency": currency or self.currency.name, "pending": False}

    async def _statements(self):
        return await get_model("BankStatement").filter(journal=self.journal.id).order_by(
            "date_from ASC", "id ASC"
        ).all()

    async def test_statements_chain_and_tie_to_the_bank_balance(self):
        account = await self._account("ledger-1")
        # The bank holds 1,110 after +150 and -40: the feed's first statement opens at 1,000.
        created, account = await self._sync(
            account,
            [self._txn("lg-1", date(2026, 7, 3), 150.0), self._txn("lg-2", date(2026, 7, 5), -40.0)],
            balance=1110.0,
        )
        self.assertEqual(created, 2)
        [july] = await self._statements()
        self.assertAlmostEqual(july.opening_balance, 1000.0)
        self.assertAlmostEqual(july.computed_balance, 1110.0)
        self.assertAlmostEqual(account.balance_difference, 0.0)

        # Next month opens where July closed — not at zero.
        created, account = await self._sync(account, [self._txn("lg-3", date(2026, 8, 2), 50.0)], balance=1160.0)
        july, august = await self._statements()
        self.assertAlmostEqual(august.opening_balance, 1110.0)
        self.assertAlmostEqual(account.balance_difference, 0.0)

        # A late July line moves August's opening with it.
        created, account = await self._sync(account, [self._txn("lg-4", date(2026, 7, 30), -10.0)], balance=1150.0)
        july, august = await self._statements()
        self.assertAlmostEqual(july.computed_balance, 1100.0)
        self.assertAlmostEqual(august.opening_balance, 1100.0)
        self.assertAlmostEqual(account.balance_difference, 0.0)

        # A movement the feed never delivered shows as a difference, not as nothing.
        created, account = await self._sync(account, [], balance=1175.0)
        self.assertAlmostEqual(account.balance_difference, 25.0)

    async def test_a_reconciled_statement_stays_closed(self):
        account = await self._account("ledger-2")
        await self._sync(account, [self._txn("rc-1", date(2026, 7, 3), 100.0)])
        [july] = await self._statements()
        await july.update(state="Reconciled")

        created, account = await self._sync(account, [self._txn("rc-2", date(2026, 7, 20), 30.0)])
        self.assertEqual(created, 1)
        statements = await self._statements()
        self.assertEqual(len(statements), 2)
        reconciled = await get_model("BankStatement").filter(id=july.id).first()
        self.assertAlmostEqual(reconciled.computed_balance, 100.0)
        self.assertEqual(statements[1].state, "Draft")
        # ...and the new one continues from it.
        self.assertAlmostEqual(statements[1].opening_balance, 100.0)

    async def test_a_transaction_in_another_currency_is_not_booked(self):
        if not self.other_currency:
            self.skipTest("needs a second currency")
        account = await self._account("ledger-3")
        created, account = await self._sync(
            account,
            [self._txn("fx-1", date(2026, 7, 3), 100.0),
             self._txn("fx-2", date(2026, 7, 4), 999.0, currency=self.other_currency.name)],
        )
        self.assertEqual(created, 1)
        self.assertEqual(account.status, "Error")
        self.assertIn("fx-2", account.sync_error)
        mapped = await get_model("IntegrationMapper").filter(
            integration=self.integration.id, remote_id="fx-2"
        ).exists()
        self.assertFalse(mapped)

    async def test_an_account_cannot_feed_a_journal_in_another_currency(self):
        if not self.other_currency:
            self.skipTest("needs a second currency")
        with self.assertRaises(ValidationError):
            await self._account("ledger-4", currency=self.other_currency.id)

    async def _sync_corrections(self, account, modified=(), removed=(), balance=None):
        payload = {"transactions": [], "modified": list(modified), "removed": list(removed),
                   "cursor": None, "balance": balance, "balance_currency": None}

        async def fake_fetch(self, acc, *, date_from):
            return payload

        with patch.object(get_model("Integration"), "fetch_bank_transactions", fake_fetch):
            await sync_bank_account(account)
        return await get_model("BankFeedAccount").filter(id=account.id).first()

    async def _line(self, ext):
        mapper = await get_model("IntegrationMapper").filter(
            integration=self.integration.id, remote_id=ext
        ).first()
        if not mapper:
            return None
        return await get_model("BankStatementLine").filter(id=int(mapper.local_id)).first()

    async def test_a_correction_updates_an_unreconciled_line(self):
        account = await self._account("ledger-6")
        await self._sync(account, [self._txn("md-1", date(2026, 7, 3), -9.99)])
        corrected = dict(self._txn("md-1", date(2026, 8, 1), -12.5), description="Coffee, settled")
        account = await self._sync_corrections(account, modified=[corrected])
        line = await self._line("md-1")
        self.assertAlmostEqual(line.amount, -12.5)
        self.assertEqual(line.date, date(2026, 8, 1))
        self.assertEqual(line.description, "Coffee, settled")
        # Moved into August's statement, and July no longer counts it.
        await line.fetch_related("statement")
        self.assertEqual(line.statement.date_from, date(2026, 8, 1))
        july = (await self._statements())[0]
        self.assertAlmostEqual(july.computed_balance, july.opening_balance)
        self.assertFalse(account.changes_to_review)

    async def test_a_withdrawal_deletes_an_unreconciled_line(self):
        account = await self._account("ledger-7")
        await self._sync(account, [self._txn("rm-1", date(2026, 7, 3), 40.0)])
        self.assertIsNotNone(await self._line("rm-1"))
        account = await self._sync_corrections(account, removed=["rm-1"])
        self.assertIsNone(await self._line("rm-1"))
        exists = await get_model("BankStatementLine").filter(reference="rm-1").exists()
        self.assertFalse(exists)
        self.assertFalse(account.changes_to_review)

    async def test_a_reconciled_line_is_never_rewritten_only_flagged(self):
        account = await self._account("ledger-8")
        await self._sync(account, [
            self._txn("rv-1", date(2026, 7, 3), 75.0),
            self._txn("rv-2", date(2026, 7, 4), -20.0),
        ])
        [july] = await self._statements()
        await july.update(state="Reconciled")

        account = await self._sync_corrections(
            account, modified=[self._txn("rv-1", date(2026, 7, 3), 70.0)], removed=["rv-2"]
        )
        changed, withdrawn = await self._line("rv-1"), await self._line("rv-2")
        self.assertAlmostEqual(changed.amount, 75.0)
        self.assertIsNotNone(withdrawn)
        self.assertEqual(account.status, "Error")
        self.assertIn("rv-1", account.changes_to_review)
        self.assertIn("rv-2", account.changes_to_review)

        # A provider reports a correction once; the record of it outlives the next sync.
        account = await self._sync_corrections(account)
        self.assertIn("rv-1", account.changes_to_review)

    async def test_a_transaction_missing_its_id_is_reported(self):
        account = await self._account("ledger-5")
        created, account = await self._sync(
            account, [{"external_id": None, "date": date(2026, 7, 3), "amount": 5.0, "pending": False}]
        )
        self.assertEqual(created, 0)
        self.assertEqual(account.status, "Error")
        self.assertTrue(account.sync_error)

    # -- A provider that changes which vendor id it keys on (`previous_ids`) --------------

    async def _mapper_ids(self):
        mappers = await get_model("IntegrationMapper").filter(
            integration=self.integration.id, model="BankStatementLine"
        ).all()
        return {m.remote_id for m in mappers}

    async def test_a_line_stored_under_a_previous_id_is_recognised_and_rekeyed(self):
        account = await self._account("ledger-9")
        # Imported by an earlier provider version, keyed on the bank's reference.
        created, _ = await self._sync(account, [self._txn("bank-ref-1", date(2026, 7, 3), -18.0)])
        self.assertEqual(created, 1)

        # The provider now keys on its own id and names the old one as previous.
        rekeyed = dict(self._txn("own-1", date(2026, 7, 3), -18.0), previous_ids=["bank-ref-1"])
        created, account = await self._sync(account, [rekeyed])
        self.assertEqual(created, 0, "the transaction was imported a second time")
        ids = await self._mapper_ids()
        self.assertIn("own-1", ids)
        self.assertNotIn("bank-ref-1", ids)
        self.assertEqual(
            await get_model("BankStatementLine").filter(
                statement__journal=self.journal.id, amount=-18.0, date=date(2026, 7, 3)
            ).count(),
            1,
        )

        # Re-keyed: the next sync finds it by the new id alone.
        created, _ = await self._sync(account, [self._txn("own-1", date(2026, 7, 3), -18.0)])
        self.assertEqual(created, 0)

    async def test_transactions_sharing_a_previous_id_each_import(self):
        """Two movements the bank gave one reference. Keyed on the reference they used to
        collapse into one line; keyed on the provider's own ids both import, the stored
        line is claimed by exactly one of them, and the second is booked afresh."""
        account = await self._account("ledger-10")
        await self._sync(account, [self._txn("shared-ref", date(2026, 7, 5), 30.0)])
        first = dict(self._txn("own-a", date(2026, 7, 5), 30.0), previous_ids=["shared-ref"])
        second = dict(self._txn("own-b", date(2026, 7, 5), 30.0), previous_ids=["shared-ref"])
        created, _ = await self._sync(account, [first, second])
        self.assertEqual(created, 1)
        ids = await self._mapper_ids()
        self.assertTrue({"own-a", "own-b"} <= ids)
        self.assertNotIn("shared-ref", ids)

        # Fresh, with no history at all: both import.
        account = await self._account("ledger-11")
        third = dict(self._txn("own-c", date(2026, 7, 6), 12.0), previous_ids=["other-ref"])
        fourth = dict(self._txn("own-d", date(2026, 7, 6), 12.0), previous_ids=["other-ref"])
        created, _ = await self._sync(account, [third, fourth])
        self.assertEqual(created, 2)

    async def test_a_previous_id_another_transaction_answers_to_is_not_claimed(self):
        """A stale previous id must never take over a line that a transaction in the same
        pull is still keyed by."""
        account = await self._account("ledger-12")
        await self._sync(account, [self._txn("live-1", date(2026, 7, 7), 5.0)])
        stealer = dict(self._txn("new-1", date(2026, 7, 7), 7.0), previous_ids=["live-1"])
        created, _ = await self._sync(
            account, [self._txn("live-1", date(2026, 7, 7), 5.0), stealer]
        )
        self.assertEqual(created, 1)
        self.assertTrue({"live-1", "new-1"} <= await self._mapper_ids())

    async def test_a_merged_line_follows_its_claimant_and_the_other_is_noted(self):
        """The earlier code kept ONE line for two movements sharing a reference — built from
        whichever arrived first. The transaction that claims it now may be the other one: the
        unsettled line takes its figures, the second imports as its own line, and the account
        says so, naming both."""
        account = await self._account("ledger-13")
        await self._sync(account, [self._txn("merged-x", date(2026, 7, 8), 50.0)])
        claimant = dict(self._txn("own-x1", date(2026, 7, 9), 20.0), previous_ids=["merged-x"])
        other = dict(self._txn("own-x2", date(2026, 7, 8), 50.0), previous_ids=["merged-x"])
        created, account = await self._sync(account, [claimant, other])
        self.assertEqual(created, 1)

        claimed, fresh = await self._line("own-x1"), await self._line("own-x2")
        self.assertNotEqual(claimed.id, fresh.id)
        self.assertAlmostEqual(claimed.amount, 20.0)
        self.assertEqual(claimed.date, date(2026, 7, 9))
        self.assertAlmostEqual(fresh.amount, 50.0)
        self.assertEqual(fresh.date, date(2026, 7, 8))

        self.assertEqual(account.status, "Error")
        note = account.changes_to_review
        self.assertIn("merged-x", note)
        self.assertIn("20.00", note)
        self.assertIn("50.00", note)
        self.assertEqual(note.count("\n"), 0, "one note for one extra transaction")

        # Both are keyed by their own ids now: the next pull adds nothing, notes nothing.
        created, account = await self._sync(account, [claimant, other])
        self.assertEqual(created, 0)
        self.assertEqual(account.changes_to_review, note)

    async def test_a_settled_merged_line_is_only_noted(self):
        account = await self._account("ledger-14")
        await self._sync(account, [self._txn("merged-y", date(2026, 7, 10), 60.0)])
        merged = await self._line("merged-y")
        await merged.fetch_related("statement")
        await merged.statement.update(state="Reconciled")

        claimant = dict(self._txn("own-y1", date(2026, 7, 11), 25.0), previous_ids=["merged-y"])
        other = dict(self._txn("own-y2", date(2026, 7, 10), 60.0), previous_ids=["merged-y"])
        created, account = await self._sync(account, [claimant, other])
        self.assertEqual(created, 1)

        claimed = await self._line("own-y1")
        self.assertEqual(claimed.id, merged.id)
        self.assertAlmostEqual(claimed.amount, 60.0, msg="a reconciled line was rewritten")
        self.assertEqual(claimed.date, date(2026, 7, 10))
        self.assertAlmostEqual((await self._line("own-y2")).amount, 60.0)

        note = account.changes_to_review
        self.assertIn("merged-y", note)
        self.assertIn("25.00", note)
        self.assertIn("60.00", note)
        self.assertEqual(note.count("\n"), 0, "the claim and the sharer are one note")

    async def test_a_sharer_arriving_after_the_claim_is_noted(self):
        """The line was claimed in an earlier pull; the other transaction naming the same
        old id only shows up now."""
        account = await self._account("ledger-15")
        await self._sync(account, [self._txn("merged-z", date(2026, 7, 12), 15.0)])
        claimant = dict(self._txn("own-z1", date(2026, 7, 12), 15.0), previous_ids=["merged-z"])
        created, account = await self._sync(account, [claimant])
        self.assertEqual(created, 0)
        self.assertFalse(account.changes_to_review)

        late = dict(self._txn("own-z2", date(2026, 7, 13), 9.0), previous_ids=["merged-z"])
        created, account = await self._sync(account, [claimant, late])
        self.assertEqual(created, 1)
        note = account.changes_to_review
        self.assertIn("merged-z", note)
        self.assertIn("15.00", note)
        self.assertIn("9.00", note)


class TestSupportsTestModeOptIn(TestCase):
    """The Mode / Sandbox URL controls are declared on Integration and shown only where a
    category opts in. Asserted here, where this category's interface is installed."""

    async def test_this_category_opts_in(self):
        """For bank-feed PROVIDERS — not everything filed under Banking (exchange-rate sync
        shares the category and has no sandbox)."""
        from unittest.mock import patch

        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Test Mode Probe (Banking)", integration_category="Banking"
        )

        async def is_provider(self):
            return True

        with patch.object(Integration, "supports_bank_feed", is_provider):
            provider = await Integration.filter(id=integ.id).bypass_cache().first()
            self.assertTrue(provider.supports_test_mode)
        plain = await Integration.filter(id=integ.id).bypass_cache().first()
        self.assertFalse(plain.supports_test_mode)

    async def test_another_category_is_untouched(self):
        """The override narrows to its own records and delegates the rest, so installing a
        aggregator interface must not switch the control on for everything else."""
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Other Category Probe (Banking)", integration_category="Communication"
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertFalse(integ.supports_test_mode)
