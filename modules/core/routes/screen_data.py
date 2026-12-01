# SPDX-License-Identifier: Apache-2.0
"""One request per SCREEN, instead of one request per question the screen has.

A dashboard asked the server for each of its widgets separately, and a board asked
separately for its rows, its column order, its activity markers and its stat cards. Every
one of those is independent — which made them fire together once the sequencing was fixed —
but firing together is not free: each still pays a full round trip, and on a real connection
the round trip is the entire cost. The reference dashboard's widget queries take about 9ms
each and were carried by requests costing about 330ms each, thirty-three times over.

So these endpoints let a screen state everything it needs once. Inside, the questions run
one after another on the request's own connection (a connection answers one query at a
time), which is exactly what makes this a win: ~9ms of work repeated is nothing next to
~330ms of latency repeated.

**Batching moves no decision to the client.** Every sub-query goes through the same
`run_model_query` the single-query endpoint uses, so record rules, field-level gating and
company isolation are applied per query, by the same code, as if each had arrived on its
own. What changes is how many requests carry them.
"""

import logging
from typing import Any, Dict, List, Optional

from fastapi import Request
from pydantic import BaseModel

from fullfinity.engine.api.api import QueryPayload, run_model_query
from fullfinity.engine.api.responses import FastJSONResponse
from fullfinity.engine.base import *
from fullfinity.engine.tree import rollup_groups

logger = logging.getLogger(__name__)

ROUTER_PREFIX = "/api"

# A screen that asks for an unbounded number of sub-queries would turn one request into an
# unbounded amount of work. A dashboard is a screen someone laid out by hand; this is far
# above any real one (the reference dashboard has 33) and well below a denial of service.
_MAX_WIDGETS = 100


class WidgetQuery(BaseModel):
    """One dashboard widget's question.

    `key` is the caller's own handle for the widget — echoed back so a client can match
    answers to widgets without depending on ordering. Everything else is the query the
    widget used to send on its own, unchanged.
    """

    key: str
    model: str
    filter: Optional[str] = None
    fields: Optional[List[str]] = None
    group_fields: Optional[List[Dict[str, Any]]] = []
    measure: Optional[str] = None
    mode: Optional[str] = None
    page: Optional[int] = 1
    limit: Optional[int] = None
    # Roll the grouped values up the group field's tree (a relation to a model with
    # `_parent_field`) and answer nested {name, value, children} — what a treemap or
    # sunburst draws. See engine/tree.rollup_groups.
    hierarchy: Optional[bool] = False
    counter: Optional[bool] = False
    order_by: Optional[List[str]] = []


class DashboardValuesPayload(BaseModel):
    widgets: List[WidgetQuery]


class ViewDataPayload(BaseModel):
    """Everything one List/Kanban screen needs, in the shape its rows query already had.

    The extras are opt-in flags rather than always-on: a List with no activity column must
    not pay for activity markers, and a board with no stats banner must not pay for stats.
    """

    # --- the rows themselves (the existing query payload, verbatim) ---
    query: QueryPayload
    # --- the extras that used to be separate requests ---
    group_model: Optional[str] = None  # the group field's related model → column order/fold
    activities: Optional[bool] = False  # per-record activity markers
    stats: Optional[List[Dict[str, Any]]] = None  # the stats banner's cards


