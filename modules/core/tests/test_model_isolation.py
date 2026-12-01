# SPDX-License-Identifier: Apache-2.0
"""Guards the import-once model loader.

Model classes are imported exactly once and shared across databases (module models live
in the model registry; core models are collected by inspection). Composition must never
cache or mutate an imported template: every entry in a database's model_cache has to be a
fresh per-DB composed subclass that owns its own _fields. If that invariant breaks, one
tenant's custom fields / selection choices would leak into another.
"""

import inspect
import importlib
import pkgutil

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import Model, all_registered_models


def _imported_templates():
    """All imported (shared) model classes — module models from the registry, plus core
    models collected the same way the loader collects them (by inspection)."""
    templates = {}
    for c in all_registered_models():
        templates[id(c)] = c
    import fullfinity.modules.core.models as core_pkg

    for _, modname, _ in pkgutil.iter_modules(core_pkg.__path__):
        if modname.startswith("_"):
            continue
        mod = importlib.import_module(f"fullfinity.modules.core.models.{modname}")
        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if issubclass(obj, Model) and obj is not Model:
                templates[id(obj)] = obj
    return templates


class ModelIsolationTest(TestCase):
    async def test_no_imported_template_is_cached_directly(self):
        template_ids = set(_imported_templates().keys())
        leaked = [name for name, cls in self.env.model_cache.items() if id(cls) in template_ids]
        assert leaked == [], f"composition cached the shared imported template for: {leaked}"

    async def test_composed_class_owns_its_fields(self):
        templates = {c.__name__: c for c in _imported_templates().values()}
        Template = templates.get("Contact")
        Composed = get_model("Contact")

        assert Template is not None, "Contact template should be discoverable"
        # Composed is a distinct per-DB subclass of the template, with its own _fields dict.
        assert Composed is not Template, "composed Contact must not be the shared template"
        assert issubclass(Composed, Template)
        assert Composed._fields is not Template._fields, "composed must own its _fields dict"
