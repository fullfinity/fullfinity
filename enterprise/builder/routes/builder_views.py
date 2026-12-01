# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Builder API routes for view editing.
"""

from fastapi import HTTPException, Depends
from typing import Dict, Any
from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_model_info
from fullfinity.engine.action_builder import (
    resolve_inheritance, apply_operations, BUILDER_OVERLAY_MODULE, BUILDER_OVERLAY_SUFFIX,
)
from fullfinity.engine.view_defaults import derived_button_label
from fullfinity.engine.context import env_ctx
import copy
import logging

from ._authorization import assert_builder_admin


logger = logging.getLogger(__name__)

ROUTER_PREFIX = "/api/builder"


@router.get("/api/builder/models", dependencies=[Depends(requires_internal)])
async def get_available_models():
    """
    Get list of models available for view creation.
    Returns model names with their display names.
    Excludes transient models and through tables.
    """
    assert_builder_admin()
    env = env_ctx.get()
    ModelRegistry = get_model("ModelRegistry")

    models = await ModelRegistry.filter().all()

    result = []
    for model in models:
        model_info = get_model_info(model.name)

        # Skip transient models and through tables - they shouldn't have views
        if model_info:
            if model_info.get("_transient", False):
                continue
            if model_info.get("_is_through_table", False):
                continue

        display_name = model.name  # Default to model name
        if model_info:
            display_name = model_info.get("_verbose_name") or model.name
        result.append(
            {
                "id": model.id,
                "name": model.name,
                "display_name": display_name,
            }
        )

    return {"models": sorted(result, key=lambda x: x["display_name"] or x["name"])}


@router.get("/api/builder/views/{model_name}", dependencies=[Depends(requires_internal)])
async def get_model_views(model_name: str):
    """
    Get all views for a model (both base and inherited).
    """
    assert_builder_admin()
    env = env_ctx.get()
    UiView = get_model("UiView")

    views = await UiView.filter(model=model_name).prefetch_related("inherited_view").all()

    result = []
    for view in views:
        result.append(
            {
                "id": view.id,
                "identifier": view.identifier,
                "name": view.name,
                "type": view.type,
                "inherited_view": view.inherited_view.identifier if view.inherited_view else None,
                # Builder-created views leave `module` NULL; module-defined system
                # views always have `module` set during module load.
                "is_builder_view": not view.module,
            }
        )

    return {"model": model_name, "views": result}


@router.get("/api/builder/view/{view_id}", dependencies=[Depends(requires_internal)])
async def get_view_details(view_id: int):
    """
    Get view details including both raw and resolved arch.
    For inherited views, returns the fully merged view for display.
    """
    assert_builder_admin()
    env = env_ctx.get()
    UiView = get_model("UiView")

    view = await UiView.filter(id=view_id).prefetch_related("inherited_view", "child_views").first()

    if not view:
        raise HTTPException(status_code=404, detail=t("That view no longer exists."))

    # Get the raw arch (for editing operations)
    raw_arch = copy.deepcopy(view.arch)

    # Resolved arch for the editor's base surface. If this view already has a builder overlay,
    # compose everything UP TO (but not including) that overlay — base + shipped module
    # extensions, minus the builder's own customization. The editor loads the overlay's
    # operations separately (GET /view/overlay) and re-applies them on top, so returning the
    # overlay-free base is what makes the loaded ops reproduce the current state instead of
    # double-applying. Views without an overlay resolve fully (nothing to exclude).
    overlay = await _view_overlay(view)
    resolved_view = await resolve_inheritance(view, skip_view=overlay) if overlay else await resolve_inheritance(view)
    resolved_arch = resolved_view.arch

    # Get inheritance chain
    inheritance_chain = []
    if view.inherited_view:
        current = view.inherited_view
        while current:
            await current.fetch_related("inherited_view")
            inheritance_chain.append(
                {
                    "id": current.id,
                    "identifier": current.identifier,
                    "name": current.name,
                }
            )
            current = current.inherited_view
        inheritance_chain.reverse()  # Root first

    return {
        "id": view.id,
        "identifier": view.identifier,
        "name": view.name,
        "type": view.type,
        "model": view.model,
        "raw_arch": raw_arch,
        "resolved_arch": resolved_arch,
        "inherited_view": view.inherited_view.identifier if view.inherited_view else None,
        "inheritance_chain": inheritance_chain,
        # Builder-created views leave `module` NULL (see get_model_views).
        "is_builder_view": not view.module,
        # The label each button shows when its arch names none. The arch above is
        # deliberately left unstamped (the editor saves what it loads, and a stamped
        # label would be written back as a redundant `label:`), so the preview reads the
        # derived label from here — the server's one rule, not a JS copy of it.
        # Labels come from the FULL composition (overlay included): a button the saved
        # customization added is in the overlay, not in `resolved_arch` above.
        "button_labels": _derived_button_labels(
            (await resolve_inheritance(view)).arch if overlay else resolved_arch
        ),
    }


def _derived_button_labels(arch) -> Dict[str, str]:
    """`{method: label}` for every unlabelled button in `arch`, via the live form's rule."""
    labels: Dict[str, str] = {}

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        label = derived_button_label(node)
        if label:
            labels[node["properties"]["method"]] = label
        for value in node.values():
            if isinstance(value, (list, dict)):
                walk(value)

    walk(arch)
    return labels


