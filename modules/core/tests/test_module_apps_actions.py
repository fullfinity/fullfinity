# SPDX-License-Identifier: Apache-2.0
"""The Apps screen's bulk install and its removal preview.

Two things are pinned here:

* **The dependency walk has one implementation.** `Module.expand_uninstall_chain` is what the
  uninstall tears down AND what the preview lists. A second copy of that walk would let the
  screen promise a removal different from the one it performs, which is the exact failure this
  feature exists to prevent — so the walk is tested directly, including the transitive and
  diamond shapes where a hand-rolled version typically diverges.

* **Both Apps buttons are recordset actions.** A module operation is one migration and one
  cache rebuild over the whole batch; if `/api/execute` dispatched these per record instead,
  installing five apps would pay that cost five times and could leave the database
  half-migrated. That property is invisible at the call site — it comes from the method
  signature — so it is asserted rather than assumed.

The install/uninstall batches themselves are covered by the module-lifecycle tests; nothing
here actually installs, so the suite stays fast and the assertions stay about the seam.
"""

from types import SimpleNamespace

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.models import is_recordset_method
from fullfinity.engine.testing import TestCase


def _module(identifier, dependencies=(), name=None):
    """A stand-in with just what the chain walk reads: identifier + dependencies."""
    return SimpleNamespace(
        identifier=identifier,
        dependencies=list(dependencies),
        name=name or identifier.replace("_", " ").title(),
    )


class UninstallChainTest(TestCase):
    """`expand_uninstall_chain` — the shared walk."""

    async def test_seed_alone_when_nothing_depends_on_it(self):
        Module = get_model("Module")
        installed = [_module("sales"), _module("crm")]

        chain = Module.expand_uninstall_chain(["crm"], installed)

        self.assertEqual({"crm": None}, chain)

    async def test_direct_and_transitive_dependents_come_down_with_their_cause(self):
        Module = get_model("Module")
        installed = [
            _module("sales"),
            _module("sale_subscription", ["sales"]),
            _module("subscription_licensing", ["sale_subscription"]),
            _module("unrelated"),
        ]

        chain = Module.expand_uninstall_chain(["sales"], installed)

        self.assertEqual({"sales", "sale_subscription", "subscription_licensing"}, set(chain))
        # Each dependent records WHICH removal dragged it in, so the preview can say why.
        self.assertIsNone(chain["sales"])
        self.assertEqual("sales", chain["sale_subscription"])
        self.assertEqual("sale_subscription", chain["subscription_licensing"])
        self.assertNotIn("unrelated", chain)

    async def test_seeds_are_listed_before_the_dependents_they_pull_in(self):
        Module = get_model("Module")
        installed = [_module("a"), _module("b", ["a"])]

        chain = Module.expand_uninstall_chain(["a"], installed)

        self.assertEqual(["a", "b"], list(chain))

    async def test_a_dependent_of_two_seeds_appears_once(self):
        """Diamond: `bridge` depends on both selections. It comes down once, not twice."""
        Module = get_model("Module")
        installed = [
            _module("sales"),
            _module("purchase"),
            _module("sale_purchase", ["sales", "purchase"]),
        ]

        chain = Module.expand_uninstall_chain(["sales", "purchase"], installed)

        self.assertEqual({"sales", "purchase", "sale_purchase"}, set(chain))
        self.assertIn(chain["sale_purchase"], {"sales", "purchase"})

    async def test_a_seed_that_is_also_a_dependent_stays_a_seed(self):
        """Selecting both ends of a chain must not relabel the dependent's reason."""
        Module = get_model("Module")
        installed = [_module("sales"), _module("sale_subscription", ["sales"])]

        chain = Module.expand_uninstall_chain(["sales", "sale_subscription"], installed)

        self.assertIsNone(chain["sale_subscription"])

    async def test_a_dependency_cycle_terminates(self):
        """Manifests should never declare one, but the walk must not hang if they do."""
        Module = get_model("Module")
        installed = [_module("a", ["b"]), _module("b", ["a"])]

        chain = Module.expand_uninstall_chain(["a"], installed)

        self.assertEqual({"a", "b"}, set(chain))

    async def test_a_module_with_no_declared_dependencies_is_not_a_dependent(self):
        """`dependencies` is JSON and arrives as None on a module that declares none."""
        Module = get_model("Module")
        installed = [_module("sales"), SimpleNamespace(identifier="loose", dependencies=None, name="Loose")]

        chain = Module.expand_uninstall_chain(["sales"], installed)

        self.assertEqual({"sales"}, set(chain))


