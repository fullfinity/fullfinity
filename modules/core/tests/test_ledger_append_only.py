# SPDX-License-Identifier: Apache-2.0
"""A schema-change id, once it exists, may never stop existing.

A database's replay clock is a high-water MARK (`Module.schema_applied_id`), not a set of
applied ids. So code that no longer ships an id a database has already applied reads as a
DOWNGRADE, and the upgrade refuses outright — not just that module, the whole run. The
damage lands on whoever already upgraded, long after the deletion looked harmless.

That is not hypothetical: `inventory` id 40 (a `data` hook) was deleted between commits
because a later design made it unnecessary, and the next `-u all` on a database that had
already replayed it failed with "DB at schema id 40, installed code only ships up to 39".

The release-tag ratchet already covers this — but only from a TAG, and databases are
upgraded from the tree continuously, so an id can be applied and withdrawn entirely inside
one release window. This is the layer that speaks then: each module's baseline records the
ids it has ever carried, and the gate fails while any of them is missing from the ledger.
"""

import json
import os
import shutil
import tempfile

from fullfinity.engine.schema_baseline import (
    baseline_change_ids,
    baseline_path,
    save_baseline,
    withdrawn_change_ids,
)
from fullfinity.engine.testing import TestCase

_SURFACE = {"Widget": {"__module__": "m", "__table__": "widget"}}


def _write_ledger(module_dir, ids):
    body = "changes:\n" + "".join(
        f"- id: {i}\n  module: m\n  model: Widget\n  action: delete\n  field: f{i}\n" for i in ids
    )
    with open(os.path.join(module_dir, "schema_changes.yaml"), "w") as fh:
        fh.write(body if ids else "changes: []\n")


class LedgerAppendOnlyTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.module_dir = tempfile.mkdtemp(prefix="ledger_gate_")
        self.addCleanup(shutil.rmtree, self.module_dir, True)

    async def test_snapshot_records_the_ledger_ids(self):
        _write_ledger(self.module_dir, [1, 2])
        save_baseline(self.module_dir, _SURFACE)
        self.assertEqual(baseline_change_ids(self.module_dir), [1, 2])
        self.assertEqual(withdrawn_change_ids(self.module_dir), [])

    async def test_a_withdrawn_id_is_reported(self):
        _write_ledger(self.module_dir, [1, 2])
        save_baseline(self.module_dir, _SURFACE)

        _write_ledger(self.module_dir, [1])  # id 2 deleted
        self.assertEqual(withdrawn_change_ids(self.module_dir), [2])

    async def test_re_snapshotting_cannot_launder_a_deletion(self):
        """The record is append-only too — otherwise the fix for a red gate is to re-run
        `resolve --snapshot`, which would forget the id and leave upgraded databases stuck
        with nothing to point at."""
        _write_ledger(self.module_dir, [1, 2])
        save_baseline(self.module_dir, _SURFACE)

        _write_ledger(self.module_dir, [1])
        save_baseline(self.module_dir, _SURFACE)  # the launder attempt

        self.assertEqual(baseline_change_ids(self.module_dir), [1, 2], "the id must survive")
        self.assertEqual(withdrawn_change_ids(self.module_dir), [2])

    async def test_gaps_in_the_ledger_are_not_violations(self):
        """Only ids that were RECORDED count. Several modules legitimately start above 1:
        the per-module ledger split kept each module's ids from the old global sequence, so
        `helpdesk_livechat` owns a single entry numbered 2. A gap is not a withdrawal."""
        _write_ledger(self.module_dir, [2, 5])
        save_baseline(self.module_dir, _SURFACE)
        self.assertEqual(withdrawn_change_ids(self.module_dir), [])

    async def test_a_surfaceless_module_still_records_its_ids(self):
        """A module can own no stored fields and still carry ledger history (a `data` hook,
        an anchor rename). Dropping its baseline for having an empty surface would drop the
        id record with it."""
        _write_ledger(self.module_dir, [1])
        save_baseline(self.module_dir, {})

        self.assertTrue(os.path.isfile(baseline_path(self.module_dir)))
        self.assertEqual(baseline_change_ids(self.module_dir), [1])

    async def test_no_ledger_and_no_surface_writes_nothing(self):
        """The pre-existing behaviour is intact: nothing to record means no baseline file."""
        _write_ledger(self.module_dir, [])
        save_baseline(self.module_dir, {})
        self.assertFalse(os.path.isfile(baseline_path(self.module_dir)))

    async def test_shipped_baselines_record_their_ledgers(self):
        """Every shipped module with a ledger carries the record — so the gate is armed for
        all of them, not only ones re-snapshotted since."""
        from fullfinity.engine.schema_baseline import (
            discover_product_modules,
            module_dirs_by_identifier,
        )
        from fullfinity.engine.schema_changes import load_ledger

        unarmed = []
        for identifier, module_dir in module_dirs_by_identifier(discover_product_modules()).items():
            ids = {entry["id"] for entry in load_ledger(module_dir)}
            if not ids or not os.path.isfile(baseline_path(module_dir)):
                continue
            if not ids <= set(baseline_change_ids(module_dir)):
                unarmed.append(identifier)
        self.assertEqual(
            unarmed, [],
            "these modules ship ledger entries their baseline never recorded — run "
            f"`resolve --snapshot --module <id>`: {unarmed}",
        )