# Views the Builder owns: ones it created (no module) and ones it generated for a custom
# model (`module="custom"`). Everything else ships with a module and is customised through an
# overlay, never deleted.
BUILDER_OWNED_VIEW_MODULES = (None, "", "custom")


async def assert_view_deletable(view):
    """The one rule for deleting a view from the Builder (both delete routes use it)."""
    if view.module not in BUILDER_OWNED_VIEW_MODULES:
        raise HTTPException(
            status_code=403,
            detail=t("This view comes with an app, so it can't be deleted. Customize it instead."),
        )
    children = await get_model("UiView").filter(inherited_view=view.id).include_archived().count()
    if children:
        raise HTTPException(status_code=400, detail=t_plural(
            "This view can't be deleted: {count} other view builds on it.",
            "This view can't be deleted: {count} other views build on it.",
            count=children,
        ))


def generate_identifier(name: str, model: str, view_type: str) -> str:
    """
    Generate a valid identifier from the view name.
    Converts to lowercase, replaces spaces with underscores, removes invalid chars.
    """
    import re

    # Convert to lowercase and replace spaces with underscores
    identifier = name.lower().replace(" ", "_")
    # Remove any characters that aren't alphanumeric or underscore
    identifier = re.sub(r"[^a-z0-9_]", "", identifier)
    # Ensure it doesn't start with a number
    if identifier and identifier[0].isdigit():
        identifier = f"view_{identifier}"
    # Add model and type suffix for uniqueness
    if not identifier:
        identifier = f"{model.lower()}_{view_type.lower()}_view"
    return identifier


def validate_view_name(name: str) -> bool:
    """
    Validate that view name contains only allowed characters.
    Allowed: letters, numbers, spaces, underscores.
    """
    import re

    return bool(re.match(r"^[a-zA-Z0-9_ ]+$", name))


# ---------------------------------------------------------------------------------------------
# The single builder overlay (mirrors the Report Builder's one-overlay model).
#
# Customizing a base view produces exactly ONE inherited view — the "overlay" — keyed by
# (inherited_view = base, module = "builder"). Every editing session finds-and-updates that same
# overlay instead of creating a new inherited view each save (which proliferated N overlays per
# base and made customizations un-reeditable). The overlay is GLOBAL — customizations are not
# per-company; per-company nuance is expressed as `visible: Q(company=…)` INSIDE the one overlay,
# so there is nothing to manage across companies. Empty operations → the overlay is deleted and
# the view reverts to shipped standard. An optimistic-concurrency token (updated_date) guards
# against two editors clobbering each other.
# ---------------------------------------------------------------------------------------------
OVERLAY_MODULE = BUILDER_OVERLAY_MODULE


def _overlay_version(overlay):
    """An optimistic-concurrency token that moves whenever the overlay is saved."""
    if not overlay or not overlay.updated_date:
        return None
    v = overlay.updated_date
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


async def _view_overlay(base_view):
    """The single builder overlay for a base view, or None."""
    UiView = get_model("UiView")
    # Module AND the identifier suffix: the Builder app ships `builder`-module extensions of
    # other views, which are not the user's customization and must never be overwritten.
    return await UiView.filter(
        inherited_view=base_view, module=OVERLAY_MODULE, identifier__endswith=BUILDER_OVERLAY_SUFFIX
    ).first()


