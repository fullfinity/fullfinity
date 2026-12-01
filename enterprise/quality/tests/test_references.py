# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A check and an alert are named by their reference (QC-00012, QA-00003) from the moment they
are created. Their reference is built from the id, and it used to be computed before the row
had one, so every check and alert was named "New". Also the fixture for ledger entry 4
(`number_unnamed_references`), which names the ones saved that way.

Run with:
    ./fullfinity-server -c config.yaml test --module quality -k references
"""

from fullfinity.engine.base import Model, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.quality.migrations import number_unnamed_references


class TestReferences(TestCase):
    async def setUp(self):
        self.Check = get_model("QualityCheck")
        self.Alert = get_model("QualityAlert")
        self.point = (await get_model("QualityControlPoint").create(
            name="Reference point", check_type="Pass-Fail", frequency="Every"
        ))[0]

    async def test_a_new_check_and_alert_carry_their_reference(self):
        check = (await self.Check.create(control_point=self.point.id))[0]
        alert = (await self.Alert.create(title="Scratched panel"))[0]
        await Model.flush()  # raw SQL reads below: land the buffered writes first
        for model, record, prefix in ((self.Check, check, "QC"), (self.Alert, alert, "QA")):
            stored = await self.env.conn.fetchval(
                f'SELECT name FROM "{model._table_name}" WHERE id = $1', record.id
            )
            self.assertEqual(stored, f"{prefix}-{str(record.id).zfill(5)}")

    async def test_migration_names_those_saved_as_new(self):
        check = (await self.Check.create(control_point=self.point.id))[0]
        alert = (await self.Alert.create(title="Saved unnamed"))[0]
        await Model.flush()
        for model, record in ((self.Check, check), (self.Alert, alert)):
            await self.env.conn.execute(
                f'UPDATE "{model._table_name}" SET name = \'New\' WHERE id = $1', record.id
            )

        await number_unnamed_references(self.env)
        await number_unnamed_references(self.env)  # a replay changes nothing

        for model, record, prefix in ((self.Check, check, "QC"), (self.Alert, alert, "QA")):
            stored = await self.env.conn.fetchval(
                f'SELECT name FROM "{model._table_name}" WHERE id = $1', record.id
            )
            self.assertEqual(stored, f"{prefix}-{str(record.id).zfill(5)}")