class AppsSelectionActionDispatchTest(TestCase):
    """Both selection buttons must reach the backend as ONE call with the whole set."""

    async def test_install_and_uninstall_are_recordset_methods(self):
        Module = get_model("Module")

        self.assertTrue(is_recordset_method(Module, "action_install_selected"))
        self.assertTrue(is_recordset_method(Module, "action_uninstall"))

    async def test_uninstall_opens_the_preview_wizard_for_the_whole_selection(self):
        Module = get_model("Module")
        installed = await Module.filter(state="Installed").all()
        selection = list(installed)[:2]
        self.assertTrue(selection, "the test database has installed modules to select")

        result = await Module.action_uninstall(selection)

        self.assertEqual("wizard", result["type"])
        self.assertEqual("ModuleUninstallWizard", result["model"])
        self.assertEqual([m.id for m in selection], result["ctx"]["active_ids"])

    async def test_uninstall_refuses_a_selection_that_is_not_installed(self):
        Module = get_model("Module")
        not_installed = await Module.filter(state="Not Installed").first()
        if not_installed is None:
            self.skipTest("every module in this database is installed")

        with self.assertRaises(UserError):
            await Module.action_uninstall([not_installed])

    async def test_install_refuses_a_selection_that_is_already_installed(self):
        """Nothing is installed here — the guard fires before any module operation runs."""
        Module = get_model("Module")
        installed = await Module.filter(state="Installed").first()
        self.assertIsNotNone(installed)

        with self.assertRaises(UserError):
            await Module.action_install_selected([installed])


class UninstallPreviewWizardTest(TestCase):
    """What the wizard puts on screen, built from the same walk the removal uses."""

    async def test_preview_lists_the_selection_and_every_dependent(self):
        Module = get_model("Module")
        Wizard = get_model("ModuleUninstallWizard")

        installed = (
            await Module.filter(state="Installed")
            .with_fields("id", "identifier", "name", "dependencies")
            .all()
        )
        installed = list(installed)
        # Pick something that actually has an installed dependent, so the preview has
        # a chain to show rather than a single row.
        seed = next(
            (
                module
                for module in installed
                if any(module.identifier in (other.dependencies or []) for other in installed)
            ),
            None,
        )
        if seed is None:
            self.skipTest("no installed module in this database has an installed dependent")

        expected = Module.expand_uninstall_chain([seed.identifier], installed)
        defaults = await Wizard._default_get({"active_ids": [seed.id], "active_model": "Module"})

        self.assertEqual(
            set(expected),
            {line.technical_name for line in defaults["lines"]},
            "the preview must list exactly the chain the uninstall would remove",
        )
        by_identifier = {line.technical_name: line for line in defaults["lines"]}
        self.assertEqual("Selected", by_identifier[seed.identifier].reason)
        for identifier, pulled_in_by in expected.items():
            if pulled_in_by is not None:
                self.assertIn("Depends on", by_identifier[identifier].reason)
        # The count the user did not choose is the headline.
        self.assertIn(str(len(expected) - 1), defaults["summary"])

    async def test_preview_of_a_leaf_app_says_nothing_else_is_affected(self):
        Module = get_model("Module")
        Wizard = get_model("ModuleUninstallWizard")

        installed = list(
            await Module.filter(state="Installed")
            .with_fields("id", "identifier", "name", "dependencies")
            .all()
        )
        leaf = next(
            (
                module
                for module in installed
                if not any(module.identifier in (other.dependencies or []) for other in installed)
            ),
            None,
        )
        if leaf is None:
            self.skipTest("every installed module in this database has a dependent")

        defaults = await Wizard._default_get({"active_ids": [leaf.id], "active_model": "Module"})

        self.assertEqual([leaf.identifier], [line.technical_name for line in defaults["lines"]])
        self.assertIn("Nothing else installed depends", defaults["summary"])

    async def test_preview_without_a_selection_stays_empty(self):
        """Opened with no context (a direct navigation) it must not raise."""
        Wizard = get_model("ModuleUninstallWizard")

        defaults = await Wizard._default_get({})

        self.assertFalse(defaults.get("lines"))

    async def test_confirming_without_a_selection_refuses(self):
        Wizard = get_model("ModuleUninstallWizard")
        wizard = await Wizard.new({})

        with self.assertRaises(UserError):
            await wizard.action_confirm()
