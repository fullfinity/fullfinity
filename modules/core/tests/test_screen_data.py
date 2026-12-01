# SPDX-License-Identifier: Apache-2.0
"""
A screen asks once — and batching changes only how many requests carry the questions.

The two endpoints here exist for latency, not for work: the queries behind a dashboard's
cards run in single-digit milliseconds, and the requests that used to carry them cost
hundreds on a real connection, thirty-three times over.

That makes the interesting risk a SILENT one. Batching is only safe if every sub-query is
still answered exactly as it would have been on its own — same rows, same access decisions —
and if one sub-query failing does not take the others down with it. Both are invisible when
they regress: a dashboard where a refused card blanks its twelve neighbours still renders,
and a batch that skipped a record rule still returns data. So these tests compare the
batched answer against the single-query answer, rather than merely asserting a shape.
"""

from fullfinity.engine.api.api import QueryPayload, run_model_query
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestScreenData(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()

    async def _controller(self):
        from fullfinity.modules.core.routes.screen_data import ScreenDataController

        return ScreenDataController(request=None)

    async def test_dashboard_values_match_asking_one_at_a_time(self):
        """Each widget's answer is what that widget's own request would have returned."""
        from fullfinity.modules.core.routes.screen_data import (
            DashboardValuesPayload,
            WidgetQuery,
        )

        Contact = get_model("Contact")
        await Contact.create([{"name": "Batch A"}, {"name": "Batch B"}])

        widgets = [
            WidgetQuery(key="contacts", model="Contact", mode="count", counter=True),
            WidgetQuery(key="users", model="User", mode="count", counter=True),
        ]
        batched = await (await self._controller()).dashboard_values(
            None, DashboardValuesPayload(widgets=widgets)
        )
        values = self._body(batched)["values"]

        for widget in widgets:
            alone = await run_model_query(
                widget.model, QueryPayload(mode="count", counter=True)
            )
            self.assertEqual(
                values[widget.key]["count"],
                alone["count"],
                f"{widget.key}: a batched answer must equal the answer asked for on its own",
            )

    async def test_one_bad_widget_does_not_blank_the_others(self):
        """A card the server refuses reports against its own key; its neighbours still draw."""
        from fullfinity.modules.core.routes.screen_data import (
            DashboardValuesPayload,
            WidgetQuery,
        )

        payload = DashboardValuesPayload(
            widgets=[
                WidgetQuery(key="good", model="Contact", mode="count", counter=True),
                # A filter naming a field that does not exist — the realistic shape of a
                # widget left behind by a rename.
                WidgetQuery(
                    key="bad",
                    model="Contact",
                    filter="(Q(no_such_field='x'))",
                    mode="count",
                    counter=True,
                ),
            ]
        )
        values = self._body(await (await self._controller()).dashboard_values(None, payload))["values"]

        self.assertIn("count", values["good"], "a healthy card must still answer")
        self.assertIn(
            "error",
            values["bad"],
            "a refused card must report against its own key — separate requests failed one "
            "card, and the batch must not fail thirteen",
        )

    async def test_view_data_carries_rows_columns_and_stats_together(self):
        from fullfinity.modules.core.routes.screen_data import ViewDataPayload

        Contact = get_model("Contact")
        await Contact.create(name="View Data Row")

        query = QueryPayload(page=1, limit=5, counter=True, fields=["name"])
        body = self._body(
            await (await self._controller()).view_data(
                None,
                "Contact",
                ViewDataPayload(
                    query=query,
                    activities=True,
                    stats=[{"name": "id", "type": "stat", "properties": {"aggregate": "count"}}],
                ),
            )
        )

        self.assertIn("rows", body)
        self.assertIn("activities", body)
        self.assertIn("stats", body)

        # The rows half must be byte-for-byte what the rows endpoint serves for the same
        # payload — that is what lets a caller seed the cache it already keeps for it.
        alone = await run_model_query("Contact", query)
        self.assertEqual(body["rows"]["count"], alone["count"])

    async def test_a_broken_decoration_does_not_blank_the_records(self):
        """A failing extra costs its own section, not the rows.

        This is the risk batching introduces and the reason each extra runs under a
        savepoint. On separate requests, a broken activity column killed the activity
        column; sharing one transaction lets it abort that transaction and take the records
        with it. The failure here is a REAL SQL error, not a Python one, because only a
        statement that reaches Postgres puts the transaction into the aborted state that
        makes every later query in the request fail too.
        """
        from fullfinity.engine.context import env_ctx
        from fullfinity.modules.core.routes import screen_data as screen_data_module
        from fullfinity.modules.core.routes.activity_stream import ActivityStreamController
        from fullfinity.modules.core.routes.screen_data import ViewDataPayload

        Contact = get_model("Contact")
        await Contact.create(name="Survives A Broken Column")

        async def _explode(self, request, payload):
            # A column that does not exist — the exact shape of a database behind its code.
            await env_ctx.get().conn.execute("SELECT no_such_column_at_all FROM contact")

        original = ActivityStreamController.get_model_activities
        ActivityStreamController.get_model_activities = _explode
        try:
            body = self._body(
                await (await self._controller()).view_data(
                    None,
                    "Contact",
                    ViewDataPayload(
                        query=QueryPayload(page=1, limit=5, counter=True, fields=["name"]),
                        activities=True,
                    ),
                )
            )
        finally:
            ActivityStreamController.get_model_activities = original

        self.assertTrue(
            body["rows"]["count"] >= 1,
            "the records must still come back — a broken decoration must not blank the screen",
        )
        self.assertEqual(body["activities"], [], "the failed section reports empty")

        # And the transaction is still usable afterwards: the savepoint rolled back only
        # the failed statement, so the request can keep working.
        self.assertTrue(await Contact.filter().exists(), "the transaction must survive")

    async def test_view_data_skips_what_the_screen_did_not_ask_for(self):
        """No stats config, no stats work — the same as when the banner made no request."""
        from fullfinity.modules.core.routes.screen_data import ViewDataPayload

        body = self._body(
            await (await self._controller()).view_data(
                None,
                "Contact",
                ViewDataPayload(query=QueryPayload(page=1, limit=1, counter=True)),
            )
        )
        self.assertNotIn("stats", body)
        self.assertNotIn("activities", body)
        self.assertNotIn("group_meta", body)

    def _body(self, response):
        """The dict inside a FastJSONResponse."""
        import json

        return json.loads(bytes(response.body))


class TestGroupedLaneScope(TestCase):
    """A board draws one lane per row of its GROUP model — and which rows those are is a
    question the group model alone cannot answer.

    A stage/status model is shared by every record of its model, so "all of them" is right
    and is what boards asked for from the start. A group model whose rows belong to a
    PARENT (a board's own columns) gives a different answer per parent, and without a scope
    every parent's rows arrive as empty lanes on every other parent's board.

    Two places enumerate those rows — the empty lanes in `run_model_query` and the
    order/fold rows the view-data route fetches beside them. They have to agree: a lane
    drawn by one and missed by the other is a header with no column. So both read the same
    `group_filter`, and both are checked here.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Company = get_model("Company")
        cls.alpha = await Company.create(name="Lane Scope Alpha")
        cls.beta = await Company.create(name="Lane Scope Beta")

    def _body(self, response):
        """The dict inside a FastJSONResponse."""
        import json

        return json.loads(bytes(response.body))

    async def _controller(self):
        from fullfinity.modules.core.routes.screen_data import ScreenDataController

        return ScreenDataController(request=None)

    def _lane_ids(self, rows):
        return {group["id"] for group in rows}

    async def _grouped(self, group_filter=None):
        return await run_model_query(
            "User",
            QueryPayload(
                group_fields=[{"field": "default_company"}],
                empty_groups=True,
                group_filter=group_filter,
                limit=0,
            ),
        )

    async def test_without_a_scope_every_group_row_is_a_lane(self):
        """The behaviour every existing board relies on, unchanged."""
        lanes = self._lane_ids(await self._grouped())
        self.assertIn(self.alpha.id, lanes)
        self.assertIn(self.beta.id, lanes, "an unscoped board draws a lane per group row")

    async def test_a_scope_keeps_only_its_own_lanes(self):
        """The one board's columns, not every board's."""
        lanes = self._lane_ids(await self._grouped(f"Q(id={self.alpha.id})"))
        self.assertIn(self.alpha.id, lanes)
        self.assertNotIn(
            self.beta.id,
            lanes,
            "a scoped board must not draw a lane belonging to another parent",
        )

    async def test_the_two_enumerations_agree(self):
        """Order/fold rows and empty lanes are the same set — no header without a column."""
        from fullfinity.modules.core.routes.screen_data import ViewDataPayload

        scope = f"Q(id={self.alpha.id})"
        query = QueryPayload(
            group_fields=[{"field": "default_company"}],
            empty_groups=True,
            group_filter=scope,
            limit=0,
        )
        body = self._body(
            await (await self._controller()).view_data(
                None, "User", ViewDataPayload(query=query, group_model="Company")
            )
        )

        meta_ids = {row["id"] for row in body["group_meta"]}
        self.assertIn(self.alpha.id, meta_ids)
        self.assertNotIn(
            self.beta.id,
            meta_ids,
            "the order/fold rows must be scoped exactly as the lanes are",
        )


class TestResequenceScope(TestCase):
    """Reordering one parent's rows must not renumber every other parent's.

    The endpoint renumbers the rows it is given 1..N. Handed EVERY row of the model — which
    is what it did — one board's column drag renumbered every board's columns into a single
    global sequence, interleaving them and destroying the order on boards nobody had opened.

    It hid because every model that had column reordering was a SHARED list (a CRM stage
    set), where "every row of the model" and "this parent's rows" are the same set. The first
    group model whose rows belong to a parent turned a working feature into silent corruption
    of unrelated data.

    Uses UiMenu because it is the core model with the right shape: a `sequence`, and a parent
    its rows belong to.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Menu = get_model("UiMenu")
        cls.left = (await Menu.create(name="Resequence Left"))[0]
        cls.right = (await Menu.create(name="Resequence Right"))[0]
        cls.mine = await Menu.create([
            {"name": "Mine A", "parent": cls.left.id, "sequence": 1},
            {"name": "Mine B", "parent": cls.left.id, "sequence": 2},
        ])
        cls.theirs = await Menu.create([
            {"name": "Theirs A", "parent": cls.right.id, "sequence": 1},
            {"name": "Theirs B", "parent": cls.right.id, "sequence": 2},
        ])

    async def _sequences(self, ids):
        Menu = get_model("UiMenu")
        return {
            row.id: row.sequence for row in await Menu.filter(id__in=list(ids)).all()
        }

    async def test_a_scoped_resequence_leaves_other_parents_alone(self):
        from fullfinity.engine.api.api import resequence_records

        untouched = [row.id for row in self.theirs]
        before = await self._sequences(untouched)

        scope = f"Q(parent__id={self.left.id})"
        moved = self.mine[1].id

        class _Request:
            async def json(self):
                return {
                    "dropped_column_id": moved,
                    "after_column_id": None,   # move it to the front
                    "scope_filter": scope,
                }

        await resequence_records(_Request(), "UiMenu")

        self.assertEqual(
            before,
            await self._sequences(untouched),
            "another parent's rows were renumbered by a reorder that had nothing to do "
            "with them",
        )

    async def test_the_scoped_rows_are_actually_reordered(self):
        """The guard must not pass by doing nothing at all."""
        from fullfinity.engine.api.api import resequence_records

        Menu = get_model("UiMenu")
        parent = (await Menu.create(name="Resequence Order"))[0]
        rows = await Menu.create([
            {"name": "First", "parent": parent.id, "sequence": 1},
            {"name": "Second", "parent": parent.id, "sequence": 2},
        ])
        scope = f"Q(parent__id={parent.id})"
        moved = rows[1].id

        class _Request:
            async def json(self):
                return {
                    "dropped_column_id": moved,
                    "after_column_id": None,
                    "scope_filter": scope,
                }

        await resequence_records(_Request(), "UiMenu")

        ordered = await Menu.filter(parent__id=parent.id).order_by("sequence ASC").all()
        self.assertEqual(
            [row.name for row in ordered],
            ["Second", "First"],
            "the row that was moved to the front is not at the front",
        )


class TestDefaultFormViewResolution(TestCase):
    """Opening a record by MODEL resolves the model's own form — deterministically.

    `get_action(model=…, record_id=…)` is how 44 call sites across the tree open a record
    they have just created or found. It looks up the model's Form view and, for years, took
    `.first()` off an unordered query — so on any model with two forms the winner was
    whatever the database returned. It surfaced as a board opened from Edit Board rendering
    the two-field QUICK-CREATE form: owner, company, colour, members and every tab absent,
    no error, nothing to explain it.

    `priority` decides it now — lowest wins, id breaks a tie — and a tie at the top is a
    build failure (`check_default_view_ties`), so this can never quietly pick again.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.contact = (await get_model("Contact").create(name="Default View Probe"))[0]

    async def test_a_record_opens_the_models_own_form(self):
        from fullfinity.engine.base import get_action

        action = await get_action(model="Contact", record_id=self.contact.id)
        forms = [v.get("identifier") for v in (action.get("views") or []) if v.get("type") == "Form"]
        # Contact ships two: the contact form and the narrower address form, which now
        # declares a higher priority precisely so this question has one answer.
        self.assertEqual(
            forms,
            ["contact_form_view"],
            f"a Contact must open the contact form, not {forms}",
        )

    async def test_the_lowest_priority_wins(self):
        """Directly, on views created for the purpose.

        The probes bracket every shipped form rather than sitting alongside one: `invoicing`
        ships a Currency form at the DEFAULT priority, so a probe declared at that same
        priority does not test priority at all — it ties, and the tie is broken by id, which
        the shipped view always wins. That made this pass with only core installed and fail
        with the whole tree, which is the wrong thing for a test to be sensitive to.
        """
        UiView = get_model("UiView")
        arch = [{"content": [{"type": "field", "name": "name"}]}]
        await UiView.create([
            {
                "name": "probe_secondary_form",
                "identifier": "probe_secondary_form",
                "type": "Form",
                "model": "Currency",
                "priority": 10,
                "arch": [{"type": "row", "content": [
                    {"type": "column", "span": 6, "content": [{"type": "field", "name": "name"}]}]}],
            },
            {
                "name": "probe_primary_form",
                "identifier": "probe_primary_form",
                "type": "Form",
                "model": "Currency",
                # Strictly below the shipped form's default, so "lowest wins" is what decides.
                "priority": 0,
                "arch": [{"type": "row", "content": [
                    {"type": "column", "span": 6, "content": [{"type": "field", "name": "name"}]}]}],
            },
        ])
        currency = await get_model("Currency").filter().first()

        from fullfinity.engine.base import get_action

        action = await get_action(model="Currency", record_id=currency.id)
        forms = [v.get("identifier") for v in (action.get("views") or []) if v.get("type") == "Form"]
        self.assertIn(
            "probe_primary_form",
            forms,
            f"the lowest priority must win regardless of creation order; got {forms}",
        )
        self.assertNotIn("probe_secondary_form", forms)

    async def test_an_unordered_query_agrees_with_the_rule(self):
        """The MODEL's default order is what makes every other call site agree.

        `get_action` spells the order out; `/api/load_view` — the one a relation combo's
        "Create & Edit" goes through, with no view identifier to name — does not, and took
        whatever `UiView._order_by` handed it. That default read `priority DESC`, the exact
        opposite of the rule, so Contact's "Create & Edit" opened `addresses_form_view`
        (priority 10, raised specifically to lose) instead of `contact_form_view`.

        So this asserts the plain unordered query, not a resolution helper: it is the shape
        every site that forgets to order by hand will get.
        """
        UiView = get_model("UiView")
        winner = (
            await UiView.filter(model="Contact", inherited_view__isnull=True, type="Form").first()
        )
        self.assertEqual(
            winner.identifier,
            "contact_form_view",
            "an unordered UiView query must return the lowest-priority form, not the highest; "
            f"got {winner.identifier}",
        )


class TestDefaultViewTieGate(TestCase):
    """The gate that keeps the resolution above answerable."""

    def test_the_shipped_tree_has_no_ties(self):
        from fullfinity.engine.list_container_gate import check_default_view_ties

        violations = check_default_view_ties(".")
        self.assertEqual(
            violations,
            [],
            "a model whose default Form view is a coin-flip:\n" + "\n".join(violations),
        )

    def test_a_tie_is_reported(self):
        """The guard must not pass by finding nothing."""
        import os
        import tempfile

        import yaml as _yaml
        from fullfinity.engine.list_container_gate import check_default_view_ties

        with tempfile.TemporaryDirectory() as root:
            views = os.path.join(root, "fullfinity", "modules", "probe", "views")
            os.makedirs(views)
            with open(os.path.join(views, "probe_views.yaml"), "w") as handle:
                _yaml.safe_dump(
                    [
                        {"data_type": "UiView", "identifier": "a_form", "type": "Form", "model": "Probe"},
                        {"data_type": "UiView", "identifier": "b_form", "type": "Form", "model": "Probe"},
                    ],
                    handle,
                )
            found = check_default_view_ties(root)
        self.assertEqual(len(found), 1, found)
        self.assertIn("Probe", found[0])
