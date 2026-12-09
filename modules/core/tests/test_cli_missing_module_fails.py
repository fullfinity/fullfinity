# SPDX-License-Identifier: Apache-2.0
"""`-i`/`-u` naming a module no module path holds FAILS the command.

It used to be logged and skipped, and the command exited 0: a deploy or an app install that named
a module the server could not find reported success while nothing was installed. It is refused
now, before anything is installed, so the exit code says what happened.
"""
import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

_SERVER = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "fullfinity-server")


def _server():
    loader = SourceFileLoader("fullfinity_server_missing_module", os.path.abspath(_SERVER))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class _Env:
    """The database the command opens, as the test's own models (nothing is written)."""

    def __call__(self, name):
        return get_model(name)

    async def run_after_rollback_hooks(self):
        pass


class TestMissingModuleFailsTheCommand(TestCase):
    async def test_an_install_naming_a_missing_module_is_refused(self):
        server = _server()

        async def opened(db_name, module_operation=False):
            return _Env(), None, None, None

        async def released(*args):
            pass
        server.get_database_env = opened
        server.release_database_env = released
        with self.assertRaises(server.OperationRefused) as caught:
            await server.install_modules_cmd("any", ["core", "no_such_module_anywhere"])
        self.assertIn("no_such_module_anywhere", str(caught.exception))
