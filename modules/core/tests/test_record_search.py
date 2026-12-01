# SPDX-License-Identifier: Apache-2.0
"""
The search box — `Model.search_q` and `searchable=` declarations (engine/record_search.py).

What a typed term matches is declared on the fields and answered in ONE place, which every
list search box, relation picker, stat card, export, bulk selection and the storefront asks.
These pin the meaning (every word, any field, relation hops), the access rule (a field the
reader cannot query is not searched), the list contract (the count is the real number of
matches — it used to be capped at the page size), the index (each searched column has one),
and the two gates: every model's declarations resolve, and no `name_search` override hand-
lists text lookups (which would make a field findable in a picker but not in the list).
"""

import ast
import os
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _tag():
    return uuid.uuid4().hex[:8]


class TestSearchMeaning(TestCase):
    async def setUp(self):
        self.Contact = get_model("Contact")
        self.t = _tag()
        self.company = (
            await self.Contact.create(name=f"Quillbrook {self.t} Trading", entity_type="Company", city="Lisbon")
        )[0]
        self.person = (
            await self.Contact.create(
                name=f"Imogen Vantablack{self.t}",
                email=f"imogen.v{self.t}@harbourline.example",
                phone="+44 20 7946 0958",
                parent=self.company.id,
                city="London",
            )
        )[0]
        self.other = (
            await self.Contact.create(name=f"Imogen Pellworth{self.t}", city="Lisbon")
        )[0]

    async def _found(self, text, model=None):
        model = model or self.Contact
        ids = {self.company.id, self.person.id, self.other.id}
        return {r.id for r in await model.filter(model.search_q(text)).all() if r.id in ids}

    async def test_a_word_matches_anywhere_in_the_name(self):
        self.assertEqual(await self._found(f"vantablack{self.t}"), {self.person.id})
        self.assertEqual(await self._found(f"Vantab {self.t}"), {self.person.id})
        # From the MIDDLE of a word — "phone" inside "iPhone", a code's tail.
        self.assertEqual(await self._found(f"antabla {self.t}"), {self.person.id})

    async def test_a_declared_field_matches(self):
        self.assertEqual(await self._found(f"harbourline imogen.v{self.t}"), {self.person.id})
        self.assertEqual(await self._found(f"rbourli {self.t}"), {self.person.id})

    async def test_digits_from_the_middle_of_a_phone_number_match(self):
        """A phone is stored in canonical form, one unbroken run of digits — only a substring
        match finds it by the part someone remembers."""
        self.assertEqual(await self._found(f"7946 {self.t}"), {self.person.id})

    async def test_a_two_character_word_must_start_a_word(self):
        """Too short for a trigram, so it is matched from the start of a word."""
        self.assertEqual(await self._found(f"va {self.t}"), {self.person.id})
        self.assertEqual(await self._found(f"nt {self.t}"), set())

    async def test_different_words_may_match_different_fields(self):
        """'imogen harbourline' — the name has one word, the email the other. A per-field
        search (each field must hold every word) finds nothing."""
        self.assertEqual(await self._found(f"imogen harbourline v{self.t}"), {self.person.id})

    async def test_every_word_must_match_somewhere(self):
        self.assertEqual(await self._found(f"imogen zzyzx{self.t}"), set())

    async def test_a_searchable_relation_matches_the_related_records_name(self):
        """A person is found by their company's name (Contact.parent is searchable)."""
        found = await self._found(f"quillbrook {self.t}")
        self.assertEqual(found, {self.company.id, self.person.id})

    async def test_a_field_not_declared_is_not_searched(self):
        """City is not in Contact's search set: the company has the tag word in its name and
        Lisbon as its city, and 'lisbon <tag>' still does not find it."""
        self.assertEqual(await self._found(f"{self.t}"), {self.company.id, self.person.id, self.other.id})
        self.assertEqual(await self._found(f"lisbon {self.t}"), set())

    async def test_a_one_character_word_matches_only_a_whole_word(self):
        """As a prefix it would match a third of a table; on its own it is a whole word."""
        self.assertEqual(await self._found(f"v {self.t}"), set())
        self.assertEqual(await self._found(f"imogen v{self.t}"), {self.person.id})

    async def test_text_with_no_words_matches_nothing(self):
        self.assertEqual(await self._found("!!! ..."), set())

    async def test_it_composes_like_any_q(self):
        q = self.Contact.search_q(f"imogen") & ~self.Contact.search_q(f"vantablack{self.t}")
        ids = {self.person.id, self.other.id}
        found = {r.id for r in await self.Contact.filter(q).all() if r.id in ids}
        self.assertEqual(found, {self.other.id})

    async def test_the_same_search_compiles_to_the_same_sql(self):
        """Aliases are numbered per search, so a prepared-statement cache can reuse it."""
        a = self.Contact.filter(self.Contact.search_q("acme london")).build_query()[0]
        b = self.Contact.filter(self.Contact.search_q("acme london")).build_query()[0]
        self.assertEqual(a, b)