@router.get("/api/builder/view/overlay", dependencies=[Depends(requires_internal)])
async def get_view_overlay(base_view_id: int):
    """Return the base view's single builder overlay operations (empty if none) + a version token,
    so the editor reloads and continues the SAME customization instead of starting blank."""
    assert_builder_admin()
    UiView = get_model("UiView")
    base = await UiView.filter(id=base_view_id).first()
    if not base:
        raise HTTPException(status_code=404, detail=t("That view no longer exists."))

    overlay = await _view_overlay(base)
    ops = []
    if overlay and isinstance(overlay.arch, dict):
        ops = overlay.arch.get("operations", []) or []

    return {
        "ops": ops,
        "has_overlay": overlay is not None,
        "overlay_id": overlay.id if overlay else None,
        "version": _overlay_version(overlay),
    }


@router.post("/api/builder/view/compose", dependencies=[Depends(requires_internal)])
async def compose_view_preview(request_body: Dict[str, Any]):
    """The base view composed with an UNSAVED customization — what the editor draws.

    The server's own composition (everything shipped, then these operations, applied by
    the same routine `resolve_inheritance` uses), so the preview cannot disagree with what
    the saved customization will render as. Operations that do not apply are reported by
    index, so the editor can mark those changes instead of silently not showing them.
    """
    assert_builder_admin()
    base = await get_model("UiView").filter(id=request_body.get("base_view_id")).first()
    if not base:
        raise HTTPException(status_code=404, detail=t("That view no longer exists."))
    overlay = await _view_overlay(base)
    # Everything shipped (and every other customization), without the saved overlay these
    # operations replace; they apply last, as the overlay composes last.
    composed = await resolve_inheritance(base, skip_view=overlay) if overlay else await resolve_inheritance(base)
    arch = copy.deepcopy(composed.arch)
    failures = apply_operations(arch, request_body.get("operations") or [])
    return {
        "arch": arch,
        "failures": [{"index": index, "message": message} for index, message in failures],
    }


@router.post("/api/builder/view/save-overlay", dependencies=[Depends(requires_internal)])
async def save_view_overlay(request_body: Dict[str, Any]):
    """Create/update (or clear) the base view's single builder overlay from the editor's operations.

    Find-or-create/update keyed on (base view, module='builder') — never a new view per session.
    Empty `operations` drops the overlay (revert to standard). `base_version` is the version the
    editor loaded; a mismatch means someone else saved first → 409, reload and reapply.
    """
    assert_builder_admin()
    UiView = get_model("UiView")
    base_view_id = request_body.get("base_view_id")
    operations = request_body.get("operations") or []

    base = await UiView.filter(id=base_view_id).first()
    if not base:
        raise HTTPException(status_code=404, detail=t("That view no longer exists."))

    # Serialize saves of one view's customization: lock the base row for the rest of this
    # transaction, so a second concurrent save waits here and then sees the first one's
    # version (and gets the 409) instead of both passing the check and the last one winning.
    env = env_ctx.get()
    view_table = (await get_model("ModelRegistry").filter(model="UiView").first()).table_name
    await env.conn.execute(f'SELECT id FROM "{view_table}" WHERE id = $1 FOR UPDATE', base.id)

    existing = await _view_overlay(base)

    if (request_body.get("base_version") or None) != (_overlay_version(existing) or None):
        raise HTTPException(
            status_code=409,
            detail=t("This customization was changed elsewhere. Reload the Builder and reapply your changes."),
        )

    # No operations left → drop the overlay so the view reverts to the shipped standard.
    if not operations:
        if existing:
            await existing.delete()
        return {"success": True, "overlay_id": None, "version": None}

    arch = {"operations": operations}

    if existing:
        await existing.update(arch=arch)
        overlay_id = existing.id
    else:
        created = await UiView.create(
            name=f"{base.name} (Customized)",
            identifier=f"{base.identifier}{BUILDER_OVERLAY_SUFFIX}",
            model=base.model,
            type=base.type,
            inherited_view=base.id,
            module=OVERLAY_MODULE,
            arch=arch,
        )
        overlay_id = created[0].id

    # Re-fetch for the fresh updated_date (the new concurrency token).
    overlay = await UiView.filter(id=overlay_id).first()
    # What the customization introduces is held to the views gate's rules (the request rolls
    # back if it fails them).
    await overlay.check_as_the_view_gate_would()
    return {"success": True, "overlay_id": overlay.id, "version": _overlay_version(overlay)}


