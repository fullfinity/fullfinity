# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixture for the `rename_payment_batch_identifiers` ledger entry: a database installed while
the payment batch's records were named for SEPA keeps ONE copy of each after the upgrade.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting -k test_payment_batch_identifiers
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.accounting.migrations import (
    _RENAMED_IDENTIFIERS, rename_payment_batch_identifiers,
)


class TestPaymentBatchIdentifiers(TestCase):
    async def _set_identifier(self, model_name, current, new):
        table = self.env.model_registry[model_name]["_table_name"]
        await self.env.conn.execute(f'UPDATE "{table}" SET identifier = $2 WHERE identifier = $1', current, new)

    async def _ids(self, model_name, identifier):
        return await get_model(model_name).filter(identifier=identifier).include_archived().values_list("id", flat=True).all()

    async def test_old_rows_take_the_new_names(self):
        # Put the database back in its pre-rename state: the shipped rows under their old names.
        before = {}
        for model_name, renames in _RENAMED_IDENTIFIERS.items():
            for old, new in renames.items():
                ids = await self._ids(model_name, new)
                self.assertEqual(len(ids), 1, f"{model_name} {new} is shipped once")
                before[(model_name, new)] = ids[0]
                await self._set_identifier(model_name, new, old)

        await rename_payment_batch_identifiers(self.env)
        await rename_payment_batch_identifiers(self.env)  # idempotent

        for model_name, renames in _RENAMED_IDENTIFIERS.items():
            for old, new in renames.items():
                self.assertEqual(await self._ids(model_name, old), [])
                self.assertEqual(await self._ids(model_name, new), [before[(model_name, new)]],
                                 f"{model_name} {old} → {new} kept its row")
