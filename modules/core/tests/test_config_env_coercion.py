# SPDX-License-Identifier: Apache-2.0
"""A declared default types a setting even when the caller reads it bare.

Environment variables are always strings, and a container bridges its environment into the
config. Coercion is driven by the caller's `default` — but most call sites read a well-known
key with no default at all (`get_config("SHOW_DBS")`), so those values arrived as raw strings.
`SHOW_DBS=false` was truthy: the database selector stayed on, and `/get_databases` kept
publishing every database name, while the operator believed they had switched it off.
"""
from fullfinity.engine import config as config_module
from fullfinity.engine.config import get_config
from fullfinity.engine.testing import TestCase


class TestConfigEnvCoercion(TestCase):
    def _with_config(self, **values):
        """Swap in a config for the duration of one test, restoring whatever was loaded."""
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    async def test_bare_read_uses_the_declared_default_to_coerce(self):
        # The bug: read with no default, so nothing typed it and "false" stayed a truthy string.
        self._with_config(SHOW_DBS="false")
        self.assertIs(get_config("SHOW_DBS"), False)
        self._with_config(SHOW_DBS="true")
        self.assertIs(get_config("SHOW_DBS"), True)

    async def test_declared_int_default_types_a_bare_read(self):
        self._with_config(WORKERS="4")
        self.assertEqual(get_config("WORKERS"), 4)

    async def test_callers_own_default_still_wins(self):
        # An explicit default is the caller saying what type it expects, and must not be
        # overridden by the declared one.
        self._with_config(BATCH_SIZE="7")
        self.assertEqual(get_config("BATCH_SIZE", 0), 7)

    async def test_undeclared_key_is_untouched(self):
        # No declared default and none passed: nothing has said a type is expected, so the
        # value is returned as it was written. An all-digit password must stay a string.
        self._with_config(DB_PASSWORD="0123")
        self.assertEqual(get_config("DB_PASSWORD"), "0123")

    async def test_real_yaml_values_pass_through(self):
        # The same setting written as a YAML boolean was never broken; keep it that way.
        self._with_config(SHOW_DBS=False)
        self.assertIs(get_config("SHOW_DBS"), False)