@router.post("/api/builder/view", dependencies=[Depends(requires_internal)])
async def create_view(request_body: Dict[str, Any]):
    """
    Create a new view or inherited view.

    For new views: provide full arch
    For inherited views: provide inherited_view_identifier and operations
    """
    assert_builder_admin()
    env = env_ctx.get()
    UiView = get_model("UiView")

    name = request_body.get("name")
    model = request_body.get("model")
    view_type = request_body.get("type", "Form")
    arch = request_body.get("arch")
    inherited_view_identifier = request_body.get("inherited_view_identifier")
    notes = request_body.get("notes", "")

    if not name or not model:
        raise HTTPException(status_code=400, detail=t("Give the view a name and choose its model."))

    # Validate name
    if not validate_view_name(name):
        raise HTTPException(
            status_code=400, detail=t("A view name can only contain letters, numbers, spaces and underscores.")
        )

    # Auto-generate identifier from name if not provided
    identifier = request_body.get("identifier")
    if not identifier:
        identifier = generate_identifier(name, model, view_type)

    # Ensure identifier is unique - append number if needed
    base_identifier = identifier
    counter = 1
    while True:
        existing = await UiView.filter(identifier=identifier).first()
        if not existing:
            break
        counter += 1
        identifier = f"{base_identifier}_{counter}"

    # Handle inheritance
    inherited_view = None
    if inherited_view_identifier:
        inherited_view = await UiView.filter(identifier=inherited_view_identifier).first()
        if not inherited_view:
            raise HTTPException(status_code=404, detail=t("The view this one builds on no longer exists."))

        # For inherited views, arch should contain operations
        if not arch:
            arch = {"operations": []}
        elif isinstance(arch, list):
            # Convert to operations format if raw arch provided
            arch = {"operations": arch}
    else:
        # For new views, arch is required
        if not arch:
            raise HTTPException(status_code=400, detail=t("Add something to the view before saving it."))

    # Create the UiView (module stays NULL to indicate it's a custom/UI-created view)
    view_data = {
        "name": name,
        "identifier": identifier,
        "model": model,
        "type": view_type,
        "arch": arch,
    }

    if inherited_view:
        view_data["inherited_view"] = inherited_view.id
    elif view_type == "Form":
        # A model opens records in its lowest-priority Form (ties broken by id). A Form made
        # here beside an existing one must not tie with it — the winner would be whichever the
        # database returns first and records would silently open in the wrong form. It is an
        # ALTERNATIVE form (reached by name), so it ranks after the model's own.
        existing = await UiView.filter(model=model, type="Form", inherited_view=None).order_by("priority ASC").first()
        if existing:
            view_data["priority"] = max(10, (existing.priority or 1) + 1)

    ui_view = await UiView.create(**view_data)
    # Held to the views gate's rules — it never reads a view that lives only in the database.
    await ui_view[0].check_as_the_view_gate_would()

    logger.info(f"Created view: {identifier} for model {model}")

    return {
        "id": ui_view.id,
        "identifier": ui_view.identifier,
        "message": "View created successfully",
    }


@router.put("/api/builder/view/{view_id}", dependencies=[Depends(requires_internal)])
async def update_view(view_id: int, request_body: Dict[str, Any]):
    """
    Update an existing view's arch or properties.
    """
    assert_builder_admin()
    UiView = get_model("UiView")

    view = await UiView.filter(id=view_id).first()

    if not view:
        raise HTTPException(status_code=404, detail=t("That view no longer exists."))
    # A view that ships with an app is customised through its overlay, never rewritten:
    # the next module update would overwrite the edit, and until then it diverges silently.
    if view.module not in BUILDER_OWNED_VIEW_MODULES:
        raise HTTPException(
            status_code=403,
            detail=t("This view comes with an app, so it can't be changed directly. Customize it instead."),
        )

    # Update allowed fields
    if "name" in request_body:
        view.name = request_body["name"]
    if "arch" in request_body:
        view.arch = request_body["arch"]

    await view.save()
    await view.check_as_the_view_gate_would()

    logger.info(f"Updated builder view: {view.identifier}")

    return {
        "id": view.id,
        "identifier": view.identifier,
        "message": "View updated successfully",
    }


