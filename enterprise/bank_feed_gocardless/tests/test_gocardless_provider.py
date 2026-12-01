# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the GoCardless bank-feed provider.

Network-free: the GoCardless HTTP client is never called for the mapping/lifecycle
assertions, so these pin the request/response mapping (especially that the amount sign
is PRESERVED, not flipped) and the cooperative `_is_gocardless` delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module bank_feed_gocardless
"""

from datetime import date
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


class GoCardlessTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="bank_feed_gocardless").first()
        assert cls.module is not None, "bank_feed_gocardless must be installed for these tests"
        # Auto-registration runs in update_module_list, which the test bootstrap invokes
        # before `integrations` is installed — re-run it here (integrations is installed
        # now) to create the shared Integration record, as a real deploy startup does.
        await Module.update_module_list(skip_implicit_install=True)
        cls.integration = await Integration.filter(identifier="bank_feed_gocardless").first()
        assert cls.integration is not None, "auto-registration should create the GoCardless Integration"
        await cls.integration.update(gocardless_secret_id="sid", gocardless_secret_key="skey")

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestGoCardlessLifecycle(GoCardlessTestBase):
    async def test_auto_registers_integration(self):
        Integration = get_model("Integration")
        auto = await Integration.filter(identifier="bank_feed_gocardless").prefetch_related("module").first()
        self.assertIsNotNone(auto)
        self.assertEqual(auto.integration_category, "Banking")
        self.assertTrue(auto.image)
        self.assertEqual(auto.module.identifier, "bank_feed_gocardless")

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_bank_feed())
        self.assertTrue(await integration.bank_feed_requires_institution())
        self.assertEqual(await integration.bank_feed_min_interval(), 43200)

    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(
            name="GoCardless Bare", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"), module=self.module.id,
        )
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_non_gocardless_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Banking")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_bank_link(other)


class TestGoCardlessMapping(GoCardlessTestBase):
    async def test_amount_sign_is_preserved(self):
        # GoCardless already signs negative = money OUT, positive = money IN — which IS
        # the statement-line convention, so the amount must NOT be negated.
        Integration = get_model("Integration")
        outflow = Integration._gocardless_to_txn(
            {"transactionId": "t1", "bookingDate": "2026-07-01",
             "transactionAmount": {"amount": "-42.50", "currency": "EUR"},
             "remittanceInformationUnstructured": "Coffee"}
        )
        self.assertEqual(outflow["amount"], -42.5)  # outflow stays negative — NOT flipped
        self.assertEqual(outflow["date"], date(2026, 7, 1))
        self.assertEqual(outflow["external_id"], "t1")
        self.assertEqual(outflow["currency"], "EUR")
        self.assertEqual(outflow["description"], "Coffee")

        inflow = Integration._gocardless_to_txn(
            {"transactionId": "t2", "bookingDate": "2026-07-02",
             "transactionAmount": {"amount": "1000.00", "currency": "EUR"},
             "creditorName": "Payroll"}
        )
        self.assertEqual(inflow["amount"], 1000.0)  # inflow stays positive
        self.assertEqual(inflow["counterparty"], "Payroll")
        self.assertEqual(inflow["description"], "Payroll")

    async def test_txn_external_id_falls_back(self):
        Integration = get_model("Integration")
        txn = Integration._gocardless_to_txn(
            {"internalTransactionId": "int-9", "bookingDate": "2026-07-03",
             "transactionAmount": {"amount": "5.00", "currency": "GBP"},
             "debtorName": "Refund"}
        )
        self.assertEqual(txn["external_id"], "int-9")
        self.assertEqual(txn["reference"], "int-9")

    async def test_account_mapping(self):
        Integration = get_model("Integration")
        acc = Integration._gocardless_to_account(
            "a1",
            {"iban": "DE0001", "currency": "EUR", "owner_name": "Jane", "status": "READY"},
            {"account": {"name": "Everyday", "product": "Current Account"}},
        )
        self.assertEqual(acc["external_id"], "a1")
        self.assertEqual(acc["iban"], "DE0001")
        self.assertEqual(acc["currency"], "EUR")
        self.assertEqual(acc["type"], "Current Account")
        self.assertEqual(acc["name"], "Everyday")

    async def test_account_name_falls_back_to_owner_then_iban(self):
        Integration = get_model("Integration")
        acc = Integration._gocardless_to_account(
            "a2", {"iban": "DE0002", "currency": "EUR", "owner_name": "Owner"}, {"account": {}}
        )
        self.assertEqual(acc["name"], "Owner")
        acc2 = Integration._gocardless_to_account("a3", {"iban": "DE0003", "currency": "EUR"}, {"account": {}})
        self.assertEqual(acc2["name"], "DE0003")

    async def test_pick_balance_prefers_booked(self):
        """The balance is held against the statements, which carry booked transactions
        only — an available balance (pending holds, overdraft) is not that figure."""
        Integration = get_model("Integration")
        payload = {"balances": [
            {"balanceType": "closingBooked", "balanceAmount": {"amount": "100.00", "currency": "EUR"}},
            {"balanceType": "interimAvailable", "balanceAmount": {"amount": "250.50", "currency": "EUR"}},
        ]}
        balance, currency = Integration._gocardless_pick_balance(payload)
        self.assertEqual(balance, 100.0)
        self.assertEqual(currency, "EUR")
        payload["balances"].append(
            {"balanceType": "interimBooked", "balanceAmount": {"amount": "120.00", "currency": "EUR"}}
        )
        self.assertEqual(Integration._gocardless_pick_balance(payload), (120.0, "EUR"))

    async def test_booked_entry_without_booking_date_is_not_dropped(self):
        Integration = get_model("Integration")
        txn = Integration._gocardless_to_txn({
            "transactionId": "t9", "valueDate": "2026-07-09",
            "transactionAmount": {"amount": "-5.00", "currency": "EUR"},
        })
        self.assertEqual(txn["date"], date(2026, 7, 9))
        txn = Integration._gocardless_to_txn({
            "transactionId": "t10", "bookingDateTime": "2026-07-10T08:00:00Z",
            "transactionAmount": {"amount": "-5.00", "currency": "EUR"},
        })
        self.assertEqual(txn["date"], date(2026, 7, 10))

    async def test_pick_balance_none_when_no_match(self):
        Integration = get_model("Integration")
        payload = {"balances": [
            {"balanceType": "forwardAvailable", "balanceAmount": {"amount": "1.00", "currency": "EUR"}},
        ]}
        self.assertEqual(Integration._gocardless_pick_balance(payload), (None, None))


class TestGoCardlessDedupeKey(GoCardlessTestBase):
    """The dedupe key is GoCardless's own `internalTransactionId`. The bank's `transactionId`
    is optional, not guaranteed unique, and can change between pending and booked — keyed
    on it, two movements sharing one imported as one. It stays the line's reference, and is
    offered as a previous id so lines imported under it are recognised, not duplicated."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Company = get_model("Company")
        Journal = get_model("Journal")
        BankFeedConnection = get_model("BankFeedConnection")
        cls.company = await Company.filter().first()
        await cls.company.fetch_related("currency")
        cls.currency = cls.company.currency
        template = await Journal.resolve_default(cls.company.id, ["Bank", "Cash"])
        await template.fetch_related("default_account")
        cls.journal = (
            await Journal.create(
                name="GoCardless Dedupe Bank", type="Bank", company=cls.company.id,
                default_account=template.default_account.id, currency=cls.currency.id,
                numbering_sequence=template.numbering_sequence_id,
            )
        )[0]
        cls.connection = (
            await BankFeedConnection.create(
                name="GoCardless Dedupe", company=cls.company.id,
                integration=cls.integration.id, status="Connected",
            )
        )[0]

    async def _account(self, external_id):
        BankFeedAccount = get_model("BankFeedAccount")
        account = await BankFeedAccount.create(
            connection=self.connection.id, external_id=external_id, name="Dedupe Checking",
            journal=self.journal.id, currency=self.currency.id,
        )
        return await BankFeedAccount.filter(id=account[0].id).first()

    def _raw(self, amount, *, internal=None, bank=None, day="2026-07-01"):
        raw = {"bookingDate": day,
               "transactionAmount": {"amount": f"{amount:.2f}", "currency": self.currency.name},
               "remittanceInformationUnstructured": "Dedupe"}
        if internal:
            raw["internalTransactionId"] = internal
        if bank:
            raw["transactionId"] = bank
        return raw

    async def _sync(self, account, raws):
        from fullfinity.enterprise.bank_feed.models._statement_sync import sync_bank_account

        Integration = get_model("Integration")
        payload = {"transactions": [Integration._gocardless_to_txn(r) for r in raws],
                   "cursor": None, "balance": None, "balance_currency": None}

        async def fake_fetch(self, acc, *, date_from):
            return payload

        with patch.object(Integration, "fetch_bank_transactions", fake_fetch):
            return await sync_bank_account(account)

    async def _mapped(self):
        mappers = await get_model("IntegrationMapper").filter(
            integration=self.integration.id, model="BankStatementLine"
        ).all()
        return {m.remote_id: int(m.local_id) for m in mappers}

    async def test_keyed_by_internal_id_with_bank_id_as_reference(self):
        Integration = get_model("Integration")
        txn = Integration._gocardless_to_txn(self._raw(-9.5, internal="int-1", bank="bank-1"))
        self.assertEqual(txn["external_id"], "int-1")
        self.assertEqual(txn["reference"], "bank-1")
        self.assertEqual(txn["previous_ids"], ["bank-1"])

        account = await self._account("gc-dedupe-1")
        self.assertEqual(await self._sync(account, [self._raw(-9.5, internal="int-1", bank="bank-1")]), 1)
        mapped = await self._mapped()
        self.assertIn("int-1", mapped)
        self.assertNotIn("bank-1", mapped)
        line = await get_model("BankStatementLine").filter(id=mapped["int-1"]).first()
        self.assertEqual(line.reference, "bank-1")

    async def test_a_line_imported_under_the_bank_id_is_rekeyed_not_duplicated(self):
        account = await self._account("gc-dedupe-2")
        # What the previous version stored: the line keyed by the bank's transactionId (a
        # transaction with no internal id still falls back to it).
        await self._sync(account, [self._raw(-40.0, bank="bank-2")])
        mapped = await self._mapped()
        self.assertIn("bank-2", mapped)
        line_id = mapped["bank-2"]

        created = await self._sync(account, [self._raw(-40.0, internal="int-2", bank="bank-2")])
        self.assertEqual(created, 0, "history was imported a second time")
        mapped = await self._mapped()
        self.assertEqual(mapped.get("int-2"), line_id)
        self.assertNotIn("bank-2", mapped)
        self.assertEqual(list(mapped.values()).count(line_id), 1)

    async def test_two_transactions_sharing_a_bank_id_both_import(self):
        account = await self._account("gc-dedupe-3")
        created = await self._sync(account, [
            self._raw(25.0, internal="int-3a", bank="shared"),
            self._raw(25.0, internal="int-3b", bank="shared"),
        ])
        self.assertEqual(created, 2)
        mapped = await self._mapped()
        self.assertTrue({"int-3a", "int-3b"} <= set(mapped))
        self.assertNotEqual(mapped["int-3a"], mapped["int-3b"])
