# SPDX-License-Identifier: Apache-2.0
"""A worker must recover when the shared version counter goes BACKWARDS.

`VersionedCache` keeps an in-process cache plus a version number, and re-reads a shared
counter in Valkey to decide when to drop it. That counter normally only increases — so the
check was `global > local`.

It does not only increase. `initialize_valkeys(flush_on_startup=True)` used to flush db13,
the database those counters live in, and every CLI invocation runs it: `check`, `test`,
`resolve`, an upgrade. After a flush the counter reads back as 0 while a running worker
still holds 5, `0 > 5` is false, and that worker never invalidates again — it serves stale
menus, views and translations for the life of the process.

That is what made freshly-loaded translations appear only after a server restart. Two
things stop it: the flush no longer touches db13 (there is nothing there but counters), and
the comparison asks the question it actually means — "is this the version I cached under?"

Run with:
    ./fullfinity-server -c config.yaml test --module core -k CacheVersionReset
"""

from fullfinity.engine.testing import TestCase


class TestCacheVersionReset(TestCase):
    async def test_a_reset_counter_still_invalidates(self):
        """Drives the real `_sync_version` with a counter that has gone backwards.

        Patches the Valkey the cache reads so the shared counter reports 0 while the worker
        holds 5 — exactly the state a startup flush leaves behind — and asserts the cached
        data is dropped. Under the old `>` rule this cache would survive, which is the bug.
        """
        from fullfinity.engine import valkey as valkey_module
        from fullfinity.engine.ormcache import VersionedCache

        class _FakeValkey:
            def __init__(self, value):
                self._value = value

            def get(self, _key):
                return self._value

        cache = VersionedCache("test_reset_probe")
        db = "probe_db"
        cache.set_all(db, {"Save": "\u062d\u0641\u0638"})
        cache._local_versions[db] = 5
        cache._last_sync.pop(db, None)

        original = valkey_module.get_valkey
        valkey_module.get_valkey = lambda _name: _FakeValkey(None)  # flushed -> key absent
        try:
            cache._sync_version(db)
        finally:
            valkey_module.get_valkey = original

        self.assertIsNone(
            cache.get_all(db),
            "a worker whose local version is AHEAD of the shared counter kept serving its "
            "stale cache — this is what made loaded translations need a server restart",
        )
        self.assertEqual(cache._local_versions[db], 0, "local version did not resync")

    async def test_a_normal_bump_still_invalidates(self):
        """The ordinary case must keep working: counter moves forward, cache clears."""
        from fullfinity.engine import valkey as valkey_module
        from fullfinity.engine.ormcache import VersionedCache

        class _FakeValkey:
            def get(self, _key):
                return b"7"

        cache = VersionedCache("test_bump_probe")
        db = "probe_db"
        cache.set_all(db, {"Save": "old"})
        cache._local_versions[db] = 6
        cache._last_sync.pop(db, None)

        original = valkey_module.get_valkey
        valkey_module.get_valkey = lambda _name: _FakeValkey()
        try:
            cache._sync_version(db)
        finally:
            valkey_module.get_valkey = original

        self.assertIsNone(cache.get_all(db))
        self.assertEqual(cache._local_versions[db], 7)

    async def test_an_unchanged_version_keeps_the_cache(self):
        """And it must NOT clear on every call — that would defeat the cache entirely."""
        from fullfinity.engine import valkey as valkey_module
        from fullfinity.engine.ormcache import VersionedCache

        class _FakeValkey:
            def get(self, _key):
                return b"3"

        cache = VersionedCache("test_same_probe")
        db = "probe_db"
        cache.set_all(db, {"Save": "keep"})
        cache._local_versions[db] = 3
        cache._last_sync.pop(db, None)

        original = valkey_module.get_valkey
        valkey_module.get_valkey = lambda _name: _FakeValkey()
        try:
            cache._sync_version(db)
        finally:
            valkey_module.get_valkey = original

        self.assertEqual(cache.get_all(db), {"Save": "keep"}, "cache cleared when nothing changed")

    async def test_the_invalidation_bus_is_not_flushed_on_startup(self):
        """db13 holds only version counters. Clearing it gains nothing and desyncs every
        live worker, so it must not be in the startup flush list."""
        import inspect

        from fullfinity.engine import valkey as valkey_module

        source = inspect.getsource(valkey_module.initialize_valkeys)
        flush_section = source.split("if flush_on_startup:", 1)[1]

        self.assertNotIn(
            '"versioned_cache_valkey"',
            flush_section,
            "the versioned-cache invalidation bus is being flushed on startup again — that "
            "resets the counters live workers compare against and pins their stale caches",
        )
        # The genuinely disposable ones stay.
        self.assertIn('"websockets_valkey"', flush_section)
        self.assertIn('"job_runner_valkey"', flush_section)


class TestInvalidationSettlesAfterCommit(TestCase):
    """An invalidation bumps the shared version AGAIN when its transaction commits.

    The first bump is seen at once, while the writes behind it are uncommitted: a peer worker
    rebuilds from the old committed rows and caches them under the new version. Without a
    second bump after the commit, that stale build lives until the next unrelated change —
    a module update's new button was drawn and then refused as "not an invokable action".
    """

    async def test_one_after_commit_bump_per_cache_per_transaction(self):
        from fullfinity.engine import valkey as valkey_module
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.ormcache import VersionedCache

        class _CountingValkey:
            def __init__(self):
                self.value = 0

            def incr(self, _key):
                self.value += 1
                return self.value

        counter = _CountingValkey()
        cache = VersionedCache("test_settle_probe")
        env = env_ctx.get()
        db = env.db_name
        before = list(env._after_commit_hooks)
        original = valkey_module.get_valkey
        valkey_module.get_valkey = lambda _name: counter
        try:
            for _ in range(3):        # a module update invalidates once per view it writes
                cache.invalidate()
            self.assertEqual(counter.value, 3, "each invalidation must still bump at once")
            mine = [h for h in env._after_commit_hooks if getattr(h, "_versioned_cache", None) is cache]
            self.assertEqual(len(mine), 1, "one settle bump per cache per transaction, not one per write")

            cache.set(db, "index", "built from the pre-commit rows")
            await mine[0]()           # the commit
            self.assertEqual(counter.value, 4, "the commit did not bump the version again")
            self.assertIsNone(cache.get_all(db), "a build made before the commit survived it")
        finally:
            valkey_module.get_valkey = original
            env._after_commit_hooks[:] = before
