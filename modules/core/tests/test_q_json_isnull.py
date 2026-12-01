# SPDX-License-Identifier: Apache-2.0
"""`__isnull` / `__isnotnull` on a JSON column treat an empty container as empty.

A `JSON` field commonly defaults to `{}`, and "still holding the empty default" is
semantically "not set". So the ORM's SQL `isnull`/`isnotnull` must match not only real
NULL but also an empty jsonb (`{}`, `[]`, `""`, json `null`) — identical to the
client-side form `visible:` evaluator. This guards that whole class (empty object AND
empty array), not just the one field that surfaced it.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_q_json_isnull
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q


class TestQJsonIsNull(TestCase):
    async def setUp(self):
        # UserFilter.arch is a plain JSON field (nullable, no company scoping).
        UserFilter = get_model("UserFilter")
        self.f_null = await UserFilter.create(name="json_null", arch=None)
        self.f_empty_obj = await UserFilter.create(name="json_empty_obj", arch={})
        self.f_empty_arr = await UserFilter.create(name="json_empty_arr", arch=[])
        self.f_empty_str = await UserFilter.create(name="json_empty_str", arch="")
        self.f_full_obj = await UserFilter.create(name="json_full_obj", arch={"a": 1})
        self.f_full_arr = await UserFilter.create(name="json_full_arr", arch=[1, 2])

    async def _names(self, qs):
        return {r.name for r in await qs.all()}

    EMPTY = {"json_null", "json_empty_obj", "json_empty_arr", "json_empty_str"}
    FULL = {"json_full_obj", "json_full_arr"}

    # --- kwargs form: .filter(arch__isnull=...) --------------------------------

    async def test_jsonempty_filter_isnull_matches(self):
        UserFilter = get_model("UserFilter")
        names = await self._names(
            UserFilter.filter(name__startswith="json_", arch__isnull=True)
        )
        self.assertEqual(names, self.EMPTY)

    async def test_jsonempty_filter_isnotnull_populated(self):
        UserFilter = get_model("UserFilter")
        names = await self._names(
            UserFilter.filter(name__startswith="json_", arch__isnotnull=True)
        )
        self.assertEqual(names, self.FULL)

    async def test_jsonempty_filter_isnull_false(self):
        # `isnull=False` inverts to the populated set, same as `isnotnull=True`.
        UserFilter = get_model("UserFilter")
        names = await self._names(
            UserFilter.filter(name__startswith="json_", arch__isnull=False)
        )
        self.assertEqual(names, self.FULL)

    # --- Q-object form: .filter(Q(arch__isnull=...)) ---------------------------

    async def test_jsonempty_q_isnull_matches(self):
        UserFilter = get_model("UserFilter")
        names = await self._names(
            UserFilter.filter(Q(name__startswith="json_") & Q(arch__isnull=True))
        )
        self.assertEqual(names, self.EMPTY)

    async def test_jsonempty_q_isnotnull_populated(self):
        UserFilter = get_model("UserFilter")
        names = await self._names(
            UserFilter.filter(Q(name__startswith="json_") & Q(arch__isnotnull=True))
        )
        self.assertEqual(names, self.FULL)

    async def test_jsonempty_q_isnotnull_false(self):
        # `isnotnull=False` inverts to the empty set, same as `isnull=True`.
        UserFilter = get_model("UserFilter")
        names = await self._names(
            UserFilter.filter(Q(name__startswith="json_") & Q(arch__isnotnull=False))
        )
        self.assertEqual(names, self.EMPTY)
