# SPDX-License-Identifier: Apache-2.0
"""Guard: `__inherit__` must name a controller that is actually a BASE.

Composition only walks names some class registered WITHOUT `__inherit__`. An extension
naming anything else lands in a bucket that is never consumed — its routes are never merged
and its method overrides never enter an MRO — and until this guard existed, nothing was
raised at import, load or compose time. The only symptom was a 404 on a page that looks
fully implemented, or an override that silently never runs.

The trap is that the obvious name is the wrong one. `PortalController` declares
`_name = "portal"` but `__inherit__ = "web"`, so it is an extension of `web`, not a base;
`__inherit__ = "portal"` therefore matches nothing. Four shipped surfaces got this wrong
before it was caught:

- helpdesk's portal "New Ticket" page (found by its own route test)
- subscriptions' card-update + change-plan routes (5 routes, dead)
- account_portal's organization self-service (13 routes, dead)
- account_billing's `_get_contact_ids_for_portal` override — never in any MRO, so each
  account member saw only their personal documents instead of their account's estate

Every one of them was invisible to a unit test on the class: the class imports, its methods
exist, and only composition knows the routes went nowhere.

Run: ./fullfinity-server -c config.yaml test --module core -k ControllerInheritBase
"""

import os
import tempfile

from fullfinity.engine import controller as controller_mod
from fullfinity.engine import controller_inherit_gate as gate
from fullfinity.engine.controller import (
    Controller,
    _pending_controllers,
    compose_controllers_for_db,
)
from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.testing import TestCase


