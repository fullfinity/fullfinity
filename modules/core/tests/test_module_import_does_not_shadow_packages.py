# SPDX-License-Identifier: Apache-2.0
"""A module of ours must never take over a top-level package name.

Module hooks used to be imported by putting the module's PARENT on `sys.path` and
importing the bare folder name. Any module whose folder matched an installed package then
shadowed it — and removing the path entry afterwards did not undo it, because the import
is cached in `sys.modules` under the bare name. Every later `import <name>` anywhere in
the process got our app module instead.

What it shipped as: `fullfinity/modules/barcode` displacing the `python-barcode` library,
so `barcode.writer` no longer existed and POS receipts silently printed without their
barcode on any install carrying the Barcode app. Nothing raised — the renderer degraded
to no block, which is right for a receipt and useless for finding the cause.

These run after the suite has installed every module and imported its hooks, which is
exactly when the shadowing happened.
"""

import os
import sys

from fullfinity.engine.testing import TestCase


PACKAGE_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)  # .../fullfinity
APP_DIRS = (
    os.path.join(PACKAGE_ROOT, "modules") + os.sep,
    os.path.join(PACKAGE_ROOT, "enterprise") + os.sep,
)


class TestModuleImportDoesNotShadowPackages(TestCase):
    async def test_no_app_module_holds_a_bare_top_level_name(self):
        """The general rule, not just the one casualty.

        A first-party module belongs in `sys.modules` under its package-qualified name
        (`fullfinity.modules.barcode`). A BARE entry pointing into our app directories
        means that name is now ours process-wide, and whatever third-party package shares
        it is unreachable — today, or the first time someone adds a module called
        `documents`, `events` or `calendar`.
        """
        offenders = []
        for name, module in list(sys.modules.items()):
            if "." in name or module is None:
                continue
            path = getattr(module, "__file__", None)
            if not path:
                continue
            path = os.path.abspath(path)
            if any(path.startswith(app_dir) for app_dir in APP_DIRS):
                offenders.append(f"{name} -> {path}")

        self.assertEqual(
            offenders,
            [],
            "these app modules have taken over a top-level import name: "
            + ", ".join(offenders),
        )

    async def test_the_barcode_library_is_still_reachable(self):
        """The concrete casualty, named so a regression reads as itself."""
        import barcode

        self.assertNotIn(
            os.path.join("fullfinity", "modules", "barcode"),
            os.path.abspath(barcode.__file__),
            "our Barcode app has taken over the `barcode` package name process-wide",
        )
        # The submodule the receipt renderer needs, and the one that vanished.
        __import__("barcode.writer")
