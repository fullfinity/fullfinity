# SPDX-License-Identifier: Apache-2.0
"""Guard: a linkButton's ``groups`` removes the READ, not just the button.

A linkButton is a stat button: its ``name`` is a field on the record, and the composed
view puts every named node into the list of fields the server fetches for the form. Those
values are counts of the records the button opens — ``SaleOrder.mo_count`` counts
Manufacturing Orders — so producing one is a read of the app the button navigates to.

That made ``groups`` unusable as written. Filtered on the client only, the button vanished
while its field stayed in the fetch list, the compute still ran, and a user without the
other app was refused at the RECORD: a sales user with no Manufacturing access could not
open a sale order at all, whether or not the button was gated.

So the gate runs during view composition and does both halves. This pins them together —
dropping the node while leaving the field fetched is the exact bug it was written for.
"""

from fullfinity.engine.action_builder import apply_view_gating
from fullfinity.engine.testing import TestCase

# The role the block below runs as, and a group it deliberately does not hold — the
# cross-app case this gate exists for (an internal user with no Manufacturing access).
# `core_internal` so the test stands up under a core-only run as well as the full suite.
HELD = "core_internal"
UNHELD = "mrp_user_group"


def _arch(groups):
    return [
        {"type": "linkButton", "name": "mo_count",
         "properties": {"label": "Manufacturing", "method": "action_view_mos", "groups": groups}},
        {"type": "linkButton", "name": "invoices_count",
         "properties": {"label": "Invoices", "method": "action_view_invoices"}},
        {"type": "field", "name": "contact", "properties": {"widget": "DataCombo"}},
    ]


class TestLinkButtonGroupGate(TestCase):
    async def _gate(self, arch, fields):
        """Compose the arch as a real internal user — ACL enforced, ambient `elevate` off,
        which is how the gate runs when a form is actually opened."""
        async with self.act_as_role(HELD):
            # A core model, so a core-only run stands this up too; the gate reads only the arch.
            await apply_view_gating(arch, "Contact", fields)
        return arch, fields

    async def test_ungated_button_survives(self):
        arch, fields = await self._gate(_arch(None), ["mo_count", "invoices_count", "contact"])
        self.assertIn("mo_count", [n.get("name") for n in arch])
        self.assertEqual(fields, ["mo_count", "invoices_count", "contact"])

    async def test_gated_button_is_dropped_and_its_field_unfetched(self):
        arch, fields = await self._gate(_arch([UNHELD]), ["mo_count", "invoices_count", "contact"])
        names = [n.get("name") for n in arch]
        self.assertNotIn("mo_count", names, "gated linkButton should be removed from the arch")
        # The half that actually stops the permission error: no compute, no cross-app read.
        self.assertNotIn("mo_count", fields, "gated linkButton's stat field must not be fetched")
        # Everything else is untouched.
        self.assertIn("invoices_count", names)
        self.assertEqual(fields, ["invoices_count", "contact"])

    async def test_field_still_bound_elsewhere_keeps_being_fetched(self):
        """A hidden field node may bind the same name to drive a `visible` rule.

        The button goes; the value stays, because something else still asks for it. Only
        names nothing binds any more leave the fetch list.
        """
        arch = _arch([UNHELD])
        arch.append({"type": "field", "name": "mo_count", "properties": {"visible": False}})
        arch, fields = await self._gate(arch, ["mo_count", "contact"])
        self.assertNotIn(
            "mo_count", [n.get("name") for n in arch if n.get("type") == "linkButton"]
        )
        self.assertIn("mo_count", fields)

    async def test_unnamed_fetch_paths_are_not_collateral(self):
        """The fetch list also carries paths no node is named for — a Monetary's currency
        field, a prefix/suffix field. Dropping a button must not take those with it."""
        arch, fields = await self._gate(
            _arch([UNHELD]), ["mo_count", "company__currency", "contact"]
        )
        self.assertEqual(fields, ["company__currency", "contact"])

    async def test_held_group_keeps_the_button(self):
        arch, fields = await self._gate(_arch([HELD]), ["mo_count", "contact"])
        self.assertIn("mo_count", [n.get("name") for n in arch])
        self.assertIn("mo_count", fields)

    async def test_elevated_composition_is_untouched(self):
        """`elevate` lifts permissions, so a gated button is not dropped under it."""
        arch, fields = _arch([UNHELD]), ["mo_count", "contact"]
        await apply_view_gating(arch, "Contact", fields)   # suite runs elevated
        self.assertIn("mo_count", [n.get("name") for n in arch])
        self.assertIn("mo_count", fields)
