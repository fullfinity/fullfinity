# SPDX-License-Identifier: Apache-2.0
"""A module whose Python does not import stops the server, naming the file.

It used to be logged and skipped: the models a package lists stayed unregistered, the
routes a controller file declares were never mounted, and the server started anyway — the
module's screens opened onto missing models and its URLs answered 404, with nothing a user
could report that led back to the cause.
"""

import os
import shutil
import sys
import tempfile

from fullfinity.engine.testing import TestCase


class TestModuleImportIsFatal(TestCase):
    def _module(self, files):
        root = tempfile.mkdtemp(prefix="ff_broken_")
        module = os.path.join(root, "ff_broken_module_probe")
        for rel, text in files.items():
            path = os.path.join(module, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        self.addCleanup(shutil.rmtree, root, True)
        self.addCleanup(lambda: [sys.modules.pop(n) for n in list(sys.modules) if n.startswith("ff_broken_module_probe")])
        return module

    def _load(self, module):
        """Through the one loader boot and a live install both use."""
        from fullfinity.engine.module_registry import ModuleImportError, import_module_python

        sys.path.insert(0, os.path.dirname(module))
        self.addCleanup(sys.path.remove, os.path.dirname(module))
        with self.assertRaises(ModuleImportError) as caught:
            import_module_python(module, os.path.basename(module), module_identifier="core")
        return str(caught.exception)

    def test_a_models_package_that_fails_stops_startup(self):
        module = self._module({
            "__init__.py": "",
            "models/__init__.py": "from . import thing\n",
            "models/thing.py": "raise RuntimeError('broken on purpose')\n",
        })
        message = self._load(module)
        self.assertIn("ff_broken_module_probe.models", message)
        self.assertIn("broken on purpose", message)

    def test_a_controller_file_that_fails_stops_startup(self):
        module = self._module({
            "__init__.py": "",
            "controllers/__init__.py": "",
            "controllers/routes.py": "import a_package_that_does_not_exist_anywhere\n",
        })
        message = self._load(module)
        self.assertIn("routes.py", message)
        self.assertIn("a_package_that_does_not_exist_anywhere", message)

    def test_test_files_are_never_imported_by_the_module_system(self):
        """`tests/` is the test runner's: a half-written test must not stop a server, and a
        test's probe models must not be composed into a live database."""
        from fullfinity.engine.module_registry import import_module_python

        module = self._module({
            "__init__.py": "",
            "tests/__init__.py": "",
            "tests/test_broken.py": "raise RuntimeError('a test file was imported')\n",
        })
        sys.path.insert(0, os.path.dirname(module))
        self.addCleanup(sys.path.remove, os.path.dirname(module))
        import_module_python(module, os.path.basename(module), module_identifier="core")
        self.assertNotIn("ff_broken_module_probe.tests.test_broken", sys.modules)


class TestFailedRebuildKeepsTheRegistry(TestCase):
    async def test_a_rebuild_that_raises_leaves_the_previous_cache_in_force(self):
        """A double-buffered rebuild that fails part-way used to leave the env reading its
        half-built temporaries: an empty registry, and every later request on the database
        answering "Model registry is not initialized" until the process restarted."""
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.base import get_model

        env = env_ctx.get()
        registry_before = env.model_registry

        def broken(*_args, **_kwargs):
            raise RuntimeError("a model no longer composes")

        # The composition step itself: the realistic way a rebuild fails part-way.
        env._collect_model_data = broken
        try:
            with self.assertRaises(RuntimeError):
                await env.build_caches(clear_cache=True)
        finally:
            del env._collect_model_data  # back to the class's method

        self.assertIs(env.model_registry, registry_before)
        self.assertTrue(env.model_registry)
        # And the database still answers.
        self.assertIsNotNone(await get_model("Company").filter().order_by("id ASC").first())