class TestListSearch(TestCase):
    """The list query: search, filters, page and count are ONE query."""

    async def test_the_count_is_every_match_not_the_page_size(self):
        """It used to resolve the term with the PAGE SIZE as the limit, so a 2-row page
        reported 2 matches however many there were, and page 2 was empty."""
        from fullfinity.engine.api.api import fetch_model_data

        Contact = get_model("Contact")
        word = f"zephyrine{_tag()}"
        await Contact.create([{"name": f"{word} {i}"} for i in range(5)])
        page1, count = await fetch_model_data(
            "Contact", page=1, limit=2, name_search=[word], fields=["id", "name"], counter=True
        )
        page3, _ = await fetch_model_data(
            "Contact", page=3, limit=2, name_search=[word], fields=["id", "name"], counter=True
        )
        self.assertEqual(count, 5)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page3), 1)

    async def test_the_list_does_not_go_through_the_picker(self):
        """`name_search` is the PICKER: its overrides scope what a dropdown offers (the User
        picker drops service accounts). The list must not inherit that — the Users list shows
        every account — so the list paths never call it."""
        import fullfinity.engine.api.api as api

        source = open(api.__file__, encoding="utf-8").read()
        tree = ast.parse(source)
        callers = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    if (
                        isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr == "name_search"
                    ):
                        callers.add(node.name)
        # The picker endpoint, the import's exact lookup, and the many2many name lookup.
        self.assertFalse(
            callers & {"fetch_model_data", "_calculate_stats", "resolve_selection", "run_model_query"},
            callers,
        )


class TestPicker(TestCase):
    async def test_records_named_like_the_term_come_first(self):
        Contact = get_model("Contact")
        t = _tag()
        company = (await Contact.create(name=f"Marlowe{t} Holdings", entity_type="Company"))[0]
        # Five people found only through their company's name, and one NAMED like the term.
        await Contact.create([{"name": f"Person {i} {t}", "parent": company.id} for i in range(5)])
        named = (await Contact.create(name=f"Marlowe{t} Person"))[0]
        results = await Contact.name_search(term=f"marlowe{t}", limit=2)
        self.assertEqual({r.id for r in results}, {company.id, named.id})

    async def test_a_trailing_letter_narrows_the_name_as_you_type(self):
        Contact = get_model("Contact")
        t = _tag()
        smith = (await Contact.create(name=f"Orla{t} Smith"))[0]
        await Contact.create(name=f"Orla{t} Brennan")
        results = await Contact.name_search(term=f"orla{t} s", limit=10)
        self.assertEqual([r.id for r in results], [smith.id])

    async def test_a_fragment_of_the_name_finds_it(self):
        Contact = get_model("Contact")
        t = _tag()
        a = (await Contact.create(name=f"Orla{t} Smith"))[0]
        b = (await Contact.create(name=f"Orla{t} Brennan"))[0]
        results = await Contact.name_search(term=f"rla{t}", limit=10)
        self.assertEqual({r.id for r in results}, {a.id, b.id})

    async def test_an_exact_lookup_matches_the_name_only(self):
        Contact = get_model("Contact")
        t = _tag()
        exact = (await Contact.create(name=f"Ferris{t}", email=f"ferris{t}@x.example"))[0]
        results = await Contact.name_search(term=f"Ferris{t}", limit=5, operator="eq")
        self.assertEqual([r.id for r in results], [exact.id])
        self.assertFalse(await Contact.name_search(term=f"ferris{t}@x.example", limit=5, operator="eq"))


