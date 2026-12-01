# SPDX-License-Identifier: Apache-2.0
"""Guard: a route is identified by `(path, methods)` and dispatched through the function
that declared it — never by the handler's Python method name.

Controller composition flattens every extension of a base into one class, so method names
are a single namespace across every module in the install. A name still *looks* local: it is
just a method in your own class. While routes were keyed by that name, any module could take
another module's route off the air by picking the same obvious word — the merged entry was
replaced rather than added, the losing path was never handed to FastAPI, and it answered a
bare `{"detail":"Not Found"}` with no import error, no composition error and nothing logged.

What it shipped as: Authorize.Net named its Accept Hosted return handler `payment_return`,
the name online_payment gives `/api/online_payment/return`. That is the ONE endpoint every
payment provider returns the payer to — redirect gateways, embedded-JS gateways and payment
links alike, since `initiate` hands every provider the same `return_url`. Authorize.Net loads
later (it depends on online_payment), so it won, and every provider's return leg 404'd. It
404'd on databases that never installed Authorize.Net too: registration is process-wide, and
only the per-request module check is per-database.

Keying by route identity makes that unrepresentable rather than merely detectable. Two
handlers may share a name; they cannot share a route. What remains gateable is the opposite
silence — an override that redefines the name WITHOUT re-declaring the route, which now never
runs.

Run: ./fullfinity-server -c config.yaml test --module core -k RouteIdentity
"""

import os
import tempfile

from fullfinity.engine import controller as controller_mod
from fullfinity.engine import controller_inherit_gate as gate
from fullfinity.engine.controller import (
    Controller,
    _db_controller_registries,
    _db_route_registries,
    _pending_controllers,
    compose_controllers_for_db,
    route,
)
from fullfinity.engine.testing import TestCase


def _write(root, module, filename, body):
    directory = os.path.join(root, "fullfinity", "modules", module, "routes")
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, filename), "w", encoding="utf-8") as fh:
        fh.write("from fullfinity.engine.controller import Controller, route\n" + body)


class RouteIdentityCompositionTest(TestCase):
    """The behaviour itself. A static gate cannot prove a route still answers."""

    def _compose(self, probe: str, modules: set):
        try:
            registry = compose_controllers_for_db(probe, modules)
            return registry, dict(_db_route_registries[probe])
        finally:
            _db_controller_registries.pop(probe, None)
            _db_route_registries.pop(probe, None)

    def _forget(self, controller_name: str, class_name: str):
        """`_pending_controllers` is global — a probe class left behind would join every
        later composition in the suite."""
        entries = _pending_controllers.get(controller_name)
        if entries:
            entries[:] = [e for e in entries if e["controller"].__name__ != class_name]
            if not entries:
                _pending_controllers.pop(controller_name, None)
        controller_mod._route_registry.pop(class_name, None)

    async def test_two_handlers_may_share_a_name_without_losing_a_route(self):
        """The shipped bug, reconstructed. Both routes must survive and each must dispatch
        its OWN function — under method-name keying one of them simply ceased to exist."""

        class _IdentityBase(Controller):
            _name = "identity_probe_base"

            @route("/identity_probe/alpha", methods=["GET"], auth="public")
            async def collide(self, request=None):
                return "alpha"

        class _IdentityExtension(Controller):
            _name = "identity_probe_ext"
            __inherit__ = "identity_probe_base"

            @route("/identity_probe/beta", methods=["GET"], auth="public")
            async def collide(self, request=None):
                return "beta"

        try:
            registry, routes = self._compose(
                "identity_probe_db", {"identity_probe_base", "identity_probe_ext"}
            )
            merged = routes["identity_probe_base"]
            instance = registry["identity_probe_base"](request=None)

            alpha = merged[("/identity_probe/alpha", ("GET",))]
            beta = merged[("/identity_probe/beta", ("GET",))]
            self.assertEqual(await alpha["method"](instance), "alpha")
            self.assertEqual(await beta["method"](instance), "beta")
            self.assertIs(alpha["declaring_class"], _IdentityBase)
            self.assertIs(beta["declaring_class"], _IdentityExtension)
        finally:
            self._forget("identity_probe_base", "_IdentityBase")
            self._forget("identity_probe_ext", "_IdentityExtension")

    async def test_a_declared_override_wins_and_super_still_reaches_the_base(self):
        """Same path and verbs = the same route, so the later module replaces it. `super()`
        has to keep working: the handler is called as a plain function against the COMPOSED
        instance, so its MRO is intact and zero-arg `super()` binds on the defining class."""

        class _OverrideBase(Controller):
            _name = "override_probe_base"

            @route("/override_probe", methods=["GET"], auth="public")
            async def handler(self, request=None):
                return "base"

        class _OverrideExtension(Controller):
            _name = "override_probe_ext"
            __inherit__ = "override_probe_base"

            @route("/override_probe", methods=["GET"], auth="public")
            async def handler(self, request=None):
                return "wrapped(" + await super().handler(request) + ")"

        try:
            registry, routes = self._compose(
                "override_probe_db", {"override_probe_base", "override_probe_ext"}
            )
            merged = routes["override_probe_base"]
            self.assertEqual(len(merged), 1, "an override must replace the route, not add one")
            entry = merged[("/override_probe", ("GET",))]
            self.assertIs(entry["declaring_class"], _OverrideExtension)
            instance = registry["override_probe_base"](request=None)
            self.assertEqual(await entry["method"](instance), "wrapped(base)")
        finally:
            self._forget("override_probe_base", "_OverrideBase")
            self._forget("override_probe_ext", "_OverrideExtension")

    async def test_an_uninstalled_module_contributes_no_route(self):
        """Availability is per database, and the merged keys ARE the check dispatch makes.
        Asking the composed class for a method by NAME could not tell "not installed" from
        "another module defines that name" — and in the second case served that handler."""

        class _ScopedBase(Controller):
            _name = "scoped_probe_base"

            @route("/scoped_probe/base", methods=["GET"], auth="public")
            async def base_route(self, request=None):
                return "base"

        class _ScopedExtension(Controller):
            _name = "scoped_probe_ext"
            __inherit__ = "scoped_probe_base"

            @route("/scoped_probe/ext", methods=["GET"], auth="public")
            async def ext_route(self, request=None):
                return "ext"

        # Extensions are filtered by the MODULE that owns them, and this test file belongs
        # to core (never filtered) — so the probe has to claim a module of its own for the
        # exclusion to be expressible at all.
        # An extension declaring its own `_name` is pending under THAT name, not the base's.
        for entries in _pending_controllers.values():
            for entry in entries:
                if entry["controller"].__name__ == "_ScopedExtension":
                    entry["module"] = "scoped_probe_module"

        try:
            _, with_module = self._compose("scoped_probe_on", {"scoped_probe_module"})
            _, without_module = self._compose("scoped_probe_off", set())
            self.assertIn(("/scoped_probe/ext", ("GET",)), with_module["scoped_probe_base"])
            self.assertIn(("/scoped_probe/base", ("GET",)), without_module["scoped_probe_base"])
            self.assertNotIn(("/scoped_probe/ext", ("GET",)), without_module["scoped_probe_base"])
        finally:
            self._forget("scoped_probe_base", "_ScopedBase")
            self._forget("scoped_probe_ext", "_ScopedExtension")


