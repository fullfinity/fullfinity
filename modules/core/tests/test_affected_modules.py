# SPDX-License-Identifier: Apache-2.0
"""`./fullfinity-server affected` — the modules a change must pass, derived from the diff.

Each case is one of the ways main went red when the modules were picked by hand: the set must
contain the module that BREAKS, not only the one that was edited.
"""

import os
import shutil
import tempfile

from fullfinity.engine import affected_modules as am
from fullfinity.engine.testing import TestCase


class TestAffectedModules(TestCase):
    async def setUp(self):
        self.root = tempfile.mkdtemp(prefix="affected_")
        self._module("core", [])
        self._module("shop", ["core"], {
            "models/order.py": "class ShopOrder(Model):\n    async def _current_buyer(self):\n        pass\n",
            "views/order_views.yaml": "- data_type: UiView\n  identifier: shop_order_form_view\n",
        })
        self._module("shop_extra", ["shop"], {
            "models/order.py": "class ShopOrderExtra(Model):\n    __inherit__ = 'ShopOrder'\n",
        })
        self._module("shop_views", ["shop"], {
            "views/inherit.yaml": "- data_type: UiView\n  inherited_view: shop_order_form_view\n",
        })
        self._module("unrelated", ["shop"], {"models/thing.py": "class Thing(Model):\n    pass\n"})
        self._module("stub_user", ["core"], {
            "tests/test_stub.py": "def test():\n    ctrl._current_buyer = lambda: None\n",
        })

    async def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _module(self, name, deps, files=None, bridge=False, root="fullfinity/modules"):
        base = os.path.join(self.root, root, name)
        os.makedirs(os.path.join(base, "tests"))
        with open(os.path.join(base, "manifest.yaml"), "w") as fh:
            fh.write(f"name: {name}\ndependencies: {deps}\n")
            if bridge:
                fh.write("category: module_category_bridges\nimplicit: true\n")
        with open(os.path.join(base, "tests", "test_x.py"), "w") as fh:
            fh.write("pass\n")
        for rel, text in (files or {}).items():
            path = os.path.join(base, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)

    def _select(self, files, diff=""):
        return am.select(self.root, files, diff)

    async def test_an_engine_change_is_the_full_suite(self):
        sel = self._select(["fullfinity/engine/Q.py"])
        self.assertTrue(sel.full)
        self.assertIn("fullfinity/engine/Q.py", sel.full_reasons)

    async def test_another_engine_file_reaches_only_its_callers(self):
        self._module("importer", ["core"], {"models/a.py": "from fullfinity.engine.widgets_x import thing\n"})
        self._module("caller", ["core"], {"models/b.py": "await frobnicate_the_order(x)\n"})
        diff = (
            "+++ b/fullfinity/engine/widgets_x.py\n"
            "@@ -10 +10 @@ def frobnicate_the_order(order):\n"
            "-    return 1\n"
            "+    return 2\n"
        )
        sel = self._select(["fullfinity/engine/widgets_x.py"], diff)
        self.assertFalse(sel.full)
        self.assertEqual(set(sel.modules), {"core", "importer", "caller"})

    async def test_a_static_gate_change_is_core_only(self):
        sel = self._select(["fullfinity/engine/view_gate.py", "fullfinity/engine/affected_modules.py"])
        self.assertFalse(sel.full)
        self.assertEqual(set(sel.modules), {"core"})

    async def test_a_model_change_reaches_the_dependents_that_use_the_model(self):
        sel = self._select(["fullfinity/modules/shop/models/order.py"])
        self.assertFalse(sel.full)
        self.assertEqual(set(sel.modules), {"core", "shop", "shop_extra"})

    async def test_a_view_change_reaches_the_views_that_inherit_it(self):
        sel = self._select(["fullfinity/modules/shop/views/order_views.yaml"])
        self.assertIn("shop_views", sel.modules)
        self.assertNotIn("unrelated", sel.modules)

    async def test_a_removed_name_reaches_every_module_still_saying_it(self):
        # The rename that broke a test in another module: `stub_user` does not depend on shop.
        diff = (
            "diff --git a/fullfinity/modules/shop/models/order.py b/fullfinity/modules/shop/models/order.py\n"
            "--- a/fullfinity/modules/shop/models/order.py\n"
            "+++ b/fullfinity/modules/shop/models/order.py\n"
            "@@ -2 +2 @@ class ShopOrder(Model):\n"
            "-    async def _current_buyer(self):\n"
            "+    async def _shop_current_buyer(self):\n"
        )
        sel = self._select(["fullfinity/modules/shop/models/order.py"], diff)
        self.assertIn("stub_user", sel.modules)
        self.assertTrue(any("_current_buyer" in r for r in sel.modules["stub_user"]))

    async def test_a_test_only_change_stays_in_its_module(self):
        sel = self._select(["fullfinity/modules/shop/tests/test_x.py"])
        self.assertEqual(set(sel.modules), {"core", "shop"})

    async def test_a_removed_common_name_is_reported_not_followed(self):
        for i in range(am._COMMON_NAME_MODULES + 1):
            self._module(f"user{i}", ["core"], {"models/m.py": "x.update()\n"})
        diff = (
            "+++ b/fullfinity/modules/shop/models/order.py\n"
            "-    async def update(cls, records, **vals):\n"
        )
        sel = self._select(["fullfinity/modules/shop/models/order.py"], diff)
        self.assertIn("update", sel.too_common)
        self.assertFalse(any(m.startswith("user") for m in sel.modules))

    async def test_frontend_and_docs_need_no_module_tests(self):
        sel = self._select(["app/src/x.jsx", "docs/src/content/docs/x.md"])
        self.assertTrue(sel.frontend)
        self.assertEqual(sel.modules, {})

    async def test_a_change_to_an_app_crawls_every_bridge_joining_it(self):
        # A bridge refuses a user with a role in only one of its apps, and only its own narrow
        # install shows it — so editing either app, or the bridge, crawls that install.
        self._module("stock", ["core"])
        self._module("shop_stock", ["shop", "stock"], bridge=True)
        self._module("stock_other", ["stock", "unrelated"], bridge=True)
        sel = self._select(["fullfinity/modules/shop/models/order.py"])
        self.assertEqual(set(sel.bridges), {"shop_stock"})
        self.assertEqual(sel.bridges["shop_stock"], ["joins shop, which changed"])
        sel = self._select(["fullfinity/modules/shop_stock/models/x.py"])
        self.assertEqual(sel.bridges, {"shop_stock": ["changed"]})

    async def test_an_unrelated_change_crawls_no_bridge(self):
        self._module("stock", ["core"])
        self._module("shop_stock", ["shop", "stock"], bridge=True)
        self.assertEqual(self._select(["fullfinity/modules/stub_user/tests/test_stub.py"]).bridges, {})

    async def test_a_full_suite_change_reaches_every_product_bridge_and_no_custom_one(self):
        self._module("stock", ["core"])
        self._module("shop_stock", ["shop", "stock"], bridge=True)
        self._module("our_billing", ["shop", "stock"], bridge=True, root="custom")
        sel = self._select(["fullfinity/engine/Q.py"])
        self.assertTrue(sel.full)
        self.assertEqual(set(sel.bridges), {"shop_stock"})
        self.assertEqual([b.identifier for b in am.product_bridges(self.root)], ["shop_stock"])