class TestSearchAccess(TestCase):
    async def test_a_path_the_reader_cannot_query_is_left_out_of_their_search(self):
        """A group-gated or secret field must not be findable by typing its value. The search
        asks `path_denial` — the same answer a client filter gets — for every path; deny the
        email path and a word only the email holds finds nothing."""
        from unittest import mock
        import fullfinity.engine.query_access as query_access

        Contact = get_model("Contact")
        t = _tag()
        person = (await Contact.create(name="Unrelated Name", email=f"secret{t}@hidden.example"))[0]
        found = lambda: Contact.filter(Contact.search_q(f"secret{t}")).filter(id=person.id).count()
        self.assertEqual(await found(), 1)
        real = query_access.path_denial
        with mock.patch.object(
            query_access, "path_denial",
            lambda model, path: (model, "email") if path == "email" else real(model, path),
        ):
            self.assertEqual(await found(), 0)


class TestSearchIndexes(TestCase):
    async def test_every_searched_column_has_a_search_index(self):
        """The compiler only searches through to indexed columns, and schema sync builds an
        index for each — so no search can fall back to scanning a table."""
        from fullfinity.engine import text_search
        from fullfinity.engine.record_search import search_paths

        existing = {
            r["indexname"]
            for r in await self.env.conn.fetch("SELECT indexname FROM pg_indexes WHERE indexname LIKE 'ftx%'")
        }
        missing = []
        for model_name in ("Contact", "Product", "ProductVariant", "SaleOrder", "Module"):
            try:
                model = get_model(model_name)
            except Exception:
                continue
            for path in search_paths(model, self.env):
                owner = model
                for part in path[:-1]:
                    owner = get_model(owner._fields[part].related_model)
                names = [
                    text_search.index_name(owner._table_name, path[-1]),
                    text_search.trigram_index_name(owner._table_name, path[-1]),
                ]
                if owner._fields[path[-1]].translate:
                    tr = text_search.translations_index_field(path[-1])
                    names.append(text_search.index_name(owner._table_name, tr))
                    names.append(text_search.trigram_index_name(owner._table_name, tr))
                for name in names:
                    if name not in existing:
                        missing.append(f"{model_name}: {'__'.join(path)} ({name})")
        self.assertEqual(missing, [])

    async def test_the_search_is_served_by_the_indexes(self):
        from fullfinity.engine import text_search

        Contact = get_model("Contact")
        sql, params = Contact.filter(Contact.search_q("harbour")).build_query()
        # A tiny test table is genuinely cheaper to walk (by scan, or the primary key and a
        # filter); turning both off asks only whether the search index CAN serve the query.
        await self.env.conn.execute("SET enable_seqscan = off")
        await self.env.conn.execute("SET enable_indexscan = off")
        try:
            plan = "\n".join(r[0] for r in await self.env.conn.fetch(f"EXPLAIN {sql}", *params))
        finally:
            await self.env.conn.execute("RESET enable_seqscan")
            await self.env.conn.execute("RESET enable_indexscan")
        table = Contact._table_name
        for field in ("name", "email"):
            self.assertIn(text_search.trigram_index_name(table, field), plan)
        # A short word is served by the word index instead.
        sql, params = Contact.filter(Contact.search_q("ha")).build_query()
        # A tiny test table is genuinely cheaper to walk (by scan, or the primary key and a
        # filter); turning both off asks only whether the search index CAN serve the query.
        await self.env.conn.execute("SET enable_seqscan = off")
        await self.env.conn.execute("SET enable_indexscan = off")
        try:
            plan = "\n".join(r[0] for r in await self.env.conn.fetch(f"EXPLAIN {sql}", *params))
        finally:
            await self.env.conn.execute("RESET enable_seqscan")
            await self.env.conn.execute("RESET enable_indexscan")
        self.assertIn(text_search.index_name(table, "email"), plan)


