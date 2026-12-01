# SPDX-License-Identifier: Apache-2.0
"""A stored compute is fresh on the record you just wrote to.

`update()` refreshes the field it wrote, and the cascade recomputes and persists whatever
depends on it — but the cascade runs on rows it loaded itself, so publishing the result
only to live PAGES left the caller's own instance holding the pre-write value while the
database held the new one:

    lead.probability      -> 80      (refreshed)
    lead.expected_revenue -> 5000    (STALE)
    row in the database   -> 8000    (correct)

`create()` never goes through the deferred cascade, so it always looked right, which made
the difference read as an ORM quirk rather than a gap. It is not a quirk — a debugging
probe (`pass  # PROBE: instance publishing disabled`) disabled the instance publish and was
committed in `d18ae9fb9`.

The failure is a silently wrong NUMBER on a record in hand, which is the worst shape for an
accounting system: nothing raises, and the value looks authoritative.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k test_cascade_publishes
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestStoredComputeIsFreshAfterUpdate(TestCase):
    async def test_dependent_compute_refreshes_on_the_written_instance(self):
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Cascade Publish Lead", opportunity_amount=10000, probability=50
        )
        lead = lead[0] if not hasattr(lead, "id") else lead
        self.assertAlmostEqual(float(lead.expected_revenue), 5000.0, places=2)

        await lead.update(probability=80)

        self.assertAlmostEqual(
            float(lead.expected_revenue), 8000.0, places=2,
            msg="the stored compute is stale on the very instance that was just written",
        )

    async def test_the_database_agrees_with_the_instance(self):
        """Both must be right — a publish that skipped the write would also 'pass'."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Cascade Publish Parity", opportunity_amount=4000, probability=25
        )
        lead = lead[0] if not hasattr(lead, "id") else lead
        await lead.update(probability=75)

        fresh = await CrmLead.filter(id=lead.id).first()
        self.assertAlmostEqual(float(fresh.expected_revenue), 3000.0, places=2)
        self.assertAlmostEqual(
            float(lead.expected_revenue), float(fresh.expected_revenue), places=2,
            msg="the instance and the database disagree about a stored compute",
        )

    async def test_publishing_does_not_make_the_record_dirty(self):
        """The published value is what the database already holds, so it must land as the
        committed baseline. Adopting it as a pending change would flush it straight back —
        a write per cascade, forever."""
        CrmLead = get_model("CrmLead")

        lead = await CrmLead.create(
            name="Cascade Publish Clean", opportunity_amount=1000, probability=10
        )
        lead = lead[0] if not hasattr(lead, "id") else lead
        await lead.update(probability=20)

        baseline = getattr(lead, "_original_data", None)
        if isinstance(baseline, dict) and "expected_revenue" in baseline:
            self.assertAlmostEqual(
                float(baseline["expected_revenue"]), float(lead.expected_revenue), places=2,
                msg="the published value reads as a pending edit rather than committed state",
            )

    async def test_the_probe_has_not_come_back(self):
        """It was committed once already, in a commit whose subject was a cascade fix."""
        import inspect

        from fullfinity.engine import models

        self.assertNotIn(
            "PROBE: instance publishing disabled", inspect.getsource(models),
            "the instance-publish probe is back — stored computes will read stale again",
        )
