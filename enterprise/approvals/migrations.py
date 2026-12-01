# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Approvals data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml)."""

from fullfinity.engine.context import get_model


async def snapshot_standing_approvals(env):
    """`data` id=1: give every standing approval the values it approved.

    A save now asks for approval again only when a field the approval was about changed,
    which it learns by comparing against `ApprovalRequest.approved_values`, stamped when the
    last level signs off. Approvals granted before that have no stamp, so the first edit of
    any of them would ask again. Before this change every save of an approved record that
    still matched its rule raised a new request — so a record whose latest request is an
    approval has not changed since in any way the rule cared about, and its current values
    ARE what was approved. Only the latest decision per record and rule is stamped; one with
    a stamp is left alone, so a second run is a no-op.
    """
    if "ApprovalRequest" not in env.model_registry:
        return
    Request = get_model("ApprovalRequest")
    latest = {}
    for request in await Request.filter(state__in=["Approved", "Rejected", "Cancelled"]).order_by("id ASC").all():
        latest[(request.model, request.record_id, request.rule_id)] = request
    for (model, record_id, rule_id), request in latest.items():
        if request.state != "Approved" or request.approved_values is not None or not rule_id:
            continue
        if model not in env.model_registry:
            continue
        record = await get_model(model).filter(id=record_id).include_archived().first()
        if record is None:
            continue
        await request.fetch_related("rule")
        await Request.update([request], approved_values=await request.rule.material_snapshot(record))