class RouteOverrideDeclarationGateTest(TestCase):
    """The STATIC half — `check --only controllers`."""

    def _repo_root(self):
        import fullfinity

        return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

    def test_the_shipped_repo_is_clean(self):
        violations = gate.check_route_overrides_are_declared(self._repo_root())
        self.assertEqual(violations, [], msg="\n".join(violations))

    def test_an_override_without_its_route_is_flagged(self):
        """Redefining the method name alone binds nothing — the route keeps answering with
        the implementation it already had, and the override silently never runs."""
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                tmp,
                "core",
                "main.py",
                "class MainController(Controller):\n"
                "    _name = 'main'\n"
                "    @route('/api/load_profile', methods=['GET'], auth='internal')\n"
                "    async def load_profile(self, request):\n"
                "        pass\n",
            )
            _write(
                tmp,
                "ai",
                "profile.py",
                "class AiProfileController(Controller):\n"
                "    _name = 'ai_profile'\n"
                "    __inherit__ = 'main'\n"
                "    async def load_profile(self, request):\n"
                "        pass\n",
            )
            violations = gate.check_route_overrides_are_declared(tmp)
            self.assertEqual(len(violations), 1, msg="\n".join(violations))
            self.assertIn("AiProfileController.load_profile", violations[0])

    def test_a_declared_override_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                tmp,
                "core",
                "main.py",
                "class MainController(Controller):\n"
                "    _name = 'main'\n"
                "    @route('/api/load_profile', methods=['GET'], auth='internal')\n"
                "    async def load_profile(self, request):\n"
                "        pass\n",
            )
            _write(
                tmp,
                "ai",
                "profile.py",
                "class AiProfileController(Controller):\n"
                "    _name = 'ai_profile'\n"
                "    __inherit__ = 'main'\n"
                "    @route('/api/load_profile', methods=['GET'], auth='internal')\n"
                "    async def load_profile(self, request):\n"
                "        pass\n",
            )
            self.assertEqual(gate.check_route_overrides_are_declared(tmp), [])

    def test_a_plain_helper_sharing_a_routed_name_in_ANOTHER_base_is_not_flagged(self):
        """Compositions are separate namespaces, so a routed name in one says nothing about
        a same-named helper in another."""
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                tmp,
                "alpha",
                "a.py",
                "class AlphaBase(Controller):\n"
                "    _name = 'alpha'\n"
                "    @route('/alpha/ping', methods=['GET'], auth='public')\n"
                "    async def ping(self, request):\n"
                "        pass\n",
            )
            _write(
                tmp,
                "beta",
                "b.py",
                "class BetaBase(Controller):\n"
                "    _name = 'beta'\n"
                "    async def ping(self, request):\n"
                "        pass\n",
            )
            self.assertEqual(gate.check_route_overrides_are_declared(tmp), [])

    def test_only_module_narrows_reporting(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                tmp,
                "core",
                "main.py",
                "class MainController(Controller):\n"
                "    _name = 'main'\n"
                "    @route('/api/thing', methods=['GET'], auth='internal')\n"
                "    async def thing(self, request):\n"
                "        pass\n",
            )
            _write(
                tmp,
                "addon",
                "t.py",
                "class AddonController(Controller):\n"
                "    _name = 'addon'\n"
                "    __inherit__ = 'main'\n"
                "    async def thing(self, request):\n"
                "        pass\n",
            )
            self.assertEqual(len(gate.check_route_overrides_are_declared(tmp, only_module="addon")), 1)
            self.assertEqual(gate.check_route_overrides_are_declared(tmp, only_module="core"), [])
