"""Guard: the hardcoded enterprise-module gate list must cover every module under
fullfinity/enterprise/.

Gating keys on a HARDCODED list (`_ENTERPRISE_MODULES`) compiled into the engine — that's the
security boundary (a self-hoster can't edit the binary, and it keys on identifier so moving
the module's files can't make it free). The one risk is a DEV adding an enterprise module and
forgetting to add it to the list, shipping it ungated. This test catches exactly that.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.licensing import _ENTERPRISE_MODULES, discover_enterprise_dir_modules


class TestEnterpriseGateCompleteness(TestCase):
    async def test_every_enterprise_dir_module_is_gated(self):
        on_disk = discover_enterprise_dir_modules()
        missing = sorted(on_disk - set(_ENTERPRISE_MODULES))
        self.assertEqual(
            missing,
            [],
            f"These modules live in fullfinity/enterprise/ but are NOT in _ENTERPRISE_MODULES "
            f"(so they'd ship UNGATED): {missing}. Add them to "
            f"fullfinity/engine/licensing/__init__.py.",
        )
