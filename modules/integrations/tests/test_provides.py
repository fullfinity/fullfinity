# SPDX-License-Identifier: Apache-2.0
"""`provides` — how code finds interchangeable providers, separate from the catalogue shelf.

The category used to do both jobs, so renaming a shelf silently stopped every payment,
carrier or bank-feed lookup that keyed on its text, and nothing raised. These pin the one
answer that replaced it: the registry links each module's declared kinds, `providers()` /
`does_provide()` read them, and asking for a kind nobody ships raises instead of finding
nothing.

Run: ./fullfinity-server -c config.yaml test --module integrations -k test_provides
"""

from fullfinity.engine.base import ConfigurationError, ValidationError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.module import _load_manifest


class TestProvides(TestCase):
    async def test_the_shipped_kinds_are_seeded(self):
        codes = {k.code for k in await get_model("IntegrationKind").filter().all()}
        self.assertLessEqual({"payments", "shipping", "bank_feed", "messaging", "e_invoicing"}, codes)

    async def test_the_registry_links_each_manifests_kinds(self):
        """Every catalogue row backed by a module carries exactly the kinds its manifest
        declares — installed or not, since the catalogue lists both."""
        Integration = get_model("Integration")
        rows = await Integration.filter(module__isnull=False).prefetch_related("module", "provides").all()
        checked = 0
        for row in rows:
            manifest = _load_manifest(row.module.path or "")
            if manifest is None:
                continue
            self.assertEqual(
                sorted(k.code for k in (row.provides or [])), sorted(manifest.get("provides") or []),
                f"{row.identifier}: provides does not match its manifest",
            )
            checked += 1
        self.assertGreater(checked, 0, "no module-backed integration rows to check")
        stripe = await Integration.filter(identifier="payment_stripe").first()
        self.assertIsNotNone(stripe, "the Stripe connector is on disk, so it is catalogued")
        self.assertTrue(await stripe.does_provide("payments"))
        self.assertFalse(await stripe.does_provide("shipping"))

    async def test_providers_finds_by_kind_and_respects_enabled(self):
        Integration = get_model("Integration")
        on = await Integration.create(
            name="Kind Probe On", integration_category="Other", enabled=True,
            provides=await Integration.provides_commands("shipping"),
        )
        off = await Integration.create(
            name="Kind Probe Off", integration_category="Shipping", enabled=False,
            provides=await Integration.provides_commands("shipping"),
        )
        # Filed under Shipping, provides nothing: the shelf is not the kind.
        shelf_only = await Integration.create(
            name="Kind Probe Shelf", integration_category="Shipping", enabled=True)

        enabled = [i.id for i in await Integration.providers("shipping")]
        self.assertIn(on.id, enabled)
        self.assertNotIn(off.id, enabled)
        self.assertNotIn(shelf_only.id, enabled)
        every = [i.id for i in await Integration.providers("shipping", enabled_only=False)]
        self.assertIn(off.id, every)
        # The Q form reads the same relation (views use it for pickers).
        via_q = [i.id for i in await Integration.filter(provides__code="shipping").all()]
        self.assertEqual(sorted(via_q), sorted(every))

    async def test_one_integration_may_provide_several_kinds(self):
        """A payment provider that also ships could only ever sit on one shelf."""
        Integration = get_model("Integration")
        both = (await Integration.create(
            name="Kind Probe Both", integration_category="Other", enabled=True,
            provides=await Integration.provides_commands("payments", "shipping"),
        ))[0]
        self.assertTrue(await both.does_provide("payments"))
        self.assertTrue(await both.does_provide("shipping"))
        self.assertFalse(await both.does_provide("messaging"))
        self.assertIn(both.id, [i.id for i in await Integration.providers("payments")])
        self.assertIn(both.id, [i.id for i in await Integration.providers("shipping")])

    async def test_an_unknown_kind_raises(self):
        """A typo'd kind is a developer error; answering it with "no providers" would hide it."""
        Integration = get_model("Integration")
        record = (await Integration.create(name="Kind Probe Typo", integration_category="Other"))[0]
        with self.assertRaises(ConfigurationError):
            await Integration.providers("payment")
        with self.assertRaises(ConfigurationError):
            await record.does_provide("shiping")
        with self.assertRaises(ConfigurationError):
            await Integration.provides_commands("payments", "teleport")

    async def test_a_kind_cannot_be_rekeyed_but_its_name_can_change(self):
        """The administrator may write a kind (enabling a language fills its name's
        translation), but never its code — the handle every lookup matches on."""
        kind = await get_model("IntegrationKind").filter(code="payments").get()
        async with self.act_as_role("core_admin"):
            with self.assertRaises(ValidationError):
                await kind.update(code="payment")
            await kind.update(name="Card Payments", code="payments")
        self.assertEqual(kind.code, "payments")
        self.assertEqual(kind.name, "Card Payments")