class ControllerInheritGateTest(TestCase):
    """The STATIC half — `check --only controllers`.

    The runtime raise is a backstop, not the primary defence. Per-database composition is
    reached lazily from ordinary runtime paths (a website page save composes the registry to
    resolve reserved slugs), so without a static gate the first report of a typo could be an
    exception thrown during someone's unrelated action, carrying a message about controllers.
    This catches it in CI / pre-commit instead.
    """

    def _repo_root(self):
        import fullfinity

        return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

    def test_the_shipped_repo_is_clean(self):
        violations = gate.check_controller_inherit(self._repo_root())
        self.assertEqual(violations, [], msg="\n".join(violations))

    def test_the_gate_flags_an_orphaned_inherit(self):
        with tempfile.TemporaryDirectory() as tmp:
            module_dir = os.path.join(tmp, "fullfinity", "modules", "probe", "routes")
            os.makedirs(module_dir)
            with open(os.path.join(module_dir, "thing.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from fullfinity.engine.controller import Controller\n"
                    "class ThingController(Controller):\n"
                    "    _name = 'thing'\n"
                    "    __inherit__ = 'portal'\n"
                )
            violations = gate.check_controller_inherit(tmp)

        self.assertEqual(len(violations), 1, msg="\n".join(violations))
        self.assertIn("ThingController", violations[0])
        self.assertIn("'portal'", violations[0])

    def test_a_name_alone_does_not_make_a_base(self):
        """The exact trap: `portal` HAS a `_name`, and is still not a base.

        A gate that collected `_name` from every controller — rather than only from those
        declaring no `__inherit__` — would call `portal` a base and wave through the very
        mistake this exists to catch.
        """
        with tempfile.TemporaryDirectory() as tmp:
            routes = os.path.join(tmp, "fullfinity", "modules", "probe", "routes")
            os.makedirs(routes)
            with open(os.path.join(routes, "surface.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from fullfinity.engine.controller import Controller\n"
                    # Shaped exactly like PortalController: a _name, but an extension.
                    "class SurfaceController(Controller):\n"
                    "    _name = 'surface'\n"
                    "    __inherit__ = 'web'\n"
                    "class WebController(Controller):\n"
                    "    _name = 'web'\n"
                    "class RiderController(Controller):\n"
                    "    _name = 'rider'\n"
                    "    __inherit__ = 'surface'\n"
                )
            violations = gate.check_controller_inherit(tmp)

        self.assertEqual(len(violations), 1, msg="\n".join(violations))
        self.assertIn("RiderController", violations[0])

    def test_a_real_cross_module_extension_is_not_flagged(self):
        """An extension legitimately targets a base defined by a DIFFERENT module, so the
        base set has to span the tree — scoping it per module would flag every real one."""
        with tempfile.TemporaryDirectory() as tmp:
            core_routes = os.path.join(tmp, "fullfinity", "modules", "core", "routes")
            other_routes = os.path.join(tmp, "fullfinity", "modules", "other", "routes")
            os.makedirs(core_routes)
            os.makedirs(other_routes)
            with open(os.path.join(core_routes, "web.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from fullfinity.engine.controller import Controller\n"
                    "class WebController(Controller):\n"
                    "    _name = 'web'\n"
                )
            with open(os.path.join(other_routes, "ext.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from fullfinity.engine.controller import Controller\n"
                    "class ExtController(Controller):\n"
                    "    __inherit__ = 'web'\n"
                )
            self.assertEqual(gate.check_controller_inherit(tmp), [])


class ControllerInheritBaseTest(TestCase):
    def _compose(self, probe: str):
        """Compose under a throwaway db key, then drop the cache entry — a test must not
        leave another caller a composition it never asked for."""
        try:
            return compose_controllers_for_db(probe, set())
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)

    def _forget(self, controller_name: str, class_name: str):
        """Remove a probe class from the pending registry.

        Not optional hygiene: `_pending_controllers` is global and every later compose reads
        it, so a deliberately-broken extension left behind would make this guard fire for
        every database composed afterwards — the test would take down the rest of the suite.
        """
        entries = _pending_controllers.get(controller_name)
        if not entries:
            return
        entries[:] = [e for e in entries if e["controller"].__name__ != class_name]
        if not entries:
            _pending_controllers.pop(controller_name, None)

    async def test_an_inherit_naming_a_non_base_is_refused(self):
        class _OrphanExtension(Controller):
            __inherit__ = "inherit_probe_no_such_base"

        try:
            with self.assertRaises(ConfigurationError) as caught:
                self._compose("inherit_probe_db_orphan")
        finally:
            self._forget("inherit_probe_no_such_base", "_OrphanExtension")

        message = str(caught.exception)
        # The message has to name the offender AND the fix — this failure is otherwise very
        # hard to act on, because nothing about a 404 points back at one word in a class body.
        self.assertIn("_OrphanExtension", message, "the message must name the offending class")
        self.assertIn("inherit_probe_no_such_base", message, "it must name the bad target")
        self.assertIn("without __inherit__", message.lower().replace("WITHOUT", "without"))

    async def test_a_failed_composition_leaves_registration_working(self):
        """A raise inside composition must not poison the global `_composing` flag.

        The flag exists to stop the metaclass re-registering the classes composition itself
        builds. It was set and cleared without try/finally, so ANY exception escaping
        composition left it stuck on — and from then on the metaclass silently refused to
        register every controller defined afterwards. The damage lands on whatever runs
        next, with no connection to the real cause, which is precisely how this was found:
        the guard's own test raised, and the NEXT test's perfectly valid base controller
        never registered.
        """
        class _PoisonExtension(Controller):
            __inherit__ = "inherit_probe_poison_absent"

        try:
            with self.assertRaises(ConfigurationError):
                self._compose("inherit_probe_db_poison")
        finally:
            self._forget("inherit_probe_poison_absent", "_PoisonExtension")

        self.assertFalse(
            controller_mod._composing,
            "composition raised and left _composing set — every controller class defined "
            "after this point would silently fail to register",
        )

        # And prove it behaviourally, not just by reading the flag.
        class _AfterTheFailure(Controller):
            _name = "inherit_probe_after_failure"

        try:
            self.assertIn(
                "_AfterTheFailure",
                [e["controller"].__name__ for e in _pending_controllers.get("inherit_probe_after_failure", [])],
                "a controller defined after a failed composition did not register",
            )
        finally:
            self._forget("inherit_probe_after_failure", "_AfterTheFailure")

    async def test_the_guard_does_not_fire_for_a_real_base(self):
        """The fix must not break ordinary extension, which is the common case."""

        class _RealBase(Controller):
            _name = "inherit_probe_real_base"

        class _RealExtension(Controller):
            __inherit__ = "inherit_probe_real_base"

        try:
            composed = self._compose("inherit_probe_db_ok")
            self.assertIn("inherit_probe_real_base", composed)
            self.assertTrue(
                issubclass(composed["inherit_probe_real_base"], _RealExtension),
                "a declared extension must still compose into its base",
            )
        finally:
            self._forget("inherit_probe_real_base", "_RealExtension")
            self._forget("inherit_probe_real_base", "_RealBase")

    async def test_startup_composition_logs_rather_than_raising(self):
        """Blast radius: the all-modules pass must NOT raise.

        It runs over every module on DISK, installed or not, so raising there would let one
        broken app-store module stop the server from booting for databases that never
        installed it — with no UI left to uninstall it from. It logs; the per-database pass
        is what refuses, for exactly the databases that installed the module.
        """
        import logging

        from fullfinity.engine.controller import compose_controllers

        class _StartupOrphan(Controller):
            __inherit__ = "inherit_probe_startup_absent"

        # A plain handler rather than assertLogs — this harness's TestCase is not
        # unittest's and has no such helper.
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("fullfinity.engine.controller")
        handler = _Capture(level=logging.ERROR)
        logger.addHandler(handler)
        try:
            compose_controllers({})  # must NOT raise
        finally:
            logger.removeHandler(handler)
            self._forget("inherit_probe_startup_absent", "_StartupOrphan")

        self.assertTrue(
            any("_StartupOrphan" in message for message in records),
            "the startup pass must still report the orphan, loudly",
        )

    async def test_the_shipped_tree_has_no_orphaned_inherits(self):
        """The regression that started this: every controller in the installed tree must
        name a base that exists. Composing the real set is the assertion — with the guard in
        place, an orphan raises here rather than 404ing in production."""
        from fullfinity.engine.base import elevate, get_model

        with elevate():
            records = await get_model("Module").filter(state="Installed").all()
        installed = {m.identifier for m in records}
        self.assertIn("core", installed)

        composed = self._compose("inherit_probe_db_shipped")
        self.assertIn("web", composed, "the one base controller every web surface extends")