class ScreenDataController(Controller):
    _name = "screen_data"

    @route("/api/dashboard/values", methods=["POST"], auth="internal")
    async def dashboard_values(self, request: Request, payload: DashboardValuesPayload):
        """Every dashboard widget's value, in one request.

        Answers `{key: result}` — or `{key: {"error": …}}` for a widget that failed, because
        one widget the user cannot read must not blank the whole dashboard. That is the same
        outcome separate requests had (one card errored, the rest drew); keeping it is what
        makes batching invisible rather than a behaviour change.
        """
        env = env_ctx.get()
        results: Dict[str, Any] = {}
        for index, widget in enumerate(payload.widgets[:_MAX_WIDGETS]):
            # Per-widget isolation, and it is not optional: these now share ONE transaction,
            # so a widget whose query fails in the database would abort it and take every
            # widget after it down too — turning one broken card into a blank dashboard.
            # Separate requests had a transaction each; the savepoint buys that back.
            await env.conn.execute("SAVEPOINT dashboard_widget")
            try:
                if widget.hierarchy and widget.group_fields:
                    results[widget.key] = await rollup_groups(
                        widget.model,
                        widget.group_fields[0].get("field"),
                        filter_str=widget.filter or None,
                        mode=widget.mode,
                        measure=widget.measure,
                    )
                    await env.conn.execute("RELEASE SAVEPOINT dashboard_widget")
                    continue
                answer = await run_model_query(
                    widget.model,
                    QueryPayload(
                        filter_str=widget.filter or None,
                        fields=widget.fields,
                        group_fields=widget.group_fields or [],
                        measure=widget.measure,
                        mode=widget.mode,
                        page=widget.page or 1,
                        limit=widget.limit,
                        counter=bool(widget.counter),
                        order_by=widget.order_by or [],
                    ),
                )
                results[widget.key] = answer
                await env.conn.execute("RELEASE SAVEPOINT dashboard_widget")
            except Exception as error:  # noqa: BLE001 — one card must never blank the rest
                # Deliberately broad: a widget can fail for as many reasons as a filter can
                # be wrong (a model this user cannot read, a field since renamed, a stale
                # saved layout). Enumerating them would mean a new failure mode blanks the
                # board; naming the failed card and moving on never does.
                await env.conn.execute("ROLLBACK TO SAVEPOINT dashboard_widget")
                await env.conn.execute("RELEASE SAVEPOINT dashboard_widget")
                logger.warning(
                    "dashboard widget %s (%s) could not be answered: %s",
                    widget.key,
                    widget.model,
                    error,
                )
                results[widget.key] = {"error": str(error)}
        dropped = max(0, len(payload.widgets) - _MAX_WIDGETS)
        body: Dict[str, Any] = {"values": results}
        if dropped:
            # Never truncate in silence — a board that quietly stopped at 100 widgets would
            # read as "those cards have no data".
            body["dropped"] = dropped
        return FastJSONResponse(body)

    @route("/api/view-data/{model}", methods=["POST"], auth="internal")
    async def view_data(self, request: Request, model: str, payload: ViewDataPayload):
        """A List/Kanban screen's rows AND everything drawn beside them, in one request.

        `rows` is exactly what `/api/query/{model}` returns for the same payload, so a
        caller merges it into the cache it already keeps for that query. The rest is what
        used to be three more requests: the group model's rows (column order + fold), the
        activity markers, and the stats banner.

        **The decorations degrade; the rows do not.** Each extra runs under its own
        savepoint, so a failure in one returns that section empty and the screen still
        draws its records. Batching otherwise makes failure worse than it was: on separate
        requests a broken activity column killed the activity column, whereas one shared
        transaction lets it abort the rows too and blank the whole board. (Exactly that
        happened against a database missing a column the code expected — one failing
        section 500'd the entire board.) A failure in the ROWS still raises: there is no
        screen to degrade to.
        """
        get_model(model)  # validate the model name before anything is run against it
        body: Dict[str, Any] = {"rows": await run_model_query(model, payload.query)}

        if payload.group_model:
            # Column order and fold state. Its own query rather than a join: the group model
            # is configuration, so this is the same answer for every board grouped on it.
            get_model(payload.group_model)
            # `group_filter` scopes the lanes to what is being viewed — a board's own
            # columns rather than every board's. It rides on the rows query because the two
            # enumerations of the group model (order/fold here, empty lanes in
            # `run_model_query`) have to agree; a lane drawn by one and missed by the other
            # is a column with no header or a header with no column.
            body["group_meta"] = await self._section(
                "group_meta",
                run_model_query(
                    payload.group_model,
                    QueryPayload(
                        page=None,
                        limit=None,
                        counter=False,
                        filter_str=payload.query.group_filter,
                    ),
                ),
                default=[],
            )

        if payload.activities:
            # Via the activity endpoint's own controller, not a plain query: an activity
            # holds its placement as model + record (not a foreign key), so no record rule
            # on Activity can reach the record it belongs to. That scoping lives there and
            # must not be re-implemented here.
            from fullfinity.modules.core.routes.activity_stream import (
                ActivityStreamController,
                ModelActivitiesPayload,
            )

            activities = await self._section(
                "activities",
                ActivityStreamController(request=request).get_model_activities(
                    request, ModelActivitiesPayload(model=model)
                ),
                default={},
            )
            body["activities"] = (activities or {}).get("data", [])

        if payload.stats:
            stats_query = payload.query.model_copy(
                update={
                    "stats": payload.stats,
                    # A stats request wants the aggregates, never the rows — the same
                    # shortcut the query route takes for a stats-only call.
                    "group_fields": [],
                    "group_aggregates": None,
                    "footer_aggregates": None,
                    "measure": None,
                    "limit": 0,
                }
            )
            stats_result = await self._section(
                "stats", run_model_query(model, stats_query), default={}
            )
            body["stats"] = (stats_result or {}).get("stats", [])

        return FastJSONResponse(body)

    async def _section(self, name: str, coro, default):
        """Run one decoration of a screen under its own savepoint.

        A screen's extras share the request's single transaction, so without this a failure
        in any one of them aborts that transaction and takes the RECORDS down with it — the
        batch turning a broken column into a blank screen. The savepoint buys back the
        isolation separate requests used to have for free.
        """
        env = env_ctx.get()
        await env.conn.execute(f"SAVEPOINT screen_{name}")
        try:
            result = await coro
            await env.conn.execute(f"RELEASE SAVEPOINT screen_{name}")
            return result
        except Exception as error:  # noqa: BLE001 — a decoration must never blank the screen
            await env.conn.execute(f"ROLLBACK TO SAVEPOINT screen_{name}")
            await env.conn.execute(f"RELEASE SAVEPOINT screen_{name}")
            logger.warning("view-data section '%s' could not be answered: %s", name, error)
            return default
