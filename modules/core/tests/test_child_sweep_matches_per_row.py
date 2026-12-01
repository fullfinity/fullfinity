# SPDX-License-Identifier: Apache-2.0
"""A loaded collection serializes the same whether its rows are swept or walked.

`serialize()` used to send every child row of a loaded collection through the per-record
path — ~60us a line, 15ms of a 19ms order-with-lines read whose database time was 2ms. It
now sweeps the child PAGE column-wise once and hands rows out by the parent index. That is
a second implementation of what a child row looks like, and a second implementation is only
safe while something proves the two agree.

So this does not assert what a child row SHOULD contain. It serializes the same records
with the sweep on and off and asserts the payloads are identical — through a page (a list)
and through a single record (a form's `.first()`), for a bare collection, for a collection
whose children name a relation (which ADDS that relation, never narrows the row: the email
context depends on it), and for a ManyToMany one level down. It also asserts the sweep
ran, so a sweep that silently declined every case cannot pass as agreement.

Run: ./fullfinity-server -c config.yaml test --module core -k ChildSweep
"""

from fullfinity.engine import utils
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize

_SHAPES = [
    ["name", "contacts"],
    ["name", "contacts", "contacts__country"],
    ["name", "contacts__country__name"],
    ["name", "contacts", "contacts__categories"],
]


class ChildSweepMatchesPerRowTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        country = await get_model("Country").filter().first()
        category = (await get_model("ContactCategory").create(name="Sweep Category"))[0]
        cls.parent_ids = []
        for p in range(3):
            parent = (await Contact.create(name=f"Sweep Parent {p}", entity_type="Company"))[0]
            cls.parent_ids.append(parent.id)
            for c in range(p + 1):   # 1, 2 and 3 children — uneven, so the index matters
                await Contact.create(
                    name=f"Sweep Child {p}.{c}",
                    parent=parent.id,
                    email=f"sweep{p}{c}@t.test" if c % 2 else None,
                    country=country.id if (country and c % 2 == 0) else None,
                    categories=[["link", [category.id]]] if c == 0 else [],
                )
        # A parent with no children: an empty collection that WAS loaded still emits [].
        cls.parent_ids.append((await Contact.create(name="Sweep Parent Empty", entity_type="Company"))[0].id)

    async def _prefetch(self, fields):
        paths = sorted({"__".join(f.split("__")[:i]) for f in fields if "__" in f
                        for i in range(2, f.count("__") + 1)} | {"contacts"})
        return paths

    async def _page(self, fields):
        Contact = get_model("Contact")
        return await (
            Contact.filter(id__in=self.parent_ids)
            .order_by("id ASC")
            .prefetch_related(*await self._prefetch(fields))
            .all()
        )

    async def _record(self, fields):
        Contact = get_model("Contact")
        return await (
            Contact.filter(id=self.parent_ids[2])
            .prefetch_related(*await self._prefetch(fields))
            .first()
        )

    def _assert_same(self, swept, walked, fields):
        swept_rows = swept if isinstance(swept, list) else [swept]
        walked_rows = walked if isinstance(walked, list) else [walked]
        self.assertEqual(len(swept_rows), len(walked_rows), f"{fields}: row counts differ")
        for s, w in zip(swept_rows, walked_rows):
            s_children, w_children = s.get("contacts"), w.get("contacts")
            self.assertEqual(
                s_children is None, w_children is None,
                f"{fields}: collection present in one payload only: swept={s_children!r} walked={w_children!r}",
            )
            for sc, wc in zip(s_children or [], w_children or []):
                diff = {
                    k: (sc.get(k, "<absent>"), wc.get(k, "<absent>"))
                    for k in set(sc) | set(wc)
                    if sc.get(k, "<absent>") != wc.get(k, "<absent>")
                }
                self.assertFalse(diff, f"{fields}: child {wc.get('id')} differs (swept, walked): {diff}")
            self.assertEqual(s, w, f"{fields}: parent {w.get('id')} differs outside its children")

    async def _both(self, load, fields):
        swept_before = utils._child_sweeps
        swept = await serialize(await load(fields), list(fields))
        ran = utils._child_sweeps > swept_before
        utils._SWEEP_CHILDREN = False
        try:
            walked = await serialize(await load(fields), list(fields))
        finally:
            utils._SWEEP_CHILDREN = True
        return swept, walked, ran

    async def test_a_page_of_parents_serializes_identically(self):
        for fields in _SHAPES:
            swept, walked, ran = await self._both(self._page, fields)
            self.assertTrue(ran, f"{fields}: the sweep declined, so this proves nothing")
            self._assert_same(swept, walked, fields)

    async def test_a_single_record_serializes_identically(self):
        for fields in _SHAPES:
            swept, walked, ran = await self._both(self._record, fields)
            self.assertTrue(ran, f"{fields}: the sweep declined, so this proves nothing")
            self._assert_same(swept, walked, fields)

    async def test_every_sibling_carries_its_display_name(self):
        """Contact's display_name is a compute reading the parent. Run on one row of a page it
        used to create the column blank for the siblings — the first child read
        "Acme, Jane" and the rest "". Both paths must name every line."""
        for sweep in (True, False):
            utils._SWEEP_CHILDREN = sweep
            try:
                payload = await serialize(await self._record(["name", "contacts"]), ["name", "contacts"])
            finally:
                utils._SWEEP_CHILDREN = True
            names = [c["display_name"] for c in payload["contacts"]]
            self.assertEqual(
                names,
                [f"Sweep Parent 2, Sweep Child 2.{c}" for c in range(3)],
                f"sweep={sweep}: a sibling lost its display name",
            )

    async def test_a_named_child_relation_adds_it_without_narrowing_the_row(self):
        """The email context names a line's relations and still prints its scalars."""
        payload = await serialize(await self._record(["name", "contacts__country"]),
                                  ["name", "contacts__country"])
        child = payload["contacts"][0]
        self.assertIn("name", child)
        self.assertIn("country", child)
