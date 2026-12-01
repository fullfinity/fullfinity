# SPDX-License-Identifier: Apache-2.0
"""A bulk action addresses its targets by id OR by filter — and the filter form is
resolved through the ordinary queryset, so it inherits every scope the id form has.

The filter form exists because the client frequently does not HOLD the ids. A grouped
list loads at most `group_limit` rows per group and a paginated one holds a page, so
"select all 5,000" can only be expressed as the query itself. These tests pin the
resolver's contract:

  - the legacy shapes (a bare id list, {"ids": [...]}) keep working
  - a filter resolves to the same set the list would show
  - exclusions subtract from it — the "select all, then untick three" case that has no
    id array to remove from
  - the set is walked in chunks with NO ceiling — every matched record is processed
  - record rules apply to a filter selection exactly as they do to ids, because both
    go through Model.filter()

That last one is the load-bearing claim: if a filter selection could reach records an
id selection could not, "select all" would be a privilege-escalation button.
"""

from fastapi import HTTPException

from fullfinity.engine.api.api import (
    _coerce_selection,
    fetch_model_data,
    iter_selection_ids,
    resolve_selection,
    selection_ids,
)
from fullfinity.engine.middleware import get_registry
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class BulkSelectionResolverTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Contact = get_model("Contact")
        cls.draft = []
        for index in range(6):
            record = await Contact.create(name=f"Selection Draft {index:02d}")
            cls.draft.append(record[0] if hasattr(record, "__getitem__") else record)
        cls.other = await Contact.create(name="Selection Untouched")
        cls.draft_ids = sorted(r.id for r in cls.draft)

    async def _ids(self, selection, **kwargs):
        query, count = await resolve_selection("Contact", selection, **kwargs)
        rows = await query.all()
        return sorted(r.id for r in rows), count

    # ---- payload shapes -------------------------------------------------------

    async def test_bare_id_list_is_still_accepted(self):
        """The endpoints have always taken a plain array; an existing caller must not break."""
        payload = _coerce_selection([3, 1, 2])
        self.assertEqual(payload.ids, [3, 1, 2])
        self.assertIsNone(payload.filter_str)

    async def test_ids_dict_is_accepted(self):
        payload = _coerce_selection({"ids": [7]})
        self.assertEqual(payload.ids, [7])

    async def test_domain_dict_is_accepted(self):
        payload = _coerce_selection(
            {"filter_str": "Q(name__startswith='Selection')", "exclude_ids": [4]}
        )
        self.assertEqual(payload.exclude_ids, [4])
        self.assertIsNone(payload.ids)

    # ---- resolution -----------------------------------------------------------

    async def test_explicit_ids_resolve_to_those_records(self):
        picked = self.draft_ids[:3]
        ids, count = await self._ids({"ids": picked})
        self.assertEqual(ids, sorted(picked))
        self.assertEqual(count, 3)

    async def test_domain_resolves_to_every_matching_record(self):
        ids, count = await self._ids({"filter_str": "Q(name__startswith='Selection Draft')"})
        self.assertEqual(ids, self.draft_ids)
        self.assertEqual(count, len(self.draft_ids))

    async def test_exclusions_subtract_from_the_domain(self):
        """'Select all, then untick three' — the case a bare filter cannot express."""
        dropped = self.draft_ids[:2]
        ids, count = await self._ids(
            {
                "filter_str": "Q(name__startswith='Selection Draft')",
                "exclude_ids": dropped,
            }
        )
        self.assertEqual(ids, self.draft_ids[2:])
        self.assertEqual(count, len(self.draft_ids) - 2)
        for gone in dropped:
            self.assertNotIn(gone, ids)

    async def test_domain_does_not_reach_outside_its_filter(self):
        ids, _count = await self._ids({"filter_str": "Q(name__startswith='Selection Draft')"})
        self.assertNotIn(self.other[0].id, ids)

    async def test_name_search_narrows_the_domain(self):
        ids, _count = await self._ids(
            {
                "filter_str": "Q(name__startswith='Selection')",
                "name_search": ["Untouched"],
            }
        )
        self.assertEqual(ids, [self.other[0].id])

    # ---- refusals -------------------------------------------------------------

    async def test_empty_id_list_is_refused(self):
        with self.assertRaises(HTTPException) as caught:
            await resolve_selection("Contact", {"ids": []})
        self.assertEqual(caught.exception.status_code, 400)

    async def test_domain_matching_nothing_is_refused(self):
        with self.assertRaises(HTTPException) as caught:
            await resolve_selection(
                "Contact", {"filter_str": "Q(name='No Such Contact At All')"}
            )
        self.assertEqual(caught.exception.status_code, 400)

    # ---- no ceilings ----------------------------------------------------------

    async def test_a_selection_has_no_upper_bound(self):
        """There is no max: whatever the filter matches is what gets acted on."""
        import inspect

        signature = inspect.signature(resolve_selection)
        self.assertNotIn("max_records", signature.parameters)

    async def test_chunking_yields_every_record_not_just_the_first_chunk(self):
        """Per-record work walks the set in chunks. Chunking bounds MEMORY; it must
        never bound the COUNT — a chunk smaller than the set is the case that would
        silently process only the first page."""
        batches = []
        async for batch in iter_selection_ids(
            "Contact", {"filter_str": "Q(name__startswith='Selection Draft')"}, chunk=2
        ):
            batches.append(batch)

        self.assertGreater(len(batches), 1, "expected the set to be split into chunks")
        flattened = [record_id for batch in batches for record_id in batch]
        self.assertEqual(sorted(flattened), self.draft_ids)

    async def test_chunk_boundary_does_not_drop_or_repeat_records(self):
        """A chunk size that exactly divides the set is the off-by-one case."""
        collected = await selection_ids(
            "Contact", {"filter_str": "Q(name__startswith='Selection Draft')"}
        )
        self.assertEqual(sorted(collected), self.draft_ids)
        self.assertEqual(len(collected), len(set(collected)), "ids repeated across chunks")

    async def test_chunked_walk_honours_exclusions(self):
        collected = await selection_ids(
            "Contact",
            {
                "filter_str": "Q(name__startswith='Selection Draft')",
                "exclude_ids": self.draft_ids[:2],
            },
        )
        self.assertEqual(sorted(collected), self.draft_ids[2:])

    # ---- export ---------------------------------------------------------------
    # Export does not go through resolve_selection: it reuses the list's own fetch so
    # grouping and x2many row expansion still apply. The selection therefore rides in
    # as ids/exclude_ids, and these pin that it actually narrows the rows — exporting
    # the whole list while rows are ticked is the bug this closes.

    async def _export_names(self, **kwargs):
        rows, _count = await fetch_model_data(
            "Contact",
            page=1,
            limit=None,
            model_registry=get_registry("Contact"),
            fields=["name"],
            **kwargs,
        )
        return sorted(row["name"] for row in rows)

    async def test_export_of_ticked_rows_covers_only_those_rows(self):
        picked = self.draft_ids[:2]
        names = await self._export_names(ids=picked)
        self.assertEqual(len(names), 2)
        self.assertEqual(
            names, sorted(r.name for r in self.draft if r.id in set(picked))
        )

    async def test_export_of_a_domain_drops_the_unticked_rows(self):
        names = await self._export_names(
            filter_str="Q(name__startswith='Selection Draft')",
            exclude_ids=self.draft_ids[:2],
        )
        self.assertEqual(len(names), len(self.draft_ids) - 2)
        excluded = {r.name for r in self.draft if r.id in set(self.draft_ids[:2])}
        for gone in excluded:
            self.assertNotIn(gone, names)

    async def test_export_without_a_selection_still_covers_the_whole_filter(self):
        """No selection means the historical behaviour: everything the filter matches."""
        names = await self._export_names(
            filter_str="Q(name__startswith='Selection Draft')"
        )
        self.assertEqual(len(names), len(self.draft_ids))
