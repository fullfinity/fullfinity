"""
Builder API routes for view editing.
"""

from fastapi import HTTPException, Depends
from typing import Dict, Any
from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_registry, get_model_info
from fullfinity.engine.core.models.action_builder import resolve_inheritance
from fullfinity.engine.context import env_ctx
import copy
import logging

logger = logging.getLogger(__name__)

ROUTER_PREFIX = "/api/builder"


@router.get("/api/builder/models", dependencies=[Depends(requires_internal)])
async def get_available_models():
    """
    Get list of models available for view creation.
    Returns model names with their display names.
    Excludes transient models and through tables.
    """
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


@router.get("/api/builder/model/{model_name}/fields", dependencies=[Depends(requires_internal)])
async def get_model_fields(model_name: str):
    """
    Get field definitions for a model.
    Used to populate the field palette in the editor.
    """
    registry = get_registry(model_name)

    if not registry:
        raise HTTPException(status_code=404, detail=f"Model '{model_name}' not found")

    fields = []
    for field_name, field_info in registry.items():
        # Skip internal fields
        if field_name in ["id", "created_date", "updated_date"]:
            continue

        fields.append(
            {
                "name": field_name,
                "type": field_info.get("type"),
                "description": field_info.get("description", field_name),
                "required": field_info.get("required", False),
                "readonly": field_info.get("readonly", False),
                "related_model": field_info.get("related_model"),
                "choices": field_info.get("choices"),
            }
        )

    return {"model": model_name, "fields": fields}


@router.get("/api/builder/views/{model_name}", dependencies=[Depends(requires_internal)])
async def get_model_views(model_name: str):
    """
    Get all views for a model (both base and inherited).
    """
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
    env = env_ctx.get()
    UiView = get_model("UiView")

    view = await UiView.filter(id=view_id).prefetch_related("inherited_view", "child_views").first()

    if not view:
        raise HTTPException(status_code=404, detail=f"View with id {view_id} not found")

    # Get the raw arch (for editing operations)
    raw_arch = copy.deepcopy(view.arch)

    # Get the resolved arch (for display - includes all inherited modifications)
    resolved_view = await resolve_inheritance(view)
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
    }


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


@router.post("/api/builder/view", dependencies=[Depends(requires_internal)])
async def create_view(request_body: Dict[str, Any]):
    """
    Create a new view or inherited view.

    For new views: provide full arch
    For inherited views: provide inherited_view_identifier and operations
    """
    env = env_ctx.get()
    UiView = get_model("UiView")

    name = request_body.get("name")
    model = request_body.get("model")
    view_type = request_body.get("type", "Form")
    arch = request_body.get("arch")
    inherited_view_identifier = request_body.get("inherited_view_identifier")
    notes = request_body.get("notes", "")

    if not name or not model:
        raise HTTPException(status_code=400, detail="name and model are required")

    # Validate name
    if not validate_view_name(name):
        raise HTTPException(
            status_code=400, detail="View name can only contain letters, numbers, spaces, and underscores"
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
            raise HTTPException(status_code=404, detail=f"Base view '{inherited_view_identifier}' not found")

        # For inherited views, arch should contain operations
        if not arch:
            arch = {"operations": []}
        elif isinstance(arch, list):
            # Convert to operations format if raw arch provided
            arch = {"operations": arch}
    else:
        # For new views, arch is required
        if not arch:
            raise HTTPException(status_code=400, detail="arch is required for new views")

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
        view_data["original_base_view"] = inherited_view_identifier

    ui_view = await UiView.create(**view_data)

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
    UiView = get_model("UiView")

    view = await UiView.filter(id=view_id).first()

    if not view:
        raise HTTPException(status_code=404, detail=f"View with id {view_id} not found")

    # Update allowed fields
    if "name" in request_body:
        view.name = request_body["name"]
    if "arch" in request_body:
        view.arch = request_body["arch"]

    await view.save()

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
    env = env_ctx.get()
    UiView = get_model("UiView")

    view = await UiView.filter(id=view_id).first()

    if not view:
        raise HTTPException(status_code=404, detail=f"View with id {view_id} not found")

    # Only builder-created views can be deleted. Module-defined system views
    # have `module` set during module load; builder views leave it NULL.
    if view.module:
        raise HTTPException(
            status_code=403, detail="Cannot delete system views. Only builder-created views can be deleted."
        )

    # Check for dependent views
    child_views = await UiView.filter(inherited_view__id=view_id).all()
    if child_views:
        raise HTTPException(
            status_code=400, detail=f"Cannot delete view. {len(child_views)} view(s) inherit from this view."
        )

    await view.delete()

    logger.info(f"Deleted builder view: {view.identifier}")

    return {"message": "View deleted successfully"}


@router.get("/api/builder/widgets", dependencies=[Depends(requires_internal)])
async def get_available_widgets():
    """
    Get list of available widgets with their properties.
    Used to populate widget selector in property panel.
    """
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
