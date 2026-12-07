# SPDX-License-Identifier: Apache-2.0
"""An `__inherit__` extension's class name is free; only a class that DEFINES a model needs a
unique one.

The registry used to key every class by its bare name, so two modules that each extended a
model with a class of the same name (`class SaleOrder(Model): __inherit__ = "SaleOrder"`, or two
`SaleOrderExtension`s) refused to load together — on a customer's database, and only with that
particular combination installed, which neither author could see.
"""

from fullfinity.engine.base import Char, Model
from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.env import Env
from fullfinity.engine.exceptions import ConfigurationError, ORMError, ValidationError
from fullfinity.engine.testing import TestCase


def _cls(class_name, module, **attrs):
    """A model class as a module's file would define it (its `__module__` is where it lives)."""
    return type(class_name, (Model,), {"__module__": module, **attrs})


class TestExtensionClassNamesAreFree(TestCase):
    def _env(self):
        env = Env(db_manager=DatabaseManager(), db_name="__extension_names_probe__", conn=None)
        env.model_cache = {}
        env.model_registry = {}
        env.through_models = []
        return env

    def _base(self):
        return _cls("ProbeOrder", "ff_probe_core.models.order", _verbose_name="Probe Order", name=Char())

    async def _compose(self, *contributions):
        env = self._env()
        module_models, order = {}, {}
        for model, module in contributions:
            order.setdefault(module, len(order))
            env._collect_model_data(model, module_models, module)
        await env._compose_models(module_models, order)
        return env

    async def test_two_modules_extend_a_model_with_a_class_named_after_it(self):
        env = await self._compose(
            (self._base(), "probe_core"),
            (_cls("ProbeOrder", "ff_probe_a.models.order", __inherit__="ProbeOrder", a_note=Char()), "probe_a"),
            (_cls("ProbeOrder", "ff_probe_b.models.order", __inherit__="ProbeOrder", b_note=Char()), "probe_b"),
        )
        fields = env.model_cache["ProbeOrder"]._fields
        self.assertIn("a_note", fields)
        self.assertIn("b_note", fields)

    async def test_two_modules_name_their_extensions_alike(self):
        env = await self._compose(
            (self._base(), "probe_core"),
            (
                _cls("ProbeOrderExtension", "ff_probe_a.models.order", __inherit__="ProbeOrder", a_note=Char()),
                "probe_a",
            ),
            (
                _cls("ProbeOrderExtension", "ff_probe_b.models.order", __inherit__="ProbeOrder", b_note=Char()),
                "probe_b",
            ),
        )
        fields = env.model_cache["ProbeOrder"]._fields
        self.assertIn("a_note", fields)
        self.assertIn("b_note", fields)
        # An extension is not a second name for the model it extends.
        self.assertNotIn("ProbeOrderExtension", env.model_cache)

    async def test_one_file_imported_under_two_names_composes_once(self):
        # A relative import beside an absolute `custom.<module>...` one loads a file twice:
        # two class objects, one definition. It must stay one contribution, the later copy
        # replacing the earlier — composing both put the stale copy's methods first.
        source = "/srv/addons/probe_a/models/order.py"

        def copy(module, answer):
            async def which(self):
                return answer

            return _cls(
                "ProbeOrderExtension",
                module,
                __inherit__="ProbeOrder",
                _definition_file=source,
                a_note=Char(),
                which=which,
            )

        env = await self._compose(
            (self._base(), "probe_core"),
            (copy("probe_a.models.order", "first copy"), "probe_a"),
            (copy("custom.probe_a.models.order", "second copy"), "probe_a"),
        )
        composed = env.model_cache["ProbeOrder"]
        copies = [c for c in composed.__mro__ if c.__name__ == "ProbeOrderExtension"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(await composed.which(None), "second copy")

    async def test_two_modules_defining_one_model_still_conflict(self):
        with self.assertRaises(ValidationError):
            await self._compose(
                (self._base(), "probe_core"),
                (_cls("ProbeOrder", "ff_probe_a.models.order", name=Char()), "probe_a"),
            )

    async def test_extending_a_model_nobody_defines_names_the_missing_dependency(self):
        with self.assertRaises(ConfigurationError) as caught:
            await self._compose(
                (_cls("ProbeOrder", "ff_probe_a.models.order", __inherit__="ProbeMissing", a_note=Char()), "probe_a"),
            )
        self.assertIn("ProbeMissing", str(caught.exception))
        self.assertIn("probe_a", str(caught.exception))

    async def test_looking_up_an_extension_class_name_says_which_model_to_ask_for(self):
        # core's `class EmailMessage(Model): __inherit__ = "Message"` — once a second name.
        with self.assertRaises(ORMError) as caught:
            self.env("EmailMessage")
        self.assertIn("'Message'", str(caught.exception))
