# SPDX-License-Identifier: Apache-2.0
"""Module roles surface correctly in the Apps browser.

Every module is one of: a standalone **application** (`application: true`, shown in the
curated Apps list), a **bridge** (`category: module_category_bridges` + `implicit: true`,
hidden and auto-installing), or an add-on/localization/theme/infra (neither). The Apps
browser's default filter is `Q(application=True)` — so if the loader failed to populate
`Module.application` from the manifest, the Apps list would silently render EMPTY. This
guards that end-to-end: the flag populates and the filter returns real apps without bridges.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.models import get_model


class TestModuleRoles(TestCase):
    async def test_modrole_bridges_category_seeded(self):
        cat = await get_model("ModuleCategory").filter(identifier="module_category_bridges").first()
        self.assertIsNotNone(cat, "Bridges category must be seeded from MODULE_CATEGORIES")

    async def test_modrole_application_flag_populates(self):
        Module = get_model("Module")
        # A known standalone app is flagged.
        sales = await Module.filter(identifier="sales").first()
        self.assertIsNotNone(sales)
        self.assertTrue(sales.application, "sales manifest sets application: true")
        # A known bridge is NOT an app and lives in the Bridges category.
        sale_crm = await Module.filter(identifier="sale_crm").prefetch_related("category").first()
        self.assertIsNotNone(sale_crm)
        self.assertFalse(sale_crm.application)
        self.assertTrue(sale_crm.implicit)
        self.assertEqual(sale_crm.category.identifier, "module_category_bridges")

    async def test_modrole_apps_filter_returns_apps(self):
        Module = get_model("Module")
        # The Apps browser's default filter.
        apps = await Module.filter(application=True).all()
        ids = {m.identifier for m in apps}
        self.assertGreater(len(ids), 0, "Apps list must not be empty — the loader must populate application")
        self.assertIn("sales", ids)
        # Bridges, localization and infra never appear in the curated list.
        self.assertNotIn("sale_crm", ids)          # bridge
        self.assertNotIn("core", ids)              # infra
        for m in apps:
            self.assertFalse(m.implicit, f"{m.identifier}: an app must never be implicit")
