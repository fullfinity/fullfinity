# SPDX-License-Identifier: Apache-2.0
"""Databases that compose to the same classes share ONE set of them (#367).

A server holding many databases used to compose every model class again for each one —
seconds of CPU on the first request to each database after a restart, and about 12 MB per
database in every worker. The composition is a function of the installed modules (in load
order), the model classes imported, and the database's own custom models and fields, so
databases that agree on those now read the same composed classes.

What is pinned here is what makes that safe: a database with the same composition adopts
the shared classes instead of building its own; anything the classes are a function of
changes the key; and a rebuild on one database never edits the dicts another reads.

A "twin" database is the same database under a second name: it reads the same installed
modules through the same connection, which is exactly the case of two tenants with the
same apps.
"""

from fullfinity.engine.env import Env
from fullfinity.engine.testing import TestCase


class TestSharedComposition(TestCase):
    async def _twin(self, conn, suffix):
        name = f"{self.env.db_name}__twin_{suffix}"
        return Env(self.env.db_manager, name, None, conn), name

    def _forget(self, name):
        for registry in (
            Env._model_caches,
            Env._model_registry,
            Env._user_registry,
            Env._through_models,
            Env._model_cache_versions,
            Env._user_registry_versions,
            Env._automation_registry_versions,
            Env._rebuild_in_progress,
            Env._locks,
        ):
            registry.pop(name, None)
        Env._release_unused_compositions()

    # Two fresh twins are compared with EACH OTHER, never with the test database: earlier tests in
    # the same run create and roll back custom fields and models, which rebuild the test
    # database's own classes, so comparing against it passed or failed by test order (main was red
    # on CI shard 3 for exactly that). Two twins read the same installed modules through one
    # connection, which is the case of two tenants with the same apps.

    async def test_a_database_with_the_same_modules_reads_the_same_classes(self):
        pool = await self.env.db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as conn:
            first, a = await self._twin(conn, "same_a")
            second, b = await self._twin(conn, "same_b")
            try:
                await first.build_caches()
                await second.build_caches()
                self.assertIs(
                    Env._model_caches[b],
                    Env._model_caches[a],
                    "a database with the same modules composed its own copy of every class",
                )
                self.assertIs(Env._model_registry[b], Env._model_registry[a])
                self.assertIs(Env._through_models[b], Env._through_models[a])
                # The access registry is the database's own data and is never shared.
                self.assertIsNot(Env._user_registry[b], Env._user_registry[a])

                # A double-buffered rebuild (what an install or a version bump runs) of an
                # unchanged composition adopts it again rather than composing a copy.
                await second.build_caches(clear_cache=True)
                self.assertIs(Env._model_caches[b], Env._model_caches[a])
            finally:
                self._forget(b)
                self._forget(a)

    async def test_a_rebuild_never_edits_classes_another_database_reads(self):
        pool = await self.env.db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as conn:
            reader, a = await self._twin(conn, "reader")
            rebuilt, b = await self._twin(conn, "rebuild")
            try:
                await reader.build_caches()
                shared = Env._model_caches[a]
                shared_registry = Env._model_registry[a]
                before = dict(shared)
                before_registry = {k: id(v) for k, v in shared_registry.items()}
                await rebuilt.build_caches()
                self.assertIs(Env._model_caches[b], shared)
                # A build that is not double-buffered composes INTO the live dicts. On a
                # shared composition it must compose fresh ones instead.
                await rebuilt.build_caches()
                await rebuilt.build_caches(clear_cache=True)
                Env.clear_cache(b, "Contact")
                self.assertIs(Env._model_caches[a], shared)
                self.assertEqual(dict(shared), before, "another database's classes were replaced")
                self.assertEqual(
                    {k: id(v) for k, v in shared_registry.items()},
                    before_registry,
                    "another database's model registry was edited",
                )
                self.assertIn("Contact", shared)
            finally:
                self._forget(b)
                self._forget(a)

    async def test_custom_definitions_and_modules_are_part_of_the_key(self):
        pool = await self.env.db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as conn:
            twin, name = await self._twin(conn, "key")
            try:
                installed = twin._sort_modules_by_dependencies(
                    twin._expand_dependency_closure(await twin.fetch_installed_apps())
                )
                twin._custom_definition_rows = []
                plain = twin._composition_key(installed)
                self.assertEqual(plain, twin._composition_key(list(installed)), "the key is not stable")

                twin._custom_definition_rows = ["customfield:[('name', 'x_colour')]"]
                self.assertNotEqual(
                    plain,
                    twin._composition_key(installed),
                    "a database with a custom field would share classes that lack it",
                )

                twin._custom_definition_rows = []
                self.assertNotEqual(
                    plain,
                    twin._composition_key(installed[:-1]),
                    "a database with one module fewer would share classes that have it",
                )
                if len(installed) > 2:
                    reordered = installed[:-2] + [installed[-1], installed[-2]]
                    self.assertNotEqual(
                        plain,
                        twin._composition_key(reordered),
                        "the load order decides which fragment overrides which",
                    )
            finally:
                self._forget(name)


