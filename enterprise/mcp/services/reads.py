# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The read tools MCP adds on top of the assistant's own.

Discovery, filtered reads and single-record reads already exist in
`fullfinity.engine.assistant.tools` and are used from there unchanged — one tool surface,
so a fix to a filter or a field check benefits both the in-product assistant and every
external one.

Two things are needed here that the in-product assistant never needed:

`whoami`, because an external assistant arrives with no idea whose workspace it is in. It
knows neither the account it authenticated as nor which company that account acts for, and
both change every answer it will give. Left to guess, it guesses the group total.

`aggregate_records`, because without it "what did we bill last quarter" is answered by
reading rows and adding them up in the model's head — capped at fifty, so the answer is
confidently wrong on the fifty-first invoice. The database can do this correctly.
"""
from fullfinity.engine.assistant import tools as assistant_tools
from fullfinity.engine.base import *
from fullfinity.engine.api.api import _q_filter_from_str
from fullfinity.engine.Q import Avg, Count, DateTrunc, Max, Min, Q, Sum

# Buckets a date can be grouped into, written as `field:bucket` in `group_by`.
_DATE_BUCKETS = ("day", "week", "month", "quarter", "year")

_MEASURES = {"count": Count, "sum": Sum, "avg": Avg, "min": Min, "max": Max}

# Grouped output is a summary, and a summary with a thousand lines in it is a table nobody
# reads. Well past any real reporting shape, short of anything that fills a context window.
_MAX_GROUPS = 200


async def whoami() -> dict:
    """Who this connection is acting as, and what it is allowed to do.

    Everything below is a fact the assistant would otherwise assume. The company especially:
    on a group with several companies, an account acts for exactly one of them unless it has
    been given more, so "total revenue" means one company's revenue and there is nothing in
    a query result to say so.
    """
    from fullfinity.engine.utils import get_current_user_group_identifiers

    env = env_ctx.get()
    user = env.user

    Group = get_model("Group")
    identifiers = list(get_current_user_group_identifiers())
    groups = await Group.filter(Q(identifier__in=identifiers)).all() if identifiers else []

    Company = get_model("Company")
    company = await Company.filter(id=env.company_id).first() if env.company_id else None
    selected = await Company.filter(Q(id__in=list(env.active_company_ids))).all() \
        if env.active_company_ids else []

    return {
        "account": user.name if user else None,
        "is_service_account": bool(user and user.service_account),
        "access": sorted(group.name for group in groups),
        "acting_for_company": company.name if company else None,
        "companies_in_view": sorted(c.name for c in selected),
        "can": await _capability_summary(),
        # Said plainly because it is the single most useful correction an assistant can
        # apply to its own output, and it will not infer it.
        "note": t(
            "Every answer is scoped to what this account may see. A record it has no right "
            "to is absent rather than refused, so counts and totals are this account's view, "
            "not the whole database's."
        ),
    }


async def _capability_summary() -> dict:
    """Which of the four operations this account holds anywhere.

    `probe_access` is the engine's own "may I?" — model-level, keyed lookup, and the same
    decision the write itself will make. Short-circuits: one model granting an operation is
    the whole answer.

    Memoised for the request, because the cost is lopsided in exactly the wrong direction.
    An administrator holds all four and the loop exits almost at once; a key granted a single
    read holds none of the other three, so nothing short-circuits and every model in the
    workspace is probed — and it is asked on every tool call, to decide whether the call is
    even offered. The narrowest connections would have paid the most, per call.
    """
    from fullfinity.engine.middleware import get_request_ctx, set_request_ctx

    cached = get_request_ctx("mcp_capabilities")
    if cached is not None:
        return cached

    env = env_ctx.get()
    answer = {"read": False, "create": False, "update": False, "delete": False}
    for model_name in env.model_registry.keys():
        if all(answer.values()):
            break
        try:
            model_class = get_model(model_name)
        except (ORMError, ConfigurationError):
            continue
        if model_class._is_through_table:
            continue
        for operation in answer:
            if not answer[operation] and model_class.probe_access(operation):
                answer[operation] = True
    set_request_ctx("mcp_capabilities", answer)
    return answer


async def describe_model(model: str) -> dict:
    """A model's fields, plus whether this account may write them.

    The schema half is the assistant's own `get_model_schema`. What is added is permission:
    an assistant that cannot tell a readable model from a writable one discovers the
    difference by attempting a write and being refused, which reads to the person waiting
    as the system being broken rather than as the account being narrow.
    """
    schema = await assistant_tools.get_model_schema(model)
    model_class = get_model(model)
    schema["you_may"] = {
        operation: model_class.probe_access(operation)
        for operation in ("read", "create", "update", "delete")
    }
    return schema


def _parse_group_term(model: str, registry, term: str) -> tuple[str, object, str]:
    """One `group_by` entry → (alias, annotation-or-None, field path to group on).

    Accepts `field` and `field:bucket`. The bucket form is what makes "by month" possible;
    without it a date groups by the instant, which is one group per record.
    """
    field, _, bucket = term.partition(":")
    if field not in registry:
        raise UserError(t("{model} has no field “{field}”.", model=model, field=field))

    info = registry[field]
    if not info.get("store", True):
        raise UserError(t(
            "“{field}” is worked out per record, so the database cannot group by it.",
            field=field,
        ))

    if bucket:
        if bucket not in _DATE_BUCKETS:
            raise UserError(t(
                "“{bucket}” is not a period. Use one of: {options}.",
                bucket=bucket, options=", ".join(_DATE_BUCKETS),
            ))
        alias = f"{field}_{bucket}"
        return alias, DateTrunc(bucket, field), alias

    # A relation groups by its id — the label is resolved afterwards, in one query per
    # relation rather than one per group.
    if info.get("related_model"):
        return field, None, f"{field}__id"
    return field, None, field


async def _label_relations(model: str, registry, group_terms, rows) -> None:
    """Replace relation ids with the names a person would recognise, in place.

    One query per relation for the whole result — an id per row would be as many queries as
    there are groups, which is the shape this tool exists to avoid.
    """
    for term in group_terms:
        field = term.partition(":")[0]
        info = registry.get(field) or {}
        related_model = info.get("related_model")
        if not related_model:
            continue
        key = f"{field}__id"
        ids = {row.get(key) for row in rows if row.get(key) is not None}
        if not ids:
            continue
        related = await get_model(related_model).filter(Q(id__in=list(ids))).all()
        names = await serialize(related, fields=["display_name"])
        if isinstance(names, dict):
            names = [names]
        by_id = {entry["id"]: entry.get("display_name") for entry in names}
        for row in rows:
            row[field] = by_id.get(row.pop(key, None))


async def aggregate_records(model: str, group_by: list = None, measures: list = None,
                            filter: str = None, limit: int = 50) -> dict:
    """Counts and totals computed by the database, grouped however you ask.

    Runs as the requesting account like every other read: record rules narrow the rows
    before they are grouped, so a total is this account's total.
    """
    registry = assistant_tools._known_model(model)
    Model = get_model(model)

    group_terms = list(group_by or [])
    parsed = [_parse_group_term(model, registry, term) for term in group_terms]

    annotations = {}
    for alias, annotation, _ in parsed:
        if annotation is not None:
            annotations[alias] = annotation

    for measure in (measures or [{"operation": "count"}]):
        operation = (measure.get("operation") or "count").lower()
        if operation not in _MEASURES:
            raise UserError(t(
                "“{operation}” is not something that can be measured. Use one of: {options}.",
                operation=operation, options=", ".join(sorted(_MEASURES)),
            ))
        field = measure.get("field")
        if operation == "count" and not field:
            annotations["count"] = Count()
            continue
        if not field:
            raise UserError(t("Say which field to {operation}.", operation=operation))
        if field not in registry:
            raise UserError(t("{model} has no field “{field}”.", model=model, field=field))
        if not registry[field].get("store", True):
            raise UserError(t(
                "“{field}” is worked out per record, so the database cannot total it.",
                field=field,
            ))
        annotations[f"{operation}_{field}"] = _MEASURES[operation](field)

    try:
        query = _q_filter_from_str(filter)
    except Exception:
        raise UserError(t("That filter could not be read: {filter}", filter=filter))

    queryset = Model.filter(query) if query is not None else Model.filter()
    # Clearing the default ordering is not optional: an ORDER BY on a column that is not in
    # the GROUP BY is rejected by the database, and every model has a default order.
    queryset = queryset.order_by().annotate(**annotations)
    if parsed:
        queryset = queryset.group_by(*[path for _, _, path in parsed])

    rows = await queryset.limit(min(limit or 50, _MAX_GROUPS)).all()
    rows = [dict(row) for row in rows]
    await _label_relations(model, registry, group_terms, rows)

    result = {"model": model, "group_by": group_terms, "groups": len(rows), "rows": rows}
    notes = assistant_tools.choice_value_notes(model, query)
    if notes:
        result["notes"] = notes
    return result
