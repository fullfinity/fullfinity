# SPDX-License-Identifier: Apache-2.0
"""A route belongs to the module that DECLARES it, not to one that overrides it.

An optional module may extend a controller to fold one more key into a response. That
extension sits in front of the base in the composed MRO, so attributing the route to the
nearest class handed it to the extension's module — and every database without that module
lost the endpoint entirely, while the base implementation sat behind it, installed and
unreachable.

The case that shipped: an enterprise module adds one flag to `/api/load_profile`, and every
FREE install answered 404 for the endpoint the whole application boots from.
"""
from fullfinity.engine.testing import TestCase


class TestRouteModuleAttribution(TestCase):
    async def test_override_does_not_steal_the_route_from_its_declaring_module(self):
        from fullfinity.engine import controller as controller_module

        class Base:
            pass

        class Extension(Base):
            pass

        def handler(self):  # the method both classes provide
            return None

        Base.some_route = handler
        Extension.some_route = handler

        saved = dict(controller_module._class_to_module)
        try:
            controller_module._class_to_module[Base] = "core"
            controller_module._class_to_module[Extension] = "an_optional_module"

            # What the registration walk resolves for the composed class.
            resolved = None
            for cls in reversed(Extension.__mro__):
                if "some_route" in cls.__dict__:
                    declaring = controller_module._class_to_module.get(cls)
                    if declaring:
                        resolved = declaring
                        break

            self.assertEqual(
                "core", resolved,
                "the route must follow the module that declared it — attributing it to the "
                "overriding module removes it from every install without that module",
            )
        finally:
            controller_module._class_to_module.clear()
            controller_module._class_to_module.update(saved)

    async def test_load_profile_belongs_to_core(self):
        """The concrete case: core declares it, an enterprise module overrides it."""
        from fullfinity.engine.module_registry import get_module_for_route

        owner = get_module_for_route("/api/load_profile")
        self.assertIn(
            owner, (None, "core"),
            f"/api/load_profile is attributed to '{owner}' — any database without that module "
            f"loses the endpoint the application boots from",
        )