class TestClassStateGate(TestCase):
    """Shared classes are safe only while nothing stores per-database state on a class. The
    gate refuses it in our code; on a customer's server a module that does it gets private
    classes instead, so it can neither leak between databases nor stop one from opening."""

    def test_no_shipped_module_stores_state_on_a_model_class(self):
        import os

        import fullfinity
        from fullfinity.engine.class_state_gate import check_class_state

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
        violations = check_class_state(repo_root)
        self.assertEqual(violations, [], "\n".join(violations))

    def test_the_gate_names_every_way_to_put_state_on_a_class(self):
        from fullfinity.engine.class_state_gate import _scan_source

        source = (
            "class Order(Model):\n"
            "    _seen = {}\n"
            "    async def remember(self):\n"
            "        type(self)._last = self.id\n"            # 4
            "        self._seen[self.id] = True\n"            # 5
            "        self.__class__._count += 1\n"            # 6
            "    def configure(cls, value):\n"
            "        cls._rate = value\n"                     # 8
            "        setattr(cls, '_rate', value)\n"          # 9
            "        cls._seen.update({1: 2})\n"              # 10
            "async def route(env):\n"
            "    Product = get_model('Product')\n"
            "    Product._default = 1\n"                      # 13
            "    get_model('Contact')._default = 2\n"         # 14
        )
        self.assertEqual([line for line, _what in _scan_source(source)], [4, 5, 6, 8, 9, 10, 13, 14])

    def test_the_gate_leaves_correct_code_alone(self):
        from fullfinity.engine.class_state_gate import _scan_source

        source = (
            "class Order(Model):\n"
            "    _selection = {'a': 1}\n"
            "    async def compute(self):\n"
            "        self.total = 1\n"                        # a field on the record
            "        self._local = {}\n"                      # the instance's own state
            "        options = dict(self._selection)\n"       # reading class data
            "        options['b'] = 2\n"
            "class Helper:\n"                                 # not a model
            "    def build(cls):\n"
            "        cls._cached = 1\n"
        )
        self.assertEqual(_scan_source(source), [])


class TestCompositionSeal(TestCase):
    """The guarantee behind sharing: a composed class refuses an attribute write at runtime,
    however it is reached. A static scan sees only the spellings it knows."""

    def _run_as_module_code(self, source, **names):
        """Run `source` as if it lived in a module's models/ folder — its frames are not a test's."""
        namespace = dict(names)
        exec(compile(source, "/srv/addons/acme/models/acme_cache.py", "exec"), namespace)
        return namespace

    def test_module_code_cannot_store_state_on_a_model_class(self):
        from fullfinity.engine.base import get_model
        from fullfinity.engine.exceptions import InternalError

        Contact = get_model("Contact")
        cases = {
            "direct": "Contact._acme_rate = 1.5",
            "setattr": "setattr(Contact, '_acme_rate', 1.5)",
            # The indirection a static scan cannot follow.
            "helper": "def remember(target, key, value):\n    setattr(target, key, value)\nremember(Contact, '_acme_rate', 1.5)",
            "type(self)": "type(record)._acme_rate = 1.5",
        }
        record = Contact.__new__(Contact)
        for label, source in cases.items():
            try:
                self._run_as_module_code(source, Contact=Contact, record=record)
            except InternalError as refused:
                self.assertIn("share one set of model classes", str(refused), label)
            else:
                self.fail(f"{label}: module code stored state on a shared model class")
            self.assertNotIn("_acme_rate", Contact.__dict__, label)

    def test_module_code_cannot_delete_from_a_model_class(self):
        from fullfinity.engine.base import get_model
        from fullfinity.engine.exceptions import InternalError

        Contact = get_model("Contact")
        with self.assertRaises(InternalError):
            self._run_as_module_code("del Contact.get_display_name", Contact=Contact)

    def test_the_build_the_engine_and_tests_may_write(self):
        from fullfinity.engine.base import get_model
        from fullfinity.engine.models import composing_classes, set_class_attr

        Contact = get_model("Contact")
        self.assertIn("_composition_sealed", Contact.__dict__, "a composed class was left unsealed")
        try:
            with composing_classes():
                self._run_as_module_code("Contact._probe_build = 1", Contact=Contact)
            set_class_attr(Contact, "_probe_engine", 2)
            Contact._probe_test = 3  # this file is a test: a patch it makes is undone below
            self.assertEqual(
                (Contact._probe_build, Contact._probe_engine, Contact._probe_test), (1, 2, 3)
            )
        finally:
            for name in ("_probe_build", "_probe_engine", "_probe_test"):
                if name in Contact.__dict__:
                    delattr(Contact, name)

    def test_a_patch_undone_by_a_cleanup_is_restored(self):
        """`addCleanup(patcher.stop)` undoes the patch from the HARNESS — engine code, compiled
        in a release, with no test frame on the stack. It must still be let through, or the
        patch silently outlives its test (#367: three unrelated tests failed that way)."""
        from unittest import mock

        from fullfinity.engine.base import get_model
        from fullfinity.engine.exceptions import InternalError
        from fullfinity.engine.models import undoing_test_patches

        Contact = get_model("Contact")
        try:
            refused = mock.patch.object(Contact, "_probe_refused", 1, create=True)
            refused.start()
            with self.assertRaises(InternalError):
                self._run_as_module_code("patcher.stop()", patcher=refused)

            undone = mock.patch.object(Contact, "_probe_undone", 1, create=True)
            undone.start()
            with undoing_test_patches():
                self._run_as_module_code("patcher.stop()", patcher=undone)
            self.assertFalse("_probe_undone" in Contact.__dict__, "the cleanup left the patch on the class")
        finally:
            for name in ("_probe_refused", "_probe_undone"):
                if name in Contact.__dict__:
                    delattr(Contact, name)

    async def test_a_failing_cleanup_is_reported_not_swallowed(self):
        import types

        from fullfinity.engine.testing import TestCase as HarnessTestCase

        ran = []

        def fails():
            raise RuntimeError("could not undo")

        holder = types.SimpleNamespace(_cleanup_callbacks=[(ran.append, ("later",), {}), (fails, (), {})])
        failures = await HarnessTestCase._run_cleanup(holder)
        self.assertEqual(ran, ["later"], "a failing cleanup stopped the ones after it")
        self.assertEqual(len(failures), 1)
        self.assertIn("could not undo", failures[0])
