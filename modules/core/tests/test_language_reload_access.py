# SPDX-License-Identifier: Apache-2.0
"""Enabling or reloading a language writes shipped translations onto seeded records of every
installed model with a `translate=True` field (`Language._fill_shipped_record_translations`),
as the administrator who pressed it — the only role shown Reload Translations.

So every such model must be writable by `core_admin`. One that is not (report actions and
report templates were writable by nobody) refuses the administrator on its first record,
and enabling the language fails half-done. A model gaining its first translatable field is
exactly when that is forgotten, so it is pinned here rather than found by pressing.
"""
from fullfinity.engine.base import ORMError, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestLanguageReloadAccess(TestCase):
    async def test_admin_may_write_every_model_with_shipped_translations(self):
        env = env_ctx.get()
        names = []
        for model_name, definition in (env.model_registry or {}).items():
            if definition.get("_transient"):
                continue
            try:
                model = get_model(model_name)
            except ORMError:
                continue
            if model._translatable_fields:
                names.append(model_name)
        self.assertTrue(names, "no model with a translatable field was found")
        async with self.act_as_role("core_admin"):
            refused = sorted(n for n in names if not get_model(n).probe_access("update"))
        self.assertEqual(
            refused, [],
            "Reload Translations writes these models as the administrator, who may not "
            f"update them — grant core_admin write on each in security YAML: {refused}",
        )
