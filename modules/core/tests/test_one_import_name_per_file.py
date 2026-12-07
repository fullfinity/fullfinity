# SPDX-License-Identifier: Apache-2.0
"""Every Python file is loaded once, under one name.

A module outside the `fullfinity` package is imported by its own folder name
(`platform_accounts`), but the code of `custom/` imported its modules as
`custom.platform_accounts`. Each file reached both ways loaded twice: two copies of every
class and function in it. A mock patched one copy and the code called the other, an
exception raised from one copy escaped an `except` naming the other, and model composition
saw every model of two modules twice — all without an error anywhere.
"""

import os
import sys

from unittest import mock

from fullfinity.engine.module_registry import module_import_name, resolve_ledger_hook
from fullfinity.engine.testing import TestCase

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))


class TestOneImportNamePerFile(TestCase):
    def test_a_module_of_the_package_is_imported_by_its_qualified_name(self):
        # Never as a bare `sales`/`barcode`, which would shadow an installed package.
        self.assertEqual(
            module_import_name(os.path.join(_PROJECT_ROOT, "fullfinity", "modules", "sales")),
            ("fullfinity.modules.sales", _PROJECT_ROOT),
        )

    def test_any_other_module_is_imported_by_its_folder_name(self):
        # Wherever it is mounted — its code, tests and ledger hooks write `deploy.…`.
        custom = os.path.join(_PROJECT_ROOT, "custom")
        self.assertEqual(module_import_name(os.path.join(custom, "deploy")), ("deploy", custom))
        self.assertEqual(module_import_name("/app/modules/my_app"), ("my_app", "/app/modules"))

    def test_a_ledger_hook_is_imported_under_its_modules_own_name(self):
        # Released `custom/` entries say `custom.<module>.…`, and a released entry is
        # immutable: the hook is still imported as the module's own name, not a second one.
        imported = []

        def fake_import(dotted):
            imported.append(dotted)
            return mock.Mock(backfill="the hook")

        with mock.patch("importlib.import_module", fake_import):
            self.assertEqual(resolve_ledger_hook("custom.deploy.migrations:backfill", "deploy"), "the hook")
            resolve_ledger_hook("my_module.migrations:backfill", "my_module")
            resolve_ledger_hook("fullfinity.modules.projects.migrations:backfill", "projects")
        self.assertEqual(
            imported,
            ["deploy.migrations", "my_module.migrations", "fullfinity.modules.projects.migrations"],
        )

    def test_no_file_of_the_project_is_loaded_under_two_names(self):
        # By the time any test runs, the install has imported every module under test.
        names_by_file = {}
        for name, module in list(sys.modules.items()):
            # A sys.modules entry can be a placeholder rather than a module.
            path = vars(module).get("__file__") if isinstance(module, type(sys)) else None
            if not path or name == "__main__":
                continue
            path = os.path.realpath(path)
            if path.startswith(_PROJECT_ROOT + os.sep):
                names_by_file.setdefault(path, set()).add(name)
        twice = {
            os.path.relpath(path, _PROJECT_ROOT): sorted(names)
            for path, names in names_by_file.items()
            if len(names) > 1
        }
        self.assertEqual(twice, {}, f"Loaded under more than one name: {twice}")
