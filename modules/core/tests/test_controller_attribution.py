# SPDX-License-Identifier: Apache-2.0
"""A controller belongs to the module whose FILE defines it — never to whoever imported it.

Controllers used to be attributed to the "currently importing module", an ambient value set
per directory as route files are scanned. So a module-level
`from fullfinity.modules.core.routes.web import get_base_template` in another module executed
core's class body under THAT module's context, and core's own base controller was recorded as
belonging to it. Two were, both of them BASES:

  * `web`     recorded as `portal`         (portal/routes/portal.py imports get_base_template)
  * `reports` recorded as `sale_inventory`

For a base controller the consequence is total, and silent. Per-database composition skips any
contributor whose module is not installed — so a base stamped with a module the database lacks
removes the base itself, nothing composes under that name, and every request falls back to the
core-only class. The public website therefore depended on `portal` being installed: on a site
with website + blog and no portal, the homepage redirected to the backend app and every CMS
page answered 404, with nothing misconfigured and nothing raised anywhere.

Nothing about that is visible from reading either module. This audit reads every registered
controller and asserts the recorded module is the one that owns its file, so a fourth
cross-module import cannot quietly re-attribute a base again.

Run: ./fullfinity-server -c config.yaml test --module core -k controller_attribution
"""

import sys

from fullfinity.engine.controller import (
    Controller,
    _pending_controllers,
    compose_controllers_for_db,
)
from fullfinity.engine.module_registry import module_for_file
from fullfinity.engine.router import get_current_module, set_current_module
from fullfinity.engine.testing import TestCase


class TestControllerAttribution(TestCase):
    async def test_the_two_victim_files_resolve_to_core(self):
        """The resolver itself, on the two real files that were mis-attributed.

        Deterministic and meaningful in EVERY run, which the audit below is not: that one can
        only see a real mis-attribution when the module that steals the class is loaded, and a
        scoped run does not load it — so on broken code the audit passes and only a full-suite
        run catches it. These two assertions fail on broken resolution regardless of scope.

        Note for anyone tempted to test this by defining a `Controller` subclass inside a test
        while `set_current_module("other")` is active: that cannot work. The runner imports
        test files under a synthetic name that is absent from `sys.modules`, so a class defined
        in one has no resolvable file at all and legitimately falls back to the ambient value.
        It looks like the bug and is not.
        """
        cases = {
            # The `web` base, stolen by `portal` importing `get_base_template` at module level.
            "fullfinity/modules/core/routes/web.py": "core",
            # The `reports` base. An engine file: no manifest above it, and engine code ships
            # with every database, so "core" is the right answer rather than a miss.
            "fullfinity/engine/reports.py": "core",
        }
        wrong = {
            path: module_for_file(path)
            for path, expected in cases.items()
            if module_for_file(path) != expected
        }
        self.assertFalse(
            wrong,
            "these files must resolve to the module that owns them, whatever module happens to "
            f"import them first: {wrong}",
        )

    async def test_registration_prefers_the_file_over_the_importing_module(self):
        """The WIRING: the metaclass must consult the file, not the ambient import context.

        The resolver test above passes even with the metaclass reverted to the ambient value,
        and the audit below only bites when the stealing module is loaded. This closes the gap
        by staging the exact collision: the ambient context says `crm`, while the class points
        at a real, already-imported core file. The file has to win.

        `__module__` is set in the class body so that `sys.modules` can resolve it — which is
        what a class defined in a test file cannot offer (see the note above).
        """
        previous = get_current_module()
        try:
            set_current_module("crm")

            class _AttributionWiringProbe(Controller):
                # A real module, loaded at boot, whose file belongs to core.
                __module__ = "fullfinity.modules.core.routes.web"
                _name = "attribution_wiring_probe"

            recorded = next(
                (
                    entry.get("module")
                    for entry in _pending_controllers.get("attribution_wiring_probe", [])
                    if entry["controller"] is _AttributionWiringProbe
                ),
                "<not registered>",
            )
        finally:
            set_current_module(previous)
            _pending_controllers.pop("attribution_wiring_probe", None)

        self.assertEqual(
            recorded,
            "core",
            f"registration recorded {recorded!r} — the ambient importing module — for a class "
            "whose file belongs to 'core'. A base controller stamped this way vanishes from "
            "every database that lacks the importing module.",
        )

    async def test_every_controller_is_attributed_to_the_module_owning_its_file(self):
        wrong = []
        for controller_name, entries in _pending_controllers.items():
            for entry in entries:
                cls = entry["controller"]
                defining = sys.modules.get(cls.__module__)
                path = getattr(defining, "__file__", None)
                if not path:
                    # No resolvable file (exec-defined); the ambient fallback is all there is.
                    continue
                owner = module_for_file(path)
                recorded = entry.get("module")
                if owner and recorded != owner:
                    wrong.append(
                        f"{controller_name}: {cls.__name__} recorded as {recorded!r} "
                        f"but its file belongs to {owner!r}"
                        f"{' — and it is a BASE controller' if not entry.get('inherits') else ''}"
                    )

        self.assertFalse(
            wrong,
            "controllers attributed to a module that does not own their file — a cross-module "
            "import stamped them. For a base controller this removes it from every database "
            "without that module:\n  " + "\n  ".join(wrong),
        )

    async def test_the_web_base_composes_with_no_optional_modules(self):
        """The floor: `web` must compose on a database that has only core.

        This is the shape the mis-attribution broke. It asserts the base survives module
        filtering, which is what a public site's homepage and every CMS page depend on.
        """
        registry = compose_controllers_for_db("attribution_probe_core_only", {"core"})
        self.assertIn(
            "web",
            registry,
            "no `web` controller composed for a core-only database — a request would fall "
            "back to the core-only class, redirecting the homepage to /app and answering 404 "
            "for every CMS page.",
        )
