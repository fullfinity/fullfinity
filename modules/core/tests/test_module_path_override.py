# SPDX-License-Identifier: Apache-2.0
"""`--module-path` reaches every process that loads the config.

The flag used to write the paths into the launching process's config only. The server's workers
and the job runner load the config FILE again in their own processes, so they never saw it: a
module on that path was served with no static files and no routes, and nothing said why. The
flag now travels in `FULLFINITY_MODULE_PATHS`, which `load_config` applies wherever it runs.
"""

import os
import tempfile

from fullfinity.engine import config as config_module
from fullfinity.engine.config import MODULE_PATHS_ENV, load_config
from fullfinity.engine.testing import TestCase


class TestModulePathOverride(TestCase):
    def _config_file(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, "config.yaml")
        with open(path, "w") as fh:
            fh.write("MODULE_PATHS:\n  - fullfinity/modules\n")
        return path

    def _isolate(self):
        original = config_module.GLOBAL_CONFIG
        before = os.environ.get(MODULE_PATHS_ENV)

        def restore():
            config_module.GLOBAL_CONFIG = original
            if before is None:
                os.environ.pop(MODULE_PATHS_ENV, None)
            else:
                os.environ[MODULE_PATHS_ENV] = before

        self.addCleanup(restore)

    async def test_a_fresh_load_in_another_process_gets_the_override(self):
        self._isolate()
        os.environ[MODULE_PATHS_ENV] = "fullfinity/modules, /opt/my_modules"
        load_config(self._config_file())
        self.assertEqual(
            config_module.GLOBAL_CONFIG["MODULE_PATHS"], ["fullfinity/modules", "/opt/my_modules"]
        )

    async def test_without_it_the_file_answers(self):
        self._isolate()
        os.environ.pop(MODULE_PATHS_ENV, None)
        load_config(self._config_file())
        self.assertEqual(config_module.GLOBAL_CONFIG["MODULE_PATHS"], ["fullfinity/modules"])
