# SPDX-License-Identifier: Apache-2.0
"""The standalone module-list refresh (the Apps screen's button, `--update-module-list`) writes
records derived from the manifests, so it needs a schema that matches the code. On a database
whose code moved ahead without an upgrade it would write to tables and columns that do not exist
yet — so it refuses, naming what is missing, and says to run the upgrade.

Run: ./fullfinity-server -c config.yaml test --module core -k schema_behind_its_code
"""
from unittest.mock import patch

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestModuleListRefusesASchemaBehindItsCode(TestCase):
    async def test_an_up_to_date_database_has_no_lag(self):
        """No false alarm: a database synced to its code refreshes as before."""
        self.assertEqual(await get_model("Module")._schema_lag(), [])

    async def test_a_missing_model_or_field_is_refused_by_name(self):
        Module = get_model("Module")
        real = await Module.get_registry_from_db()
        behind = {name: dict(model) for name, model in real.items() if name != "IntegrationKind"}
        behind["Module"] = dict(real["Module"], fields={
            name: info for name, info in real["Module"]["fields"].items() if name != "license"
        })

        async def synced_before_this_release(cls):
            return behind

        with patch.object(Module, "get_registry_from_db", classmethod(synced_before_this_release)):
            self.assertEqual(sorted(await Module._schema_lag()), ["IntegrationKind", "Module.license"])
            with self.assertRaises(UserError) as raised:
                await Module.update_module_list(skip_implicit_install=True)
        self.assertIn("Run the upgrade first", str(raised.exception))
        self.assertIn("IntegrationKind", str(raised.exception))

    async def test_an_unreplayed_ledger_entry_is_lag(self):
        """A rename or data step not yet replayed is lag too: only a full upgrade runs it."""
        Module = get_model("Module")
        integrations = await Module.filter(identifier="integrations").first()
        await self.env.conn.execute(
            "UPDATE module SET schema_applied_id = 0 WHERE id = $1", integrations.id)
        self.assertIn("integrations", await Module._schema_lag())
