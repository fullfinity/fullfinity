# SPDX-License-Identifier: Apache-2.0
"""A freshly installed module starts its schema-ledger mark at the ledger's END.

Its tables are built from the current models, so every recorded change is history that is
already true. The mark used to stay 0 — `max_id` was written "to stamp fresh installs" and never
called — and the first upgrade then replayed the whole ledger against tables that never had those
columns. It surfaced as a fresh database whose first `-u` failed on CRM's renaming of a choice in
a field that a later entry deleted; every new install (a customer's included) was exposed as the
ledgers grew.

The test database is a fresh install, so every installed module must sit exactly at its max.
"""

import os

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.schema_changes import max_id
from fullfinity.engine.testing import TestCase


class TestInstallStampsSchemaLedger(TestCase):
    async def test_every_installed_module_starts_at_its_ledger_end(self):
        with elevate():
            modules = await get_model("Module").filter(state="Installed").all()
        behind = []
        for module in modules:
            if not module.path:
                continue
            expected = max_id(os.path.abspath(module.path))
            if expected and module.schema_applied_id != expected:
                behind.append(f"{module.identifier}: mark {module.schema_applied_id}, ledger {expected}")
        self.assertEqual(behind, [], "Installed modules not stamped at their ledger's end — the first "
                         "upgrade would replay history: " + "; ".join(behind))

    async def test_a_ledger_with_entries_exists(self):
        # Guard the guard: if no installed module had a ledger, the test above proves nothing.
        with elevate():
            modules = await get_model("Module").filter(state="Installed").all()
        self.assertTrue(any(m.path and max_id(os.path.abspath(m.path)) for m in modules))
