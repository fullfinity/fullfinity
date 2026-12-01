# SPDX-License-Identifier: Apache-2.0
"""Guard: a controller registers what it DECLARES, never what it inherits.

`register_controller` used to read `_name` / `__inherit__` with `getattr`, which walks the
MRO. Every subclass of a controller therefore inherited its parent's identity and registered
itself as one more extension of that same controller name.

For classes defined at import time that was invisible — they declare their own `__inherit__`
anyway. It broke on classes built at RUNTIME. A blog test helper builds

    type("ComposedWebForTest", (BlogControllerWebsite, WebControllerWebsite, WebController), {})

to get a realistic MRO without going through composition. That class declares nothing, so it
inherited `_name = "web"` and joined the pending list for "web". The next database composed
after it put `ComposedWebForTest` in the "web" bases — beside the very classes it already
derived from — and Python refused:

    TypeError: Cannot create a consistent method resolution order (MRO)

The damage landed in whatever composed next, so it read as unrelated ecommerce, portal and
website tests failing, with the set moving between runs depending on ordering. Both of those
properties — unrelated victim, non-reproducible set — are why this is pinned rather than
left to the suite.

Run: ./fullfinity-server -c config.yaml test --module core -k ControllerRegistrationScope
"""

from fullfinity.engine.controller import (
    Controller,
    _pending_controllers,
    compose_controllers_for_db,
    register_controller,
)
from fullfinity.engine.testing import TestCase


class ControllerRegistrationScopeTest(TestCase):
    def _pending_names(self, controller_name):
        return [entry["controller"].__name__ for entry in _pending_controllers.get(controller_name, [])]

    async def test_a_runtime_subclass_does_not_join_its_parents_registry(self):
        class _Parent(Controller):
            _name = "regscope_probe"

        before = self._pending_names("regscope_probe")
        self.assertIn("_Parent", before, "the declaring class must register itself")

        # The shape the blog helper uses: built at runtime, declaring nothing.
        ad_hoc = type("_AdHocFromTest", (_Parent,), {})
        register_controller(ad_hoc, module=None)

        after = self._pending_names("regscope_probe")
        self.assertNotIn(
            "_AdHocFromTest",
            after,
            "an inherited _name re-registered a runtime subclass as an extension — "
            "this is what poisoned composition with an MRO conflict",
        )

    async def test_a_declared_extension_still_registers(self):
        """The fix must not stop real extensions from composing."""

        class _Base(Controller):
            _name = "regscope_declared"

        class _Extension(Controller):
            __inherit__ = "regscope_declared"

        self.assertIn("_Base", self._pending_names("regscope_declared"))
        self.assertIn("_Extension", self._pending_names("regscope_declared"))

    async def test_composition_survives_an_ad_hoc_subclass(self):
        """End to end: build the ad-hoc class, then compose. It must not raise."""

        class _WebLike(Controller):
            _name = "regscope_web"

        class _Ext(Controller):
            __inherit__ = "regscope_web"

        type("_ComposedForTest", (_Ext, _WebLike), {})

        # Fresh db key so composition actually runs rather than hitting the per-db cache.
        composed = compose_controllers_for_db("regscope_db_probe", set())
        self.assertIsInstance(composed, dict)
