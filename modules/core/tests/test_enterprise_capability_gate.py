# SPDX-License-Identifier: Apache-2.0
"""An enterprise RENDERER is refused server-side, whoever declares it.

The data gate asks "whose records is this". That is the right question for a read or a write and
no question at all for a renderer: a custom module can declare `type: Gantt` (or
`client_action: FinancialReport`) against its OWN free model, touch nothing licensed, and be
handed the real enterprise component. Nothing licensed is read, so the data gate never fires.

So the capability gate asks the other question — "whose renderer is this" — keyed on the name
the frontend dispatches on, at the two points a capability becomes reachable: view composition
and action building. These tests use a FREE model (`Contact`) on purpose: that is the case the
data gate cannot see.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k EnterpriseCapabilityGate
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model
from fullfinity.engine import config as config_module
from fullfinity.engine.licensing import check
from fullfinity.engine.action_builder import (
    LOCKED_CAPABILITY,
    capability_gate,
    get_action,
    process_views,
)

_MISSING = object()

_GANTT_ARCH = [
    {
        "default_scale": "week",
        "content": [
            {"type": "field", "name": "name", "display_mode": "title"},
        ],
    }
]

_LIST_ARCH = [{"content": [{"type": "field", "name": "name"}]}]


class TestEnterpriseCapabilityGate(TestCase):
    """"Unlicensed" is produced honestly, not injected.

    There is no `_state=` seam here on purpose — composition and action building reach the
    sealed gate through a C symbol, which is the whole point, so a test cannot hand them a
    fake licence. Instead the INSTALL is made unlicensed for the duration: the runner's own
    bypass off, and the vendor `LICENSE_KEY` (present in this repo's `config.local.yaml`, since
    our own dev boxes are licensed) removed from the loaded config. That is the real state a
    lapsed self-hosted instance is in, decided by the same code path a customer's would be.
    """

    async def setUp(self):
        self._orig_bypass = check._TEST_LICENSE_BYPASS
        self._saved_key = _MISSING
        registry = await get_model("ModelRegistry").filter(name="Contact").first()
        self.assertIsNotNone(registry, "the Contact model is registered")

        UiView = get_model("UiView")
        self.gantt_view = await UiView.create(
            name="capgate_contact_gantt_view",
            identifier="capgate_contact_gantt_view",
            type="Gantt",
            model="Contact",
            module="core",
            arch=_GANTT_ARCH,
        )
        self.list_view = await UiView.create(
            name="capgate_contact_list_view",
            identifier="capgate_contact_list_view",
            type="List",
            model="Contact",
            module="core",
            arch=_LIST_ARCH,
        )
        self.mixed_action = await get_model("WindowAction").create(
            name="Capgate Contacts",
            identifier="capgate_contacts_action",
            model=registry.id,
            module="core",
            modes="List,Gantt",
            views=[["link", [self.list_view[0].id, self.gantt_view[0].id]]],
        )
        self.client_action = await get_model("WindowAction").create(
            name="Capgate Report",
            identifier="capgate_report_action",
            model=registry.id,
            module="core",
            type="Client",
            client_action="FinancialReport",
        )

    async def tearDown(self):
        if self._saved_key is not _MISSING:
            config_module.GLOBAL_CONFIG["LICENSE_KEY"] = self._saved_key
        check.set_test_license_bypass(self._orig_bypass)
        await check._invalidate_config_cache()

    async def _unlicensed(self):
        check.set_test_license_bypass(False)
        self._saved_key = config_module.GLOBAL_CONFIG.pop("LICENSE_KEY", _MISSING)
        await check._invalidate_config_cache()
        self.assertIsNotNone(
            await capability_gate(),
            "the fixture failed to make this install unlicensed — every assertion below "
            "would pass vacuously, so fail here instead",
        )

    async def _licensed(self):
        check.set_test_license_bypass(True)
        await check._invalidate_config_cache()

    # ---- composition

    async def test_composition_drops_a_gated_view_type_on_a_free_model(self):
        await self._unlicensed()
        arch, fields = await process_views(_GANTT_ARCH, view_model="Contact", view_type="Gantt")
        self.assertEqual(
            (arch, fields),
            ([], []),
            "an unlicensed install must not be served a Gantt arch — the declaring module and "
            "the model it points at are both free, so nothing else would refuse it",
        )

    async def test_composition_serves_a_gated_view_type_when_licensed(self):
        await self._licensed()
        arch, _fields = await process_views(_GANTT_ARCH, view_model="Contact", view_type="Gantt")
        self.assertTrue(arch, "a licensed install gets the real arch")

    async def test_composition_leaves_free_view_types_alone(self):
        await self._unlicensed()
        arch, _fields = await process_views(_LIST_ARCH, view_model="Contact", view_type="List")
        self.assertTrue(
            arch,
            "the gate keys on the capability NAME — a free view type composes normally on an "
            "unlicensed install, licence or no licence",
        )

    # ---- action building

    async def test_a_gated_client_action_is_replaced_by_the_locked_marker(self):
        await self._unlicensed()
        payload = await get_action(identifier="capgate_report_action")
        self.assertEqual(payload["client_action"], LOCKED_CAPABILITY)
        self.assertEqual(
            payload["locked_capability"],
            "FinancialReport",
            "the payload names what was locked so the client can say which feature it is",
        )

    async def test_a_licensed_client_action_is_served_verbatim(self):
        await self._licensed()
        payload = await get_action(identifier="capgate_report_action")
        self.assertEqual(payload["client_action"], "FinancialReport")
        self.assertIsNone(payload["locked_capability"])

    async def test_a_gated_view_type_is_dropped_without_disturbing_free_modes(self):
        await self._unlicensed()
        payload = await get_action(identifier="capgate_contacts_action")
        types = [v["type"] for v in payload["views"]]
        self.assertEqual(
            types,
            ["List"],
            "Gantt is dropped from the action's modes; the List beside it is untouched — "
            "removing a free mode along with the licensed one would be a free feature lost "
            "to a licence gate",
        )
        self.assertIsNone(
            payload["locked_capability"],
            "the action still has a working view, so it is not the locked panel",
        )
        self.assertIsNone(payload["client_action"])

    async def test_an_action_left_with_nothing_becomes_the_locked_panel(self):
        await self._unlicensed()
        await self.mixed_action[0].update(modes="Gantt")
        await get_model("WindowAction").update(
            self.mixed_action, views=[["unlink", [self.list_view[0].id]]]
        )
        payload = await get_action(identifier="capgate_contacts_action")
        self.assertEqual(payload["views"], [])
        self.assertEqual(payload["client_action"], LOCKED_CAPABILITY)
        self.assertEqual(payload["locked_capability"], "Gantt")

    async def test_all_modes_survive_when_licensed(self):
        await self._licensed()
        payload = await get_action(identifier="capgate_contacts_action")
        self.assertEqual([v["type"] for v in payload["views"]], ["List", "Gantt"])

    # ---- the gate itself

    async def test_the_gate_returns_none_when_licensed(self):
        await self._licensed()
        self.assertIsNone(
            await capability_gate(),
            "None means unrestricted, so every call site skips per-name work on the common path",
        )

    async def test_the_predicate_allows_free_names_and_refuses_gated_ones(self):
        await self._unlicensed()
        allows = await capability_gate()
        self.assertIsNotNone(allows)
        for free_name in ("Form", "List", "Kanban", "Map", "Collaborate", "PosRegister", None):
            self.assertTrue(allows(free_name), f"{free_name} is free vocabulary")
        for gated in ("Gantt", "FieldDeck", "FinancialReport", "Shopfloor"):
            self.assertFalse(allows(gated), f"{gated} is a licensed capability")
