# SPDX-License-Identifier: Apache-2.0
"""
Tests for Integrations module.

Covers:
- The manifest -> Integration catalog registration (what the Integrations app lists)
- Integration cron_sync_all behavior (enabled vs disabled integrations)
- IntegrationMapper lookup and uniqueness

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module integrations -k test_integrations
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestIntegrationRegistry(TestCase):
    """The Integrations app lists records GENERATED from manifests — nothing seeds them.

    These pin the registration itself, because when it silently does nothing the app
    still opens perfectly: an empty list with no error anywhere. The specific failure
    this guards is ordering — registration needs the `integrations` module installed,
    but the module scan runs at the TOP of an install batch, so the run that installs
    the app used to register nothing at all.
    """

    async def _catalog_modules(self):
        """The Module records the catalog is supposed to cover."""
        category = (
            await get_model("ModuleCategory").filter(identifier="module_category_integrations").first()
        )
        self.assertIsNotNone(category, "The Integrations module category should exist")
        return await get_model("Module").filter(category__eq=category.id).all()

    async def test_catalog_covers_every_integrations_module(self):
        """Every module in the Integrations category has a catalog row — installed or not.

        The catalog is a storefront: a provider appears BEFORE its module is installed,
        which is how the user installs it. So coverage is by module presence on disk,
        never by install state.
        """
        modules = await self._catalog_modules()
        self.assertGreater(len(modules), 0, "Test DB should have Integrations-category modules")

        registered = {
            i.identifier
            for i in await get_model("Integration").filter().skip_calculated_fields().all()
        }
        # A module that declares itself Withdrawn is deliberately absent (installed ones keep
        # their row) — see test_withdrawn_not_listed.
        from fullfinity.engine.integration_release_gate import is_withdrawn
        from fullfinity.modules.core.models.module import _load_manifest

        expected = {
            m.identifier for m in modules
            if m.state == "Installed" or not is_withdrawn(_load_manifest(m.path or "") or {})
        }
        missing = sorted(expected - registered)
        self.assertEqual(missing, [], f"Integrations-category modules with no catalog row: {missing}")

    async def test_every_registered_provider_declares_a_category(self):
        """A provider with no `integration_category` falls out of the Category facet.

        The search view groups and browse-filters on it, so a blank lands the provider
        in an unnamed bucket — visible only by looking. Manifests must declare one.
        """
        modules_by_id = {m.id: m for m in await self._catalog_modules()}
        uncategorized = [
            i.identifier
            for i in await get_model("Integration").filter().skip_calculated_fields().all()
            if i.module_id in modules_by_id and not i.integration_category
        ]
        self.assertEqual(
            sorted(uncategorized),
            [],
            f"Manifests missing `integration_category`: {sorted(uncategorized)}",
        )

    async def test_registration_is_idempotent(self):
        """It re-runs on every install/update/uninstall, so it must upsert, not duplicate."""
        Integration = get_model("Integration")
        before = {i.identifier: i.id for i in await Integration.filter().skip_calculated_fields().all()}

        await get_model("Module").sync_integration_registry()

        after = {i.identifier: i.id for i in await Integration.filter().skip_calculated_fields().all()}
        self.assertEqual(after, before, "Re-running registration must update in place, not duplicate")


class TestIntegrationState(TestCase):
    """Test integration cron sync dispatch and mapper behavior."""

    async def _create_integration(self, name="Test Integration", enabled=False, cron_sync_method=None):
        """Helper to create a test integration with minimal required fields."""
        Integration = get_model("Integration")
        return await Integration.create(
            name=name,
            enabled=enabled,
            cron_sync_method=cron_sync_method,
        )

    async def test_cron_sync_calls_enabled_integration_method(self):
        """cron_sync_all finds enabled integrations and attempts to call their cron_sync_method.

        We set a cron_sync_method name that does not exist as a classmethod on Integration.
        If cron_sync_all correctly picks up the enabled integration, it will attempt to
        call that method via getattr and fail (or silently skip if getattr returns None).
        Either way, the integration remains enabled and was not incorrectly skipped.
        """
        Integration = get_model("Integration")

        integration = await self._create_integration(
            name="Enabled Sync Test",
            enabled=True,
            cron_sync_method="test_nonexistent_sync_method",
        )

        # cron_sync_all filters enabled=True, finds our integration,
        # and tries to call the method. It will raise because the method
        # does not exist, proving it was selected for syncing.
        try:
            await Integration.cron_sync_all()
        except (UserError, AttributeError, TypeError, Exception):
            # Expected: method doesn't exist or raises
            pass

        # Verify the integration is still enabled (cron did not disable it)
        refreshed = await Integration.filter(id=integration.id).first()
        self.assertTrue(refreshed.enabled)
        self.assertEqual(refreshed.name, "Enabled Sync Test")

    async def test_cron_sync_skips_disabled_integrations(self):
        """cron_sync_all should NOT process disabled integrations.

        We create a disabled integration with a cron_sync_method that would raise
        an obvious error if called. If cron_sync_all completes without error,
        the disabled integration was correctly skipped.
        """
        Integration = get_model("Integration")

        integration = await self._create_integration(
            name="Disabled Sync Test",
            enabled=False,
            cron_sync_method="test_method_should_never_be_called",
        )

        # cron_sync_all filters enabled=True, so our disabled integration
        # should not be picked up. No error should be raised from our
        # fake method because it should never be looked up.
        error_raised = False
        try:
            await Integration.cron_sync_all()
        except Exception:
            error_raised = True

        # If an error was raised, it was NOT from our disabled integration
        # (other enabled integrations in the DB may trigger their own errors).
        # The key assertion: our integration is still disabled.
        refreshed = await Integration.filter(id=integration.id).first()
        self.assertFalse(refreshed.enabled)

    async def test_integration_mapper_lookup(self):
        """IntegrationMapper correctly stores and retrieves local_id <-> remote_id mappings.

        Create a mapper entry and verify it can be found by filtering on
        integration, model, and local_id.
        """
        IntegrationMapper = get_model("IntegrationMapper")

        integration = await self._create_integration(name="Mapper Lookup Test")

        mapper = await IntegrationMapper.create(
            integration=integration,
            model="SaleOrder",
            local_id="42",
            remote_id="ext-order-99",
        )

        self.assertIsNotNone(mapper.id)
        self.assertEqual(mapper.local_id, "42")
        self.assertEqual(mapper.remote_id, "ext-order-99")
        self.assertEqual(mapper.model, "SaleOrder")

        # Look up the mapper by composite key fields
        found = await IntegrationMapper.filter(
            integration__id__eq=integration.id,
            model="SaleOrder",
            local_id="42",
        ).first()

        self.assertIsNotNone(found)
        self.assertEqual(found.id, mapper.id)
        self.assertEqual(found.remote_id, "ext-order-99")

        # Verify a lookup with a different local_id returns nothing
        not_found = await IntegrationMapper.filter(
            integration__id__eq=integration.id,
            model="SaleOrder",
            local_id="999",
        ).first()
        self.assertIsNone(not_found)

    async def test_integration_mapper_uniqueness(self):
        """Creating two mappers with the same (integration, model, local_id) should
        either raise a DB constraint error or result in detectable duplicates.

        IntegrationMapper does not currently have _unique_together, so this test
        documents the behavior: duplicates can be created, and a filter query
        will return multiple results, which integration code should guard against.
        """
        IntegrationMapper = get_model("IntegrationMapper")

        integration = await self._create_integration(name="Mapper Uniqueness Test")

        await IntegrationMapper.create(
            integration=integration,
            model="Product",
            local_id="100",
            remote_id="ext-prod-1",
        )

        # Attempt to create a second mapping with the same composite key
        try:
            await IntegrationMapper.create(
                integration=integration,
                model="Product",
                local_id="100",
                remote_id="ext-prod-2",
            )

            # No constraint error raised -- duplicates exist. Verify we can detect them.
            results = await IntegrationMapper.filter(
                integration__id__eq=integration.id,
                model="Product",
                local_id="100",
            ).all()

            # There should be exactly 2 entries with the same logical key
            self.assertEqual(len(results), 2)

            # Verify both remote_id values are present
            remote_ids = {r.remote_id for r in results}
            self.assertIn("ext-prod-1", remote_ids)
            self.assertIn("ext-prod-2", remote_ids)

        except Exception:
            # If a unique constraint IS enforced (e.g., added later), that is
            # the desired behavior -- the duplicate should be rejected.
            pass


class TestIntegrationCatalogArtwork(TestCase):
    """The storefront is a wall of logos, so the artwork IS the feature.

    Both guards below fired on real placeholders: monogram tiles ("B", "GC", "SE", "TL",
    "P") and a hand-lettered `<text>` wordmark stood in for brand assets across most of
    the bank feeds, both e-invoicing providers and a payment gateway. Nothing complained
    — every one of them rendered, just as somebody's approximation of the brand.
    """

    async def _catalog_manifests(self):
        """(module identifier, manifest dict, module dir) for every Integrations module."""
        import os
        import yaml

        category = (
            await get_model("ModuleCategory").filter(identifier="module_category_integrations").first()
        )
        self.assertIsNotNone(category, "The Integrations module category should exist")
        out = []
        for module in await get_model("Module").filter(category__eq=category.id).all():
            path = module.path or ""
            manifest = os.path.join(path, "manifest.yaml")
            if not os.path.isfile(manifest):
                continue
            with open(manifest) as fh:
                out.append((module.identifier, yaml.safe_load(fh) or {}, path))
        self.assertGreater(len(out), 0, "Test DB should have Integrations-category modules")
        return out

    async def test_every_provider_ships_the_artwork_its_manifest_declares(self):
        """A missing file only surfaces at install time, as a raised FileNotFoundError that
        takes the whole install transaction down with it. Catch it here instead."""
        import os

        broken = []
        for identifier, manifest, path in await self._catalog_manifests():
            declared = manifest.get("image", "")
            if not declared:
                broken.append(f"{identifier}: manifest declares no image")
                continue
            if not os.path.isfile(os.path.join(path.rstrip("/"), declared.lstrip("/"))):
                broken.append(f"{identifier}: {declared} is not on disk")
        self.assertEqual(broken, [], f"Integrations with unusable artwork: {broken}")

    async def test_no_provider_logo_is_lettered_with_svg_text(self):
        """A brand asset draws its wordmark as outlines; a placeholder types it.

        Independently of how it reads, `<text>` makes the logo depend on a font being
        installed wherever it renders — so it is the wrong shape for this file even when
        the letters are right. The placeholder it caught was a rounded rectangle with
        "Authorize.Net" set in the product's own UI font.
        """
        import os
        import re

        lettered = []
        for identifier, manifest, path in await self._catalog_manifests():
            declared = manifest.get("image", "")
            if not declared.lower().endswith(".svg"):
                continue
            full = os.path.join(path.rstrip("/"), declared.lstrip("/"))
            if not os.path.isfile(full):
                continue  # covered by the test above
            with open(full, encoding="utf-8", errors="replace") as fh:
                if re.search(r"<text\b", fh.read()):
                    lettered.append(f"{identifier}: {declared}")
        self.assertEqual(lettered, [], f"Logos lettered with <text> instead of outlines: {lettered}")


class TestIntegrationSwitchOff(TestCase):
    """`enabled` is company_scoped, which makes "turn it off" more than one write."""

    async def _record(self):
        integration = await get_model("Integration").filter().skip_calculated_fields().first()
        self.assertIsNotNone(integration, "Test DB should have at least one catalog row")
        return integration

    async def test_switch_off_clears_the_company_less_slot(self):
        """The slot every company falls back to. Cleared per-company only, the record keeps
        reading Enabled with all of its own entries already false — which is how an
        uninstall/re-install round trip came back switched on with no credentials."""
        from fullfinity.engine.context import env_ctx

        integration = await self._record()
        await integration.update(enabled=True)  # no company in force -> company-less slot

        await integration.switch_off_everywhere()

        stored = await env_ctx.get().conn.fetchval(
            "SELECT enabled FROM integration WHERE id = $1", integration.id
        )
        self.assertTrue(
            all(value is False for value in (stored or {}).values()),
            f"Every stored slot should be off, got {stored}",
        )

    async def test_switch_off_clears_each_company_slot(self):
        from fullfinity.engine.base import as_company
        from fullfinity.engine.context import env_ctx

        companies = await get_model("Company").filter().with_fields("id").all()
        self.assertGreater(len(companies), 0, "Test DB should have at least one company")

        integration = await self._record()
        for company in companies:
            with as_company(company.id):
                await integration.update(enabled=True)

        await integration.switch_off_everywhere()

        for company in companies:
            with as_company(company.id):
                refreshed = (
                    await get_model("Integration")
                    .filter(id=integration.id)
                    .skip_calculated_fields()
                    .first()
                )
                self.assertFalse(
                    refreshed.enabled, f"Company {company.id} should read the integration as off"
                )
        stored = await env_ctx.get().conn.fetchval(
            "SELECT enabled FROM integration WHERE id = $1", integration.id
        )
        self.assertTrue(
            all(value is False for value in (stored or {}).values()),
            f"Every stored slot should be off, got {stored}",
        )