class TestSearchGates(TestCase):
    async def test_every_models_search_declarations_resolve(self):
        """A bad `searchable=` path (a typo, a hop to an unindexed column) raises when the plan
        is built — here, for every model, so it fails CI instead of the first search."""
        from fullfinity.engine.record_search import search_paths

        broken = []
        for model_name, info in self.env.model_registry.items():
            if info.get("_transient") or info.get("_is_through_table"):
                continue
            try:
                search_paths(get_model(model_name), self.env)
            except Exception as exc:  # noqa: BLE001 — collect every failure, not the first
                broken.append(f"{model_name}: {exc}")
        self.assertEqual(broken, [])

    async def test_every_model_can_be_searched_for_something(self):
        """A model with an empty search set answers EVERY typed term with nothing — its picker
        goes blank the moment someone types, with no error. (It used to skip the filter
        instead, offering arbitrary records whatever was typed.) A model with no stored text
        name declares what identifies it: `employee = ManyToOne(..., searchable=True)`."""
        from fullfinity.engine.record_search import search_paths

        # Rows no person searches for — internal links and the ORM's own test fixtures.
        internal = {"Reconciliation", "OrmGridSubline"}
        empty = []
        for model_name, info in sorted(self.env.model_registry.items()):
            if info.get("_transient") or info.get("_is_through_table") or model_name in internal:
                continue
            if not search_paths(get_model(model_name), self.env):
                empty.append(model_name)
        self.assertEqual(empty, [], f"declare a searchable field or relation on each: {empty}")

    async def test_no_name_search_override_hand_lists_text_lookups(self):
        """WHAT a term matches is declared with `searchable=`. A `name_search` override that
        adds `__icontains` conditions makes a field findable in a picker but not in the list
        (the list does not call name_search) — the two answers this replaced. Overrides may
        scope WHICH rows a picker offers, and do exact (`eq`) lookups."""
        from fullfinity.engine.Q import _SEARCH_LOOKUPS

        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))
        offenders = []
        for top in ("fullfinity/modules", "fullfinity/enterprise", "custom"):
            base = os.path.join(root, top)
            for dirpath, _dirs, files in os.walk(base):
                if "/tests" in dirpath or "node_modules" in dirpath:
                    continue
                for fname in files:
                    if not fname.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, fname)
                    source = open(path, encoding="utf-8").read()
                    if "def name_search" not in source:
                        continue
                    for node in ast.walk(ast.parse(source)):
                        if not (isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == "name_search"):
                            continue
                        for inner in ast.walk(node):
                            names = []
                            if isinstance(inner, ast.keyword) and inner.arg:
                                names.append(inner.arg)
                            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                                names.append(inner.value)
                            for name in names:
                                if "__" in name and name.rsplit("__", 1)[1] in _SEARCH_LOOKUPS:
                                    offenders.append(f"{os.path.relpath(path, root)}:{inner.lineno} {name}")
        self.assertEqual(offenders, [], "declare the field searchable=True instead")


class TestSearchHasNoInMemoryForm(TestCase):
    async def test_filtered_refuses_a_search_instead_of_matching_everything(self):
        """A SearchQ has no conditions; read as an ordinary Q it is the empty one and would
        keep every record. It must raise."""
        from fullfinity.engine.exceptions import ORMError

        Contact = get_model("Contact")
        records = await Contact.filter().limit(3).all()
        with self.assertRaises(ORMError):
            await records.filtered(Contact.search_q("anything"))


class TestPickerReplyShape(TestCase):
    async def test_a_single_match_still_serializes_as_a_list(self):
        """The dropdown reads an ARRAY. serialize() turns a one-element RecordList into one
        dict, so the picker's two-phase result must not be one."""
        from fullfinity.engine.utils import serialize

        Contact = get_model("Contact")
        t = _tag()
        await Contact.create(name=f"Solitaire{t}")
        found = await Contact.name_search(term=f"solitaire{t}", limit=10)
        payload = await serialize(found)
        self.assertIsInstance(payload, list)
        self.assertEqual(len(payload), 1)
