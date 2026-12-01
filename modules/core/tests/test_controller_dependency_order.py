# SPDX-License-Identifier: Apache-2.0
"""A controller extension from a module that DEPENDS on another overrides it — whatever order the
filesystem lists them in.

Extensions of one controller are composed into a single class, latest module first in the MRO, so
an override by a dependant wins and `super()` reaches the implementation it overrode. "Latest" was
the order route files were IMPORTED in — an `os.walk` over each module root — which is not the
dependency order at all. A module filling in another's hook (the hosting module answering the
account page's "which workspaces does this account have") sat BEHIND the module it depends on, so
the empty default answered and the section never appeared: no error, no log, a page that simply
lacked what the customer had paid for.

Run: ./fullfinity-server -c config.yaml test --module core -k controller_dependency_order
"""

from fullfinity.engine.module_registry import (
    _module_load_order,
    get_module_load_order,
    load_module_manifest,
    module_dir,
)
from fullfinity.engine.testing import TestCase


class TestControllerDependencyOrder(TestCase):
    async def test_every_module_ranks_after_its_dependencies(self):
        order = get_module_load_order()
        self.assertTrue(order, "no module was ranked — the check below would pass vacuously")
        self.assertEqual(set(order), set(_module_load_order), "a loaded module has no rank")
        wrong = []
        for identifier in order:
            root = module_dir(identifier)
            manifest = (load_module_manifest(root) if root else None) or {}
            for dep in manifest.get("dependencies") or []:
                if dep in order and order[dep] >= order[identifier]:
                    wrong.append(f"{identifier} (rank {order[identifier]}) depends on "
                                 f"{dep} (rank {order[dep]})")
        self.assertEqual(wrong, [], "a dependant would lose its controller override:\n"
                         + "\n".join(wrong))

    async def test_the_order_does_not_follow_the_import_order(self):
        """Ranked from the manifests, so the same on every machine whatever was imported first."""
        saved = dict(_module_load_order)
        try:
            _module_load_order.clear()
            # Imported dependant-first, the way a directory listing can hand them over.
            for rank, identifier in enumerate(["portal", "core"]):
                _module_load_order[identifier] = rank
            order = get_module_load_order()
            self.assertLess(order["core"], order["portal"])
        finally:
            _module_load_order.clear()
            _module_load_order.update(saved)


class TestLoadOrderIsRankedOnce(TestCase):
    """Every public page asks for the module order (to load each module's scripts in dependency
    order). Ranking parses every module's manifest — about two hundred YAML files, most of a help
    page's render time — so it is ranked once per set of imported modules, not per request."""

    async def test_ranking_reads_the_manifests_once_until_a_module_is_imported(self):
        from fullfinity.engine import module_registry

        reads = []
        original = module_registry.load_module_manifest

        def counting(path):
            reads.append(path)
            return original(path)

        module_registry.load_module_manifest = counting
        module_registry._ranked = None
        try:
            first = module_registry.get_module_load_order()
            parsed = len(reads)
            self.assertGreater(parsed, 0)
            second = module_registry.get_module_load_order()
            self.assertEqual(len(reads), parsed, "the order was ranked again: every page parses every manifest")
            self.assertEqual(first, second)
            second["core"] = -1                     # a caller editing its copy changes nothing
            self.assertNotEqual(module_registry.get_module_load_order().get("core"), -1)
        finally:
            module_registry.load_module_manifest = original
            module_registry._ranked = None