@router.delete("/api/builder/view/{view_id}", dependencies=[Depends(requires_internal)])
async def delete_view(view_id: int):
    """
    Delete a builder-created view.
    Only allows deletion of views created via Builder.
    """
    assert_builder_admin()
    env = env_ctx.get()
    UiView = get_model("UiView")

    view = await UiView.filter(id=view_id).first()
    if not view:
        raise HTTPException(status_code=404, detail=t("That view no longer exists."))
    await assert_view_deletable(view)
    await view.delete()

    logger.info(f"Deleted builder view: {view.identifier}")

    return {"message": "View deleted successfully"}


@router.get("/api/builder/widgets", dependencies=[Depends(requires_internal)])
async def get_available_widgets():
    """
    Get list of available widgets with their properties.
    Used to populate widget selector in property panel.
    """
    assert_builder_admin()
    # Widget metadata - maps widget names to their supported field types and properties
    widgets = {
        # Input widgets
        "TextInput": {
            "name": "Text Input",
            "field_types": ["Char", "Text"],
            "properties": ["placeholder", "size", "maxLength"],
            "icon": "Type",
        },
        "Textarea": {
            "name": "Text Area",
            "field_types": ["Text", "Char"],
            "properties": ["placeholder", "rows", "autosize"],
            "icon": "AlignLeft",
        },
        "NumberInput": {
            "name": "Number Input",
            "field_types": ["Integer", "Float", "Monetary"],
            "properties": ["min", "max", "step", "precision"],
            "icon": "Hash",
        },
        "Switch": {
            "name": "Switch",
            "field_types": ["Boolean"],
            "properties": ["size", "onLabel", "offLabel"],
            "icon": "ToggleLeft",
        },
        "Checkbox": {
            "name": "Checkbox",
            "field_types": ["Boolean"],
            "properties": ["label"],
            "icon": "CheckSquare",
        },
        "DatePicker": {
            "name": "Date Picker",
            "field_types": ["Date"],
            "properties": ["placeholder", "clearable", "minDate", "maxDate"],
            "icon": "Calendar",
        },
        "DateTimePicker": {
            "name": "Date Time Picker",
            "field_types": ["Datetime"],
            "properties": ["placeholder", "clearable"],
            "icon": "CalendarClock",
        },
        # Selection widgets
        "DataCombo": {
            "name": "Data Combo",
            "field_types": ["ManyToOne", "OneToOne"],
            "properties": ["placeholder", "searchable", "clearable", "filter"],
            "icon": "ChevronDown",
        },
        "MultiCombo": {
            "name": "Multi Combo",
            "field_types": ["ManyToMany"],
            "properties": ["placeholder", "searchable", "clearable", "maxValues"],
            "icon": "ListChecks",
        },
        "SelectCombo": {
            "name": "Select Combo",
            "field_types": ["Selection"],
            "properties": ["placeholder", "clearable"],
            "icon": "List",
        },
        # Display widgets
        "Text": {
            "name": "Text (Read-only)",
            "field_types": ["Char", "Text", "Integer", "Float"],
            "properties": ["size", "weight", "color"],
            "icon": "Type",
        },
        "Badge": {
            "name": "Badge",
            "field_types": ["Selection", "Char"],
            "properties": ["variant", "colors"],
            "icon": "Tag",
        },
        "Image": {
            "name": "Image",
            "field_types": ["Char", "File"],
            "properties": ["width", "height", "fit"],
            "icon": "Image",
        },
        # Rich content
        "RichText": {
            "name": "Rich Text Editor",
            "field_types": ["Text"],
            "properties": ["placeholder"],
            "icon": "FileText",
        },
        # Relation widgets
        "List": {
            "name": "List (One2Many)",
            "field_types": ["OneToMany"],
            "properties": ["editable", "view"],
            "icon": "List",
        },
    }

    return {"widgets": widgets}
