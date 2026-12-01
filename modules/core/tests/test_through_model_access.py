# SPDX-License-Identifier: Apache-2.0
"""A junction table is secured by the record that owns it — on BOTH sides of the wire.

A model named as some ManyToMany's `through=` carries no `ModelAccess`: the security gate
exempts it from needing one, and rule A2 rejects one if you add it. Its rows are the
relationship, and the relationship is secured by the record that owns it.

The server has always agreed — `_model_access_denial` returns None for a through table
before it consults any grant. The CLIENT did not: the embedded-list widget resolved
permissions by searching `model_access` for an entry that can never exist, so an editable
junction grid rendered read-only for everyone, admin included, against a backend that would
have accepted the write. It shipped as the POS register's Accepted Tenders list, where no
tender could be added at all.

So `model_meta` now carries `through_table`, and these tests pin the two halves to the same
set. They run over whatever models this database actually has rather than naming one, so the
invariant holds for every junction — including ones a third-party module introduces.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k through_model_access
"""

from fullfinity.engine.action_builder import build_model_meta
from fullfinity.engine.testing import TestCase


class ThroughModelAccessTests(TestCase):
    def _models(self):
        """Every composed model this database can describe, by name.

        `model_cache` can hold an entry `get_model_info` cannot resolve (a model whose owning
        module is composed but not fully registered), and one of those must not fail a sweep
        that is about something else — so they are skipped, and the count is asserted below.
        """
        from fullfinity.engine.middleware import get_model_info

        out = []
        for name, cls in sorted(self.env.model_cache.items()):
            try:
                get_model_info(name)
            except Exception:
                continue
            out.append((name, cls))
        return out

    def _junctions(self):
        return [(name, cls) for name, cls in self._models() if getattr(cls, "_is_through_table", False)]

    async def test_this_database_actually_has_a_junction_to_test(self):
        """Otherwise every assertion below passes vacuously — the failure mode that makes a
        sweep look green while testing nothing."""
        self.assertTrue(self._junctions(), "no through models composed; the sweeps below prove nothing")
        self.assertGreater(len(self._models()), 50, "too few describable models to call this a sweep")

    async def test_the_server_exempts_exactly_what_model_meta_flags(self):
        """The invariant, over every model. The server skipping its ACL for a model the
        client believes needs a grant is precisely how a grid ends up read-only against a
        backend that would have accepted the write."""
        for name, cls in self._models():
            flagged = (await build_model_meta(name))["through_table"]
            self.assertEqual(flagged, bool(getattr(cls, "_is_through_table", False)), name)

    async def test_a_junction_is_not_gated_by_a_grant_it_cannot_have(self):
        """`_model_access_denial` short-circuits on a junction, so every operation is allowed
        at the MODEL level. The write is still gated — by the ACL and record rules of the
        record that owns the relationship, which is the whole point."""
        for name, cls in self._junctions():
            for operation in ("read", "create", "update", "delete"):
                self.assertIsNone(cls._model_access_denial(operation), f"{name}.{operation}")

    async def test_an_ordinary_model_is_still_gated(self):
        """The exemption must not have widened. Run with access control ENFORCED — every test
        otherwise runs inside the ambient `elevate()`, which short-circuits this same function
        and would make the assertion pass without consulting a single grant."""
        ordinary = [(n, c) for n, c in self._models() if not getattr(c, "_is_through_table", False)]
        self.assertTrue(ordinary)
        async with self.act_as_role("core_internal"):
            denials = [n for n, c in ordinary if c._model_access_denial("delete") is not None]
            self.assertTrue(denials, "no ordinary model denied anything; the ACL is not being consulted")
            # ...and a junction still short-circuits even for this restricted role.
            for name, cls in self._junctions():
                self.assertIsNone(cls._model_access_denial("create"), name)

    async def test_model_meta_still_carries_the_rest_of_its_contract(self):
        """`build_model_meta` is documented as the single source of truth, and a path that
        omitted one of its keys has caused this same class of bug before (a transient
        wizard's grid rendering read-only). Adding a key must not drop one."""
        name = self._models()[0][0]
        meta = await build_model_meta(name)
        for key in ("track", "collaborate", "transient", "archivable",
                    "controlled_edits", "verbose_name", "through_table"):
            self.assertIn(key, meta)
