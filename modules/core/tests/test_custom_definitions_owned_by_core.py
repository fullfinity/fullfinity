# SPDX-License-Identifier: Apache-2.0
"""Custom field and model definitions belong to `core`, so removing Builder keeps them.

Builder creates a field as a definition row plus a real column. The engine turns the row into
an ORM field when it composes the models. The columns are credited to the `custom` owner and
survive an uninstall, but the definition tables used to be Builder's own, so removing Builder
(a downgrade from the licensed apps, for one) dropped every definition. The data stayed on
disk, unreachable from the app and the API, and nothing said so.

The definitions now live in `core`; Builder keeps only the screens that edit them. This pins
the ownership, which is the whole fix: a definition model credited to an enterprise module is
dropped when that module is uninstalled.
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.licensing._modules import is_enterprise_module
from fullfinity.engine.testing import TestCase

DEFINITION_MODELS = ("CustomModel", "CustomField", "FkCustomModelMenu")


class CustomDefinitionsOwnedByCoreTest(TestCase):
    async def test_definition_models_belong_to_core(self):
        ModelRegistry = get_model("ModelRegistry")
        for name in DEFINITION_MODELS:
            row = await ModelRegistry.filter(model=name).first()
            self.assertIsNotNone(row, f"{name} is not registered")
            self.assertEqual(row.module, "core", f"{name} is owned by {row.module!r}, not core")
            self.assertFalse(is_enterprise_module(row.module))

    async def test_definition_fields_belong_to_core(self):
        # A field credited to another module is dropped with it, even on a core-owned table.
        Field = get_model("Field")
        for name in DEFINITION_MODELS:
            owners = {
                f.module
                for f in await Field.filter(model__model=name).all()
                if f.module
            }
            self.assertEqual(owners, {"core"}, f"{name} has fields owned by {owners - {'core'}}")
