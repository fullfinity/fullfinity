# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Builder API routes for report template editing.

The routes are here; the work is in `engine.builder.reports`. What the editor DOES — turning a
visual edit into template markup against the report layer's own vocabulary — knows nothing about
any particular app, so it belongs beside the report engine. What belongs here is the surface: the
endpoints, who may call them, and this module's identity as the thing that is licensed.
"""

from fastapi import HTTPException, Depends
from typing import Dict, Any, List, Optional
import logging
import re

from fullfinity.engine.base import *
from fullfinity.engine.builder.reports import (
    _block_html,
    _conflict_msg,
    _field_display_expr,
    _field_html,
    _load_report_action,
    _overlay_content,
    _overlay_version,
    _report_overlay,
    _serialize_ops,
    _table_line_models,
)
from fullfinity.engine.exceptions import FullfinityError

from ._authorization import assert_builder_admin

logger = logging.getLogger(__name__)

ROUTER_PREFIX = "/api/builder"


@router.post("/api/builder/report/edit-render", dependencies=[Depends(requires_internal)])
async def report_edit_render(request_body: Dict[str, Any]):
    """Render a report for the WYSIWYG editor: the real base + global extensions + the UNSAVED
    overlay (pending `operations`), on a sample record, returning the HTML plus the base's
    anchor→source map so the browser can map a clicked element to an inheritance operation."""
    assert_builder_admin()
    from fullfinity.engine.reports import generate_pdf_bytes
    from fullfinity.engine.template_compiler import extract_anchor_map

    action = await _load_report_action(request_body.get("report_action_id"))
    model_name = action.model.name if action.model else None
    if not model_name:
        raise HTTPException(status_code=400, detail="This report is not bound to a model")

    record_id = request_body.get("record_id")
    if not record_id:
        first = await get_model(model_name).filter().first()
        if not first:
            raise HTTPException(status_code=400, detail=f"No {model_name} record to preview on")
        record_id = first.id

    ops_text = _serialize_ops(action.template.content or "", request_body.get("ops", []), model_name, editor=True)
    overlay = _overlay_content(action.template.identifier, ops_text)
    try:
        content, _filename, _media = await generate_pdf_bytes(
            action.id, model=model_name, instance_ids=[int(record_id)], extra_overlay=overlay, force_html=True
        )
    except FullfinityError:
        raise
    except Exception as e:
        logger.exception("Report edit-render failed")
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "html": content.decode("utf-8"),
        "anchor_map": extract_anchor_map(action.template.content or ""),
        "table_models": _table_line_models(action.template.content or "", model_name),
        "record_id": record_id,
        "model": model_name,
        "base_identifier": action.template.identifier,
        "report_name": action.name,
    }


@router.post("/api/builder/report/render-fragment", dependencies=[Depends(requires_internal)])
async def report_render_fragment(request_body: Dict[str, Any]):
    """Render ONE new element (a single add_field/add_block op) against the sample record, so the
    editor drops just that fragment into the live preview instead of re-rendering the whole document
    — the fast-add path (mirrors the website builder's single-section render_fragment). The record
    fetch is scoped to just this element's fields, so it's cheap. Returns {html} for the element."""
    assert_builder_admin()
    from fullfinity.engine.reports import generate_pdf_bytes

    action = await _load_report_action(request_body.get("report_action_id"))
    model_name = action.model.name if action.model else None
    if not model_name:
        raise HTTPException(status_code=400, detail="This report is not bound to a model")

    record_id = request_body.get("record_id")
    if not record_id:
        first = await get_model(model_name).filter().first()
        if not first:
            raise HTTPException(status_code=400, detail=f"No {model_name} record to preview on")
        record_id = first.id

    op = request_body.get("op") or {}
    kind = op.get("kind")
    if kind == "add_field":
        fragment = _field_html(op, model_name)
    elif kind == "add_block":
        fragment = _block_html(op)
    else:
        raise HTTPException(status_code=400, detail=f"Cannot fragment-render a {kind!r} op")

    try:
        content, _filename, _media = await generate_pdf_bytes(
            action.id, model=model_name, instance_ids=[int(record_id)], force_html=True, fragment_html=fragment,
        )
    except FullfinityError:
        raise
    except Exception as e:
        logger.exception("Report fragment render failed")
        raise HTTPException(status_code=400, detail=str(e))

    return {"html": content.decode("utf-8"), "record_id": record_id}


@router.post("/api/builder/report/field-values", dependencies=[Depends(requires_internal)])
async def report_field_values(request_body: Dict[str, Any]):
    """The report model's scalar + to-one fields, FORMATTED against the sample record, computed once
    at editor open. With this map the editor drops a field with its real value entirely client-side
    (no per-add server round-trip) — you pay for the data once, not on every click. To-many (list)
    fields are per-row, not a flat value, so they're omitted; those use the fragment/full path."""
    assert_builder_admin()
    from fullfinity.engine.reports import generate_pdf_bytes

    action = await _load_report_action(request_body.get("report_action_id"))
    model_name = action.model.name if action.model else None
    if not model_name:
        raise HTTPException(status_code=400, detail="This report is not bound to a model")

    record_id = request_body.get("record_id")
    if not record_id:
        first = await get_model(model_name).filter().first()
        if not first:
            raise HTTPException(status_code=400, detail=f"No {model_name} record to preview on")
        record_id = first.id

    Model = get_model(model_name)
    paths, exprs = [], []
    for fname, field in Model._fields.items():
        if isinstance(field, (ManyToMany, OneToMany)):
            continue  # a list relation is a table, not a single value
        paths.append(fname)
        exprs.append("{{ " + _field_display_expr(model_name, fname) + " }}")
    # Render every field in one pass, separated by an ASCII unit-separator that can't occur in data.
    fragment = "\x1f".join(exprs)
    try:
        content, _filename, _media = await generate_pdf_bytes(
            action.id, model=model_name, instance_ids=[int(record_id)], force_html=True, fragment_html=fragment,
        )
    except FullfinityError:
        raise
    except Exception as e:
        logger.exception("Report field-values render failed")
        raise HTTPException(status_code=400, detail=str(e))

    rendered = content.decode("utf-8").split("\x1f")
    values = dict(zip(paths, rendered)) if len(rendered) == len(paths) else {}
    return {"values": values, "record_id": record_id}


@router.get("/api/builder/report/overlay", dependencies=[Depends(requires_internal)])
async def report_get_overlay(report_action_id: int):
    """Return the base report's single (global) saved customization ops (empty if none), so the
    editor can faithfully resume editing."""
    assert_builder_admin()
    action = await _load_report_action(report_action_id)
    overlay = await _report_overlay(action.template)
    return {
        "ops": (overlay.builder_ops if overlay else None) or [],
        "has_overlay": overlay is not None,
        "version": _overlay_version(overlay),
    }


@router.post("/api/builder/report/save-overlay", dependencies=[Depends(requires_internal)])
async def report_save_overlay(request_body: Dict[str, Any]):
    """Create/update (or clear) the base report's single (global) overlay from the editor's structured ops.
    The model's _validate_template_extension (R5/R6) runs on save; a bad anchor raises UserError."""
    assert_builder_admin()
    action = await _load_report_action(request_body.get("report_action_id"))
    ops = request_body.get("ops", [])
    existing = await _report_overlay(action.template)

    # Optimistic concurrency: the editor sends the overlay version it loaded. If it no longer
    # matches (someone else saved, or created the first overlay while this editor started from
    # none), reject rather than silently clobbering their edits — the user reloads and reapplies.
    if (request_body.get("base_version") or None) != (_overlay_version(existing) or None):
        raise UserError(_conflict_msg())

    # Never persist a half-configured block — its placeholder ("Pick a field →") would print.
    incomplete = [
        o for o in ops
        if (o.get("kind") == "add_field" and not (o.get("path") or "").strip())
        or (o.get("kind") == "add_table" and not ((o.get("relation") or "").strip() and o.get("columns")))
        or (o.get("kind") == "add_block" and o.get("block") in ("qr", "barcode") and not (o.get("path") or "").strip())
    ]
    if incomplete:
        raise UserError(t_plural(
            "{count} block isn't set up yet — choose a field/list for it or remove it before saving.",
            "{count} blocks aren't set up yet — choose a field/list for them or remove them before saving.",
            count=len(incomplete),
        ))

    # The overlay is a GLOBAL ReportTemplate the builder writes on the user's behalf, so the
    # customization applies to every company — customizations are never per-company. The
    # authorization is the builder license + internal auth, not raw ReportTemplate create ACL, so
    # the write runs elevated (the R5/R6 anchor validation still runs — it's model logic, not ACL).
    if not ops:
        # No customizations left → drop the overlay so the report reverts to standard.
        if existing:
            with elevate():
                await existing.delete()
        return {"success": True, "overlay_id": None}

    model_name = action.model.name if action.model else None
    content = _overlay_content(action.template.identifier, _serialize_ops(action.template.content or "", ops, model_name))
    with elevate():
        if existing:
            await existing.update(content=content, builder_ops=ops)
            overlay_id = existing.id
        else:
            try:
                overlay_id = (
                    await get_model("ReportTemplate").create(
                        identifier=f"report_overlay_{action.template.identifier}",
                        name=f"{action.template.name} (Customized)",
                        content=content,
                        builder_ops=ops,
                        template_type="Report",
                        inherited_template=action.template.id,
                        module="builder",
                    )
                )[0].id
            except Exception:
                # A concurrent first-save just created the overlay (the identifier is unique), so
                # this insert lost the race — surface it as a conflict, not a raw DB error.
                if await _report_overlay(action.template):
                    raise UserError(_conflict_msg())
                raise
    fresh = await get_model("ReportTemplate").filter(id=overlay_id).first()
    return {"success": True, "overlay_id": overlay_id, "version": _overlay_version(fresh)}


@router.post("/api/builder/report/reset-overlay", dependencies=[Depends(requires_internal)])
async def report_reset_overlay(request_body: Dict[str, Any]):
    """Delete the base report's single (global) overlay — the report reverts to the shipped standard."""
    assert_builder_admin()
    action = await _load_report_action(request_body.get("report_action_id"))
    overlay = await _report_overlay(action.template)
    if overlay:
        with elevate():
            await overlay.delete()
    return {"success": True}


@router.get("/api/builder/reports", dependencies=[Depends(requires_internal)])
async def list_reports(model: str = None):
    """Report actions to open in the Report Builder — the landing page when no report is chosen.
    Overlay children (customizations) are excluded; those are edits OF a report, not reports."""
    assert_builder_admin()
    ReportAction = get_model("ReportAction")
    q = ReportAction.filter(model__name__eq=model) if model else ReportAction.filter()
    actions = await q.prefetch_related("model").all()
    reports = [
        {"id": a.id, "name": a.name, "model": a.model.name if a.model else None}
        for a in actions
        # a model-bound report can be edited in place — but a transient model has
        # no persisted records to report on, so its reports aren't buildable here
        if a.model and not a.model.is_transient
    ]
    reports.sort(key=lambda r: ((r["model"] or ""), r["name"] or ""))
    return {"reports": reports}


# A blank, layout-compatible starter for a brand-new report: anchored so fields/blocks can be
# dragged onto it immediately. The user builds the body up by dropping fields.
_BLANK_STARTER = (
    '<div data-anchor="body">'
    '<h1 data-anchor="title">{title}</h1>'
    '<div data-anchor="content"><p data-anchor="intro">Drag fields and blocks here to build this report.</p></div>'
    '</div>'
)


@router.post("/api/builder/report/new", dependencies=[Depends(requires_internal)])
async def create_new_report(request_body: Dict[str, Any]):
    """Create a new blank report bound to a model, and return its ReportAction id so the editor can
    open on it. Everything after this is the same drag-drop editing as any other report."""
    assert_builder_admin()
    import html as _html
    import uuid

    model_name = request_body.get("model")
    name = (request_body.get("name") or "New Report").strip() or "New Report"
    if not model_name:
        raise HTTPException(status_code=400, detail="model is required")

    ModelRegistry = get_model("ModelRegistry")
    mr = await ModelRegistry.filter(name=model_name).first()
    if not mr:
        raise HTTPException(status_code=404, detail=f"Unknown model {model_name}")

    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "report"
    ident = f"{slug}_{uuid.uuid4().hex[:6]}"
    content = _BLANK_STARTER.format(title=_html.escape(name))

    ReportTemplate = get_model("ReportTemplate")
    ReportAction = get_model("ReportAction")
    paper = await get_model("PaperFormat").filter().first()
    # Builder-authored template + action; write elevated (gated by builder license + internal auth).
    with elevate():
        tpl = (await ReportTemplate.create(
            identifier=ident, name=name, content=content, template_type="Report", module="builder",
        ))[0]
        action = (await ReportAction.create(
            name=name, identifier=f"{ident}_action", template=tpl.id, model=mr.id,
            paper_format=paper.id if paper else None, report_type="PDF", module="builder",
        ))[0]
    return {"id": action.id, "name": name}
