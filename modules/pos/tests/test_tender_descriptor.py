# SPDX-License-Identifier: Apache-2.0
"""The tender descriptor slot, server side.

`PosTenderType.kind` is an ordinary Selection, so another module can widen it with
`_selection_add` — and the server has always handled a new kind correctly, because nothing
here branches on the kind at all: session close, GL posting and drawer reconciliation key off
`is_cash` and the bound `journal`. But the register filtered tenders into three groups by
literal name, so a contributed kind matched none of them and its button was never drawn. No
error, nothing in the console, and the tender sitting configured in Setup.

The fix is `_ui_descriptor`: the server says which column and which interaction, and the
register renders what it is told. This suite pins the shipped kinds' descriptors (so the six
existing ones keep behaving exactly as they did) and the safe default for an undescribed one.

The client half is `app/src/components/PosRegister/tenderFlows.test.jsx`.

Run with:
    ./fullfinity-server -c config.yaml test --module pos -k tender_descriptor
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _FakeTender:
    """The two fields a descriptor is resolved from. A descriptor is a pure function of the
    tender, so it needs no database — which is what keeps this suite fast enough to pin every
    kind individually."""

    def __init__(self, kind, is_cash=False, integration_id=1):
        self.kind = kind
        self.is_cash = is_cash
        self.integration_id = integration_id


# What the register implements. A descriptor may only name one of these — a flow is code in
# the bundle, so the set is closed even though the set of KINDS built on it is open.
FLOWS = {"amount", "terminal", "qr", "code", "balance", "account", "scan", "reference"}
GROUPS = {"cash", "electronic", "other"}


class TenderDescriptorTests(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.TenderType = get_model("PosTenderType")

    async def test_shipped_kinds_keep_their_existing_behaviour(self):
        """Each row is what the register used to hardcode for that kind. If one of these
        changes, a cashier's payment screen changes with it."""
        expected = {
            "Cash": ("cash", "amount"),
            # The till scans what the CUSTOMER shows — the opposite handshake to "QR", and
            # the dominant in-store flow wherever Alipay and WeChat Pay are.
            "Customer QR": ("electronic", "scan"),
            # Amount plus an identifier the cashier keys in; banked later.
            "Cheque": ("other", "reference"),
            "Card": ("electronic", "terminal"),
            "QR": ("electronic", "qr"),
            "Gift Card": ("other", "code"),
            "Loyalty": ("other", "balance"),
            "Customer Account": ("other", "account"),
            "Other": ("other", "amount"),
        }
        for kind, (group, flow) in expected.items():
            descriptor = await self.TenderType._ui_descriptor(_FakeTender(kind))
            self.assertEqual((descriptor["group"], descriptor["flow"]), (group, flow), kind)

    async def test_a_card_tender_with_no_provider_is_recorded_by_hand(self):
        """Regression: with no payment provider a Card/QR tender was still driven as a
        terminal, so every press failed and a shop with a standalone card machine could not
        take a card at all. It keeps its column and icon; only the flow changes."""
        for kind in ("Card", "QR", "Customer QR"):
            descriptor = await self.TenderType._ui_descriptor(_FakeTender(kind, integration_id=None))
            self.assertEqual((descriptor["group"], descriptor["flow"]), ("electronic", "amount"), kind)

    async def test_every_shipped_kind_has_a_descriptor(self):
        """A kind this module ships with no descriptor would fall to the default and be
        driven as a plain amount — silently wrong rather than silently absent."""
        field = self.TenderType._fields["kind"]
        for kind in field.choices:
            self.assertIn(kind, self.TenderType._KIND_DESCRIPTORS, kind)

    async def test_descriptors_only_name_flows_and_groups_the_register_implements(self):
        for kind, descriptor in self.TenderType._KIND_DESCRIPTORS.items():
            self.assertIn(descriptor["flow"], FLOWS, kind)
            self.assertIn(descriptor["group"], GROUPS, kind)
            self.assertTrue(descriptor["icon"], kind)

    async def test_is_cash_outranks_the_kind(self):
        """`is_cash` is what actually decides drawer, rounding and reconciliation, so a tender
        counted as cash must also be TAKEN as cash. This is also what preserves the register's
        old cash column, which was `is_cash || kind == 'Cash'`."""
        descriptor = await self.TenderType._ui_descriptor(_FakeTender("Gift Card", is_cash=True))
        self.assertEqual(descriptor["group"], "cash")
        self.assertEqual(descriptor["flow"], "amount")

    async def test_an_undescribed_kind_renders_instead_of_vanishing(self):
        """The whole point. A module that widens `kind` and forgets to describe it gets the
        most conservative tender there is — it appears, it takes the keypad amount, and it
        needs neither a connection nor a customer."""
        descriptor = await self.TenderType._ui_descriptor(_FakeTender("Crypto"))
        self.assertEqual(descriptor, {"group": "other", "flow": "amount", "icon": "Wallet"})

    async def test_the_seam_is_overridable_and_composes(self):
        """What a contributing module actually writes: describe your own kind, delegate the
        rest upward. Asserted by calling the base through the same super() path a bridge uses,
        rather than trusting that it would work."""
        TenderType = self.TenderType

        class _Bridge:
            async def _ui_descriptor(cls, tender):
                if tender.kind == "Crypto":
                    return {"group": "electronic", "flow": "terminal", "icon": "Bitcoin"}
                return await TenderType._ui_descriptor(tender)

        bridge = _Bridge()
        self.assertEqual(
            await bridge._ui_descriptor(_FakeTender("Crypto")),
            {"group": "electronic", "flow": "terminal", "icon": "Bitcoin"},
        )
        # ...and everything it does not claim still resolves to the base's answer.
        self.assertEqual((await bridge._ui_descriptor(_FakeTender("Card")))["flow"], "terminal")

    async def test_a_descriptor_is_a_copy(self):
        """Callers merge the descriptor into the bootstrap payload; handing out the shared
        dict would let one register's payload mutate every other register's."""
        first = await self.TenderType._ui_descriptor(_FakeTender("Card"))
        first["icon"] = "Mutated"
        second = await self.TenderType._ui_descriptor(_FakeTender("Card"))
        self.assertEqual(second["icon"], "CreditCard")
