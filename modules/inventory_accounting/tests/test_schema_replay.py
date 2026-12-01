# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for inventory-accounting `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by
example, so the schema gate requires a fixture that exercises it on a real database.
"""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.inventory_accounting.migrations import rename_grni_config_key


class RenameGrniConfigKeyTest(TestCase):
    """`data` id=2: carry the GR/IR-interim config override from the old field-name key
    ``default_stock_input_account`` to ``default_grni_account``."""

    async def test_carries_company_override(self):
        CompanyConfig = get_model("CompanyConfig")
        Company = get_model("Company")
        Account = get_model("Account")
        Currency = get_model("Currency")

        cur = await Currency.filter().first()
        company = (await Company.create(name="GRNI Key Co", currency=cur.id))[0]
        account = (await Account.create(
            code="GRNI-KEY", name="Interim Clearing", type="Current Assets",
        ))[0]

        # Simulate a pre-rename DB: the override stored under the OLD key.
        await CompanyConfig.set_value("default_stock_input_account", account.id, company.id)

        await rename_grni_config_key(self.env)

        # The row is now keyed under the new name (assert on the row directly — get_value
        # caches per-env, so an earlier read of the new key would mask the DB change).
        new_row = await CompanyConfig.filter(
            key="default_grni_account", company__id=company.id
        ).first()
        self.assertIsNotNone(new_row)
        self.assertEqual(CompanyConfig._deserialize(new_row.value), account.id)
        self.assertIsNone(
            await CompanyConfig.filter(
                key="default_stock_input_account", company__id=company.id
            ).first()
        )

    async def test_idempotent_no_old_row(self):
        # A fresh install (no old-keyed row) is a clean no-op.
        await rename_grni_config_key(self.env)

    async def test_does_not_clobber_existing_new_key(self):
        CompanyConfig = get_model("CompanyConfig")
        Company = get_model("Company")
        Account = get_model("Account")
        Currency = get_model("Currency")

        cur = await Currency.filter().first()
        company = (await Company.create(name="GRNI Both Co", currency=cur.id))[0]
        old_acct = (await Account.create(code="GRNI-OLD", name="Old", type="Current Assets"))[0]
        new_acct = (await Account.create(code="GRNI-NEW", name="New", type="Current Assets"))[0]

        await CompanyConfig.set_value("default_stock_input_account", old_acct.id, company.id)
        await CompanyConfig.set_value("default_grni_account", new_acct.id, company.id)

        await rename_grni_config_key(self.env)

        # The already-present new-key value wins; no duplicate row is created.
        self.assertEqual(
            await CompanyConfig.get_value("default_grni_account", company.id), new_acct.id
        )
        rows = await CompanyConfig.filter(
            key="default_grni_account", company__id=company.id
        ).all()
        self.assertEqual(len(rows), 1)
