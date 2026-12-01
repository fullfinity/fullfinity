# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fastapi import HTTPException, Request

from fullfinity.engine.context import env_ctx
from fullfinity.engine.base import *
import logging

from ._authorization import assert_builder_admin

logger = logging.getLogger(__name__)


class CustomModelController(Controller):
    _name = "custom_model"

    # ========================
    # Custom Models
    # ========================

    @route("/api/builder/custom-models", methods=["GET"], auth="internal")
    async def list_custom_models(self, request: Request):
        """List all custom models."""
        assert_builder_admin()
        env = env_ctx.get()
        models = await get_model("CustomModel").filter(active=True).prefetch_related("parent_menu").all()

        result = []
        for model in models:
            # Get field count
            field_count = await get_model("CustomField").filter(custom_model=model.id).count()
            result.append(
                {
                    "id": model.id,
                    "name": model.name,
                    "technical_name": model.technical_name,
                    "display_name": model.display_name,
                    "description": model.description,
                    "icon": model.icon,
                    "collaborate": model.collaborate,
                    "global_search": model.global_search,
                    "parent_menu": model.parent_menu.id if model.parent_menu else None,
                    "parent_menu_name": model.parent_menu.name if model.parent_menu else None,
                    "menu_sequence": model.menu_sequence,
                    "field_count": field_count,
                }
            )

        return result

    @route("/api/builder/custom-models", methods=["POST"], auth="internal")
    async def create_custom_model(self, request: Request):
        """Create a new custom model."""
        assert_builder_admin()
        env = env_ctx.get()
        body = await request.json()

        # Validate required fields
        if not body.get("name"):
            raise HTTPException(status_code=400, detail=t("Give the model a name."))
        if not body.get("display_name"):
            body["display_name"] = body["name"]

        # Create the custom model
        model = await get_model("CustomModel").create(
            name=body["name"],
            technical_name=body.get("technical_name"),  # Auto-generated if not provided
            display_name=body["display_name"],
            description=body.get("description", ""),
            collaborate=body.get("collaborate", False),
            global_search=body.get("global_search", False),
            order_by=body.get("order_by", "id DESC"),
            icon=body.get("icon", "Box"),
            parent_menu=body.get("parent_menu"),
            menu_sequence=body.get("menu_sequence", 10),
            menu_color=body.get("menu_color", "#6366F1"),
        )

        return {
            "id": model.id,
            "name": model.name,
            "technical_name": model.technical_name,
            "display_name": model.display_name,
        }

    @route("/api/builder/custom-models/{model_id}", methods=["GET"], auth="internal")
    async def get_custom_model(self, request: Request, model_id: int):
        """Get a custom model with its fields."""
        assert_builder_admin()
        env = env_ctx.get()
        model = (
            await get_model("CustomModel").filter(id=model_id).prefetch_related("parent_menu", "custom_fields").first()
        )

        if not model:
            raise HTTPException(status_code=404, detail=t("That model no longer exists."))

        fields = []
        for field in model.custom_fields or []:
            fields.append(
                {
                    "id": field.id,
                    "name": field.name,
                    "label": field.label,
                    "field_type": field.field_type,
                    "required": field.required,
                    "readonly": field.readonly,
                    "sequence": field.sequence,
                    "max_length": field.max_length,
                    "min_value": field.min_value,
                    "max_value": field.max_value,
                    "precision": field.precision,
                    "selection_options": field.selection_options,
                    "related_model": field.related_model,
                    "related_name": field.related_name,
                    "on_delete": field.on_delete,
                    "default_value": field.default_value,
                    "hint": field.hint,
                    "index": field.index,
                }
            )

        return {
            "id": model.id,
            "name": model.name,
            "technical_name": model.technical_name,
            "display_name": model.display_name,
            "description": model.description,
            "icon": model.icon,
            "collaborate": model.collaborate,
            "global_search": model.global_search,
            "order_by": model.order_by,
            "parent_menu": model.parent_menu.id if model.parent_menu else None,
            "parent_menu_name": model.parent_menu.name if model.parent_menu else None,
            "menu_sequence": model.menu_sequence,
            "fields": sorted(fields, key=lambda f: f["sequence"]),
        }

    @route("/api/builder/custom-models/{model_id}", methods=["PUT"], auth="internal")
    async def update_custom_model(self, request: Request, model_id: int):
        """Update a custom model."""
        assert_builder_admin()
        env = env_ctx.get()
        model = await get_model("CustomModel").filter(id=model_id).first()

        if not model:
            raise HTTPException(status_code=404, detail=t("That model no longer exists."))

        body = await request.json()

        # Update allowed fields (technical_name cannot be changed after creation)
        await model.update(
            name=body.get("name", model.name),
            display_name=body.get("display_name", model.display_name),
            description=body.get("description", model.description),
            collaborate=body.get("collaborate", model.collaborate),
            global_search=body.get("global_search", model.global_search),
            order_by=body.get("order_by", model.order_by),
            icon=body.get("icon", model.icon),
            parent_menu=body.get("parent_menu", model.parent_menu),
            menu_sequence=body.get("menu_sequence", model.menu_sequence),
        )

        return {"success": True, "id": model.id}

    @route("/api/builder/custom-models/{model_id}", methods=["DELETE"], auth="internal")
    async def delete_custom_model(self, request: Request, model_id: int):
        """Delete a custom model and all associated resources."""
        assert_builder_admin()
        env = env_ctx.get()
        model = await get_model("CustomModel").filter(id=model_id).first()

        if not model:
            raise HTTPException(status_code=404, detail=t("That model no longer exists."))

        await model.delete()

        return {"success": True}

    @route("/api/builder/custom-models/{model_id}/generate", methods=["POST"], auth="internal")
    async def generate_model_views(self, request: Request, model_id: int):
        """Generate views, action, and menu for a custom model."""
        assert_builder_admin()
        env = env_ctx.get()
        model = await get_model("CustomModel").filter(id=model_id).first()

        if not model:
            raise HTTPException(status_code=404, detail=t("That model no longer exists."))

        # Get options from request body
        try:
            body = await request.json()
        except Exception:
            body = {}

        options = {
            "list_view": body.get("list_view", True),
            "form_view": body.get("form_view", True),
            "search_view": body.get("search_view", True),
            "action": body.get("action", True),
            "menu": body.get("menu", True),
        }

        result = await model.action_generate_views(options=options)

        return {
            "success": True,
            "action_id": result.get("action_id") if result else None,
            "action_identifier": result.get("action_identifier") if result else None,
            "created": result.get("created", []) if result else [],
        }

    # ========================
    # Custom Fields
    # ========================

    @route("/api/builder/custom-fields", methods=["POST"], auth="internal")
    async def create_custom_field(self, request: Request):
        """Create a new custom field."""
        assert_builder_admin()
        env = env_ctx.get()
        body = await request.json()

        # Validate required fields
        if not body.get("name"):
            raise HTTPException(status_code=400, detail=t("Give the field a name."))
        if not body.get("label"):
            body["label"] = body["name"].replace("_", " ").title()
        if not body.get("field_type"):
            raise HTTPException(status_code=400, detail=t("Choose the field's type."))
        if not body.get("custom_model") and not body.get("target_model"):
            raise HTTPException(status_code=400, detail=t("Choose the model to add the field to."))

        field = await get_model("CustomField").create(
            name=body["name"],
            label=body["label"],
            field_type=body["field_type"],
            custom_model=body.get("custom_model"),
            target_model=body.get("target_model"),
            max_length=body.get("max_length", 255),
            min_value=body.get("min_value"),
            max_value=body.get("max_value"),
            precision=body.get("precision", 2),
            selection_options=body.get("selection_options"),
            related_model=body.get("related_model"),
            related_name=body.get("related_name"),
            on_delete=body.get("on_delete", "SET NULL"),
            required=body.get("required", False),
            readonly=body.get("readonly", False),
            default_value=body.get("default_value"),
            hint=body.get("hint"),
            index=body.get("index", False),
            sequence=body.get("sequence", 10),
        )

        return {
            "id": field.id,
            "name": field.name,
            "label": field.label,
            "field_type": field.field_type,
        }

    @route("/api/builder/custom-fields/{field_id}", methods=["PUT"], auth="internal")
    async def update_custom_field(self, request: Request, field_id: int):
        """Update a custom field."""
        assert_builder_admin()
        env = env_ctx.get()
        field = await get_model("CustomField").filter(id=field_id).first()

        if not field:
            raise HTTPException(status_code=404, detail=t("That field no longer exists."))

        body = await request.json()

        # Note: name and field_type cannot be changed after creation
        # as it would require complex migration logic
        await field.update(
            label=body.get("label", field.label),
            max_length=body.get("max_length", field.max_length),
            min_value=body.get("min_value", field.min_value),
            max_value=body.get("max_value", field.max_value),
            precision=body.get("precision", field.precision),
            selection_options=body.get("selection_options", field.selection_options),
            required=body.get("required", field.required),
            readonly=body.get("readonly", field.readonly),
            default_value=body.get("default_value", field.default_value),
            hint=body.get("hint", field.hint),
            sequence=body.get("sequence", field.sequence),
        )

        return {"success": True, "id": field.id}

    @route("/api/builder/custom-fields/{field_id}/deprecate", methods=["POST"], auth="internal")
    async def deprecate_custom_field(self, request: Request, field_id: int):
        """Deprecate (or restore) a custom field — the safe, reversible, non-destructive path.

        Deprecation keeps the field fully resolvable, so every reference to it (views, reports,
        record rules, automations, Q-expressions) keeps working; it is only hidden, made
        read-only, relabelled "(Deprecated)", and gated out of the add-field palette. Because it
        breaks nothing it needs no reference scan (unlike delete). Body `{"deprecated": false}`
        restores it. `field.update(...)` rebuilds the model cache so the change takes effect.
        """
        assert_builder_admin()
        field = await get_model("CustomField").filter(id=field_id).first()
        if not field:
            raise HTTPException(status_code=404, detail=t("That field no longer exists."))

        body = await request.json()
        deprecated = bool(body.get("deprecated", True))
        await field.update(deprecated=deprecated)

        return {"success": True, "id": field.id, "deprecated": deprecated}

    @route("/api/builder/custom-fields/{field_id}", methods=["DELETE"], auth="internal")
    async def delete_custom_field(self, request: Request, field_id: int):
        """Delete a custom field."""
        assert_builder_admin()
        env = env_ctx.get()
        field = await get_model("CustomField").filter(id=field_id).first()

        if not field:
            raise HTTPException(status_code=404, detail=t("That field no longer exists."))

        await field.delete()

        return {"success": True}

    # ========================
    # Model Fields (All Fields)
    # ========================

    @route("/api/builder/model-fields/{model_name}", methods=["GET"], auth="internal")
    async def get_model_fields(self, request: Request, model_name: str):
        """
        Get all fields for a model (both Python-defined and custom).
        Used by the Manage Model modal.
        """
        assert_builder_admin()
        env = env_ctx.get()

        # Get model registry entry
        model_reg = await get_model("ModelRegistry").filter(model=model_name).first()
        if not model_reg:
            raise HTTPException(status_code=404, detail=t("That model no longer exists."))

        # Check if this is a custom model (module == "custom")
        is_custom_model = model_reg.module == "custom"
        custom_model_id = None
        model_settings = {
            "collaborate": False,
            "global_search": False,
        }

        # If custom model, get additional settings from CustomModel table
        if is_custom_model:
            custom_model = await get_model("CustomModel").filter(name=model_name).first()
            if custom_model:
                custom_model_id = custom_model.id
                model_settings = {
                    "collaborate": custom_model.collaborate,
                    "global_search": custom_model.global_search,
                }

        # Get Python-defined fields from runtime model registry
        python_fields = []
        model_info = env.model_registry.get(model_name) if env.model_registry else None
        if model_info:
            registry = model_info.get("fields", {})
            for field_name, field_info in registry.items():
                if field_name.startswith("_"):
                    continue
                python_fields.append(
                    {
                        "name": field_name,
                        "label": field_info.get("description", field_name),
                        "field_type": field_info.get("type", "Char"),
                        # Lets the field editor offer the many-to-one links that point back
                        # at a model (what a one-to-many field is stored through).
                        "related_model": field_info.get("related_model"),
                        "required": field_info.get("required", False),
                        "readonly": field_info.get("readonly", False),
                        "is_custom": False,
                        "is_editable": False,  # Python fields are not editable
                    }
                )
        else:
            logger.warning(f"Model '{model_name}' not found in runtime model registry")

        # Get custom fields for this model. NOT active-filtered — the Manage Fields list must
        # show every custom field (including deprecated ones) so they can be restored or
        # deleted. `deprecated` is surfaced so the UI can badge them and gate them out of the
        # add-field palette.
        custom_fields = await get_model("CustomField").filter(target_model=model_reg.id).all()
        custom_field_list = []

        for field in custom_fields:
            custom_field_list.append(
                {
                    "id": field.id,
                    "name": field.name,
                    "label": field.label,
                    "field_type": field.field_type,
                    "required": field.required,
                    "readonly": field.readonly,
                    "sequence": field.sequence,
                    "max_length": field.max_length,
                    "min_value": field.min_value,
                    "max_value": field.max_value,
                    "precision": field.precision,
                    "selection_options": field.selection_options,
                    "related_model": field.related_model,
                    "related_name": field.related_name,
                    "on_delete": field.on_delete,
                    "default_value": field.default_value,
                    "hint": field.hint,
                    "index": field.index,
                    "deprecated": field.deprecated,
                    "is_custom": True,
                    "is_editable": True,  # Custom fields are editable
                }
            )

        return {
            "model": model_name,
            "model_id": model_reg.id,
            "display_name": model_reg.display_name,
            "is_custom_model": is_custom_model,
            "custom_model_id": custom_model_id,
            "settings": model_settings,
            "python_fields": sorted(python_fields, key=lambda f: f["name"]),
            "custom_fields": sorted(custom_field_list, key=lambda f: f["sequence"]),
        }

    # ========================
    # View Management
    # ========================

    @route("/api/builder/model-views/{model_name}", methods=["GET"], auth="internal")
    async def get_model_views(self, request: Request, model_name: str):
        """
        Get all views for a model, grouped by type.
        Used by the View Manager modal.
        """
        assert_builder_admin()
        env = env_ctx.get()

        # Get all views for this model
        views = await get_model("UiView").filter(model=model_name).prefetch_related("inherited_view").all()

        result = {
            "Form": [],
            "List": [],
            "Kanban": [],
            "Search": [],
        }

        for view in views:
            # A view is deletable if module is NULL or empty (created via UI, not from module JSON)
            is_deletable = not view.module
            view_data = {
                "id": view.id,
                "name": view.name,
                "identifier": view.identifier,
                "type": view.type,
                "module": view.module,
                "inherited_view": view.inherited_view.identifier if view.inherited_view else None,
                "is_custom": is_deletable,
                "is_inherited": view.inherited_view is not None,
                "is_deletable": is_deletable,
            }

            if view.type in result:
                result[view.type].append(view_data)

        # Sort each type by id
        for view_type in result:
            result[view_type] = sorted(result[view_type], key=lambda v: v["id"])

        return {
            "model": model_name,
            "views": result,
        }

    @route("/api/builder/custom-views/{view_id}", methods=["DELETE"], auth="internal")
    async def delete_view(self, request: Request, view_id: int):
        """Delete a custom or inherited view."""
        assert_builder_admin()
        env = env_ctx.get()
        view = await get_model("UiView").filter(id=view_id).first()

        if not view:
            raise HTTPException(status_code=404, detail=t("That view no longer exists."))

        from .builder_views import assert_view_deletable

        await assert_view_deletable(view)
        await view.delete()

        return {"success": True}

    # ========================
    # Helper Endpoints
    # ========================

    @route("/api/builder/available-models", methods=["GET"], auth="internal")
    async def list_available_models(self, request: Request):
        """
        List all models available for extending with custom fields.
        Returns both Python-defined models and custom models.
        """
        assert_builder_admin()
        env = env_ctx.get()

        # Get all model registry entries
        models = await get_model("ModelRegistry").filter().order_by("display_name ASC").all()

        result = []
        for model in models:
            # Skip internal/system models
            if model.model.startswith("Fk") or model.is_through_table:
                continue

            result.append(
                {
                    "id": model.id,
                    "name": model.model,
                    "display_name": model.display_name or model.model,
                    "module": model.module,
                    "is_custom": model.module == "custom",
                }
            )

        return result

    @route("/api/builder/available-menus", methods=["GET"], auth="internal")
    async def list_available_menus(self, request: Request):
        """
        List all menus that can be used as parent for custom model menus.
        Returns top-level and second-level menus.
        """
        assert_builder_admin()
        env = env_ctx.get()

        # Get menus that have no action (container menus)
        menus = (
            await get_model("UiMenu")
            .filter(action__isnull=True)
            .prefetch_related("parent")
            .order_by("sequence ASC")
            .all()
        )

        result = []
        for menu in menus:
            result.append(
                {
                    "id": menu.id,
                    "name": menu.name,
                    "identifier": menu.identifier,
                    "parent": menu.parent.name if menu.parent else None,
                    "full_path": f"{menu.parent.name} / {menu.name}" if menu.parent else menu.name,
                }
            )

        return result

    @route("/api/builder/field-types", methods=["GET"], auth="internal")
    async def list_field_types(self, request: Request):
        """
        List available field types with their configuration options.
        Used by the Field Editor to show appropriate options for each type.
        """
        assert_builder_admin()
        return [
            {
                "type": "Char",
                "label": "Text",
                "description": "Short text field (up to 255 characters)",
                "options": ["max_length", "min_length", "regex"],
            },
            {
                "type": "Text",
                "label": "Long Text",
                "description": "Multi-line text field",
                "options": [],
            },
            {
                "type": "Integer",
                "label": "Integer",
                "description": "Whole number",
                "options": ["min_value", "max_value"],
            },
            {
                "type": "Float",
                "label": "Decimal",
                "description": "Decimal number",
                "options": ["precision", "min_value", "max_value"],
            },
            {
                "type": "Boolean",
                "label": "Checkbox",
                "description": "True/False value",
                "options": [],
            },
            {
                "type": "Monetary",
                "label": "Currency",
                "description": "Monetary amount with currency",
                "options": ["precision", "min_value", "max_value"],
            },
            {
                "type": "Date",
                "label": "Date",
                "description": "Date only (no time)",
                "options": [],
            },
            {
                "type": "Datetime",
                "label": "Date & Time",
                "description": "Date with time",
                "options": [],
            },
            {
                "type": "Selection",
                "label": "Dropdown",
                "description": "Select from predefined options",
                "options": ["selection_options"],
            },
            {
                "type": "ManyToOne",
                "label": "Link to Record",
                "description": "Reference to another model",
                "options": ["related_model", "related_name", "on_delete"],
            },
            {
                "type": "ManyToMany",
                "label": "Multiple Links",
                "description": "Multiple references to another model",
                "options": ["related_model", "related_name"],
            },
            {
                "type": "File",
                "label": "File Upload",
                "description": "File attachment",
                "options": [],
            },
        ]

    # ========================
    # Access Rights
    # ========================

    @route("/api/builder/groups", methods=["GET"], auth="internal")
    async def list_groups(self, request: Request):
        """List all groups for access rights configuration."""
        assert_builder_admin()
        env = env_ctx.get()
        with elevate():
            groups = await get_model("Group").filter().order_by("category ASC", "name ASC").all()

        return [
            {
                "id": group.id,
                "name": group.name,
                "category": group.category,
                "display_name": f"{group.category} / {group.name}" if group.category else group.name,
            }
            for group in groups
        ]

    @route("/api/builder/model-access/{model_name}", methods=["GET"], auth="internal")
    async def get_model_access(self, request: Request, model_name: str):
        """Get all access rights for a model."""
        assert_builder_admin()
        env = env_ctx.get()

        with elevate():
            # Get model registry entry
            model_reg = await get_model("ModelRegistry").filter(model=model_name).first()
            if not model_reg:
                raise HTTPException(status_code=404, detail=t("That model no longer exists."))

            # Get all access rights for this model
            accesses = await get_model("ModelAccess").filter(model=model_reg.id).prefetch_related("group").all()

        return {
            "model": model_name,
            "model_id": model_reg.id,
            "display_name": model_reg.display_name,
            "accesses": [
                {
                    "id": access.id,
                    "name": access.name,
                    "group": {
                        "id": access.group.id,
                        "name": access.group.name,
                        "category": access.group.category,
                    }
                    if access.group
                    else None,
                    "read_perm": access.read_perm,
                    "write_perm": access.write_perm,
                    "create_perm": access.create_perm,
                    "delete_perm": access.delete_perm,
                    "module": access.module,
                    "is_custom": access.module == "custom",
                }
                for access in accesses
            ],
        }

    @route("/api/builder/model-access", methods=["POST"], auth="internal")
    async def create_model_access(self, request: Request):
        """Create a new access right for a model."""
        assert_builder_admin()
        body = await request.json()

        # Validate required fields
        if not body.get("model_name"):
            raise HTTPException(status_code=400, detail=t("Choose a model."))
        if not body.get("group_id"):
            raise HTTPException(status_code=400, detail=t("Choose a group."))

        with elevate():
            # Get model registry entry
            model_reg = await get_model("ModelRegistry").filter(model=body["model_name"]).first()
            if not model_reg:
                raise HTTPException(status_code=404, detail=t("That model no longer exists."))

            # Get group
            group = await get_model("Group").filter(id=body["group_id"]).first()
            if not group:
                raise HTTPException(status_code=404, detail=t("That group no longer exists."))

            # Check if access already exists for this model+group combination
            existing = await get_model("ModelAccess").filter(model=model_reg.id, group=group.id).first()
            if existing:
                raise HTTPException(
                    status_code=400,
                    detail=t("{group} already has access rights on this model.", group=group.name),
                )

            # Create access right
            access = await get_model("ModelAccess").create(
                name=f"access_{body['model_name'].lower()}_{group.identifier}",
                identifier=f"access_{body['model_name'].lower()}_{group.identifier}_custom",
                model=model_reg,
                group=group,
                read_perm=body.get("read_perm", False),
                write_perm=body.get("write_perm", False),
                create_perm=body.get("create_perm", False),
                delete_perm=body.get("delete_perm", False),
                module="custom",
            )

        # ModelAccess.create invalidated the permission caches and pushed a *targeted*
        # refresh to the affected group's holders — no manual broadcast needed here.

        return {
            "id": access.id,
            "name": access.name,
            "message": f"Access rights created for group '{group.name}'",
        }

    @route("/api/builder/model-access/{access_id}", methods=["PUT"], auth="internal")
    async def update_model_access(self, request: Request, access_id: int):
        """Update an access right's permissions."""
        assert_builder_admin()
        body = await request.json()

        with elevate():
            access = await get_model("ModelAccess").filter(id=access_id).first()

            if not access:
                raise HTTPException(status_code=404, detail=t("That access right no longer exists."))

            # Update permissions — ModelAccess.update handles cache invalidation and a
            # targeted refresh of the affected group's holders.
            await access.update(
                read_perm=body.get("read_perm", access.read_perm),
                write_perm=body.get("write_perm", access.write_perm),
                create_perm=body.get("create_perm", access.create_perm),
                delete_perm=body.get("delete_perm", access.delete_perm),
            )

        return {
            "id": access.id,
            "message": "Access rights updated",
        }

    @route("/api/builder/model-access/{access_id}", methods=["DELETE"], auth="internal")
    async def delete_model_access(self, request: Request, access_id: int):
        """Delete an access right."""
        assert_builder_admin()
        with elevate():
            access = await get_model("ModelAccess").filter(id=access_id).prefetch_related("group").first()

            if not access:
                raise HTTPException(status_code=404, detail=t("That access right no longer exists."))

            # Only allow deleting custom access rights
            if access.module != "custom":
                raise HTTPException(
                    status_code=403,
                    detail=t("This access right comes with an app, so it can't be deleted. Only access rights made in the Builder can be."),
                )

            group_name = access.group.name if access.group else "Unknown"
            # ModelAccess.delete handles cache invalidation and a targeted refresh of the
            # group's holders.
            await access.delete()

        return {
            "message": f"Access rights for group '{group_name}' deleted",
        }

    # ========================
    # Menu Management
    # ========================

    @route("/api/builder/menus", methods=["GET"], auth="internal")
    async def list_menus(self, request: Request):
        """List all menus as a tree structure."""
        assert_builder_admin()
        env = env_ctx.get()

        with elevate():
            menus = (
                await get_model("UiMenu")
                .filter()
                .prefetch_related("parent", "action", "groups")
                .order_by("sequence ASC", "name ASC")
                .all()
            )

        # Build menu list with hierarchy info
        menu_list = []
        for menu in menus:
            menu_list.append(
                {
                    "id": menu.id,
                    "name": menu.name,
                    "identifier": menu.identifier,
                    "icon": menu.icon,
                    "menu_color": menu.menu_color,
                    "sequence": menu.sequence,
                    "parent_id": menu.parent.id if menu.parent else None,
                    "parent_name": menu.parent.name if menu.parent else None,
                    "action_id": menu.action.id if menu.action else None,
                    "action_name": menu.action.name if menu.action else None,
                    "module": menu.module,
                    "is_custom": menu.module == "custom",
                    "visible_setting": menu.visible_setting,
                    "groups": [{"id": g.id, "name": g.name, "category": g.category} for g in (menu.groups or [])],
                }
            )

        return {"menus": menu_list}

    @route("/api/builder/menus/{menu_id}", methods=["GET"], auth="internal")
    async def get_menu(self, request: Request, menu_id: int):
        """Get a single menu by ID."""
        assert_builder_admin()
        env = env_ctx.get()

        with elevate():
            menu = await get_model("UiMenu").filter(id=menu_id).prefetch_related("parent", "action", "groups").first()

        if not menu:
            raise HTTPException(status_code=404, detail=t("That menu no longer exists."))

        return {
            "id": menu.id,
            "name": menu.name,
            "identifier": menu.identifier,
            "icon": menu.icon,
            "menu_color": menu.menu_color,
            "sequence": menu.sequence,
            "parent_id": menu.parent.id if menu.parent else None,
            "action_id": menu.action.id if menu.action else None,
            "module": menu.module,
            "is_custom": menu.module == "custom",
            "visible_setting": menu.visible_setting,
            "groups": [{"id": g.id, "name": g.name, "category": g.category} for g in (menu.groups or [])],
        }

    @route("/api/builder/menus", methods=["POST"], auth="internal")
    async def create_menu(self, request: Request):
        """Create a new menu."""
        assert_builder_admin()
        from fullfinity.engine.websocket import broadcast_permissions_update

        env = env_ctx.get()
        body = await request.json()

        # Validate required fields
        if not body.get("name"):
            raise HTTPException(status_code=400, detail=t("Give it a name."))

        with elevate():
            # Generate identifier if not provided
            identifier = body.get("identifier")
            if not identifier:
                base_identifier = body["name"].lower().replace(" ", "_")
                identifier = f"{base_identifier}_menu_custom"
                # Ensure uniqueness
                existing = await get_model("UiMenu").filter(identifier=identifier).first()
                counter = 1
                while existing:
                    identifier = f"{base_identifier}_{counter}_menu_custom"
                    existing = await get_model("UiMenu").filter(identifier=identifier).first()
                    counter += 1

            # Get parent menu if specified
            parent = None
            if body.get("parent_id"):
                parent = await get_model("UiMenu").filter(id=body["parent_id"]).first()
                if not parent:
                    raise HTTPException(status_code=404, detail=t("The parent menu no longer exists."))

            # Get action if specified
            action = None
            if body.get("action_id"):
                action = await get_model("WindowAction").filter(id=body["action_id"]).first()
                if not action:
                    raise HTTPException(status_code=404, detail=t("That action no longer exists."))

            # Create menu
            menu = await get_model("UiMenu").create(
                name=body["name"],
                identifier=identifier,
                icon=body.get("icon", "Box"),
                menu_color=body.get("menu_color"),
                sequence=body.get("sequence", 10),
                parent=parent,
                action=action,
                module="custom",
                visible_setting=body.get("visible_setting"),
            )

            # Add groups if specified
            if body.get("group_ids"):
                await menu.update(groups=[["link", gid] for gid in body["group_ids"]])

        await broadcast_permissions_update()

        return {
            "id": menu.id,
            "identifier": menu.identifier,
            "message": f"Menu '{menu.name}' created",
        }

    @route("/api/builder/menus/{menu_id}", methods=["PUT"], auth="internal")
    async def update_menu(self, request: Request, menu_id: int):
        """Update an existing menu."""
        assert_builder_admin()
        from fullfinity.engine.websocket import broadcast_permissions_update

        env = env_ctx.get()
        body = await request.json()

        with elevate():
            menu = await get_model("UiMenu").filter(id=menu_id).first()

            if not menu:
                raise HTTPException(status_code=404, detail=t("That menu no longer exists."))

            update_data = {}

            # Update basic fields
            if "name" in body:
                update_data["name"] = body["name"]
            if "icon" in body:
                update_data["icon"] = body["icon"]
            if "menu_color" in body:
                update_data["menu_color"] = body["menu_color"]
            if "sequence" in body:
                update_data["sequence"] = body["sequence"]
            if "visible_setting" in body:
                update_data["visible_setting"] = body["visible_setting"]

            # Update parent
            if "parent_id" in body:
                if body["parent_id"] is None:
                    update_data["parent"] = None
                else:
                    # Prevent circular reference
                    if body["parent_id"] == menu_id:
                        raise HTTPException(status_code=400, detail=t("A menu can't be its own parent."))
                    parent = await get_model("UiMenu").filter(id=body["parent_id"]).first()
                    if not parent:
                        raise HTTPException(status_code=404, detail=t("The parent menu no longer exists."))
                    update_data["parent"] = parent

            # Update action
            if "action_id" in body:
                if body["action_id"] is None:
                    update_data["action"] = None
                else:
                    action = await get_model("WindowAction").filter(id=body["action_id"]).first()
                    if not action:
                        raise HTTPException(status_code=404, detail=t("That action no longer exists."))
                    update_data["action"] = action

            # Update groups
            if "group_ids" in body:
                # Clear existing and add new
                update_data["groups"] = [["clear"]] + [["link", gid] for gid in body["group_ids"]]

            if update_data:
                await menu.update(**update_data)

        await broadcast_permissions_update()

        return {
            "id": menu.id,
            "message": f"Menu '{menu.name}' updated",
        }

    @route("/api/builder/menus/{menu_id}", methods=["DELETE"], auth="internal")
    async def delete_menu(self, request: Request, menu_id: int):
        """Delete a menu."""
        assert_builder_admin()
        from fullfinity.engine.websocket import broadcast_permissions_update

        env = env_ctx.get()

        with elevate():
            menu = await get_model("UiMenu").filter(id=menu_id).first()

            if not menu:
                raise HTTPException(status_code=404, detail=t("That menu no longer exists."))

            # Only allow deleting custom menus
            if menu.module != "custom":
                raise HTTPException(
                    status_code=403,
                    detail=t("This menu comes with an app, so it can't be deleted. Only menus made in the Builder can be."),
                )

            # Check for children
            children = await get_model("UiMenu").filter(parent=menu_id).count()
            if children > 0:
                raise HTTPException(
                    status_code=400,
                    detail=t_plural("This menu has {count} submenu. Delete or move it first.", "This menu has {count} submenus. Delete or move them first.", count=children),
                )

            menu_name = menu.name
            await menu.delete()

        await broadcast_permissions_update()

        return {
            "message": f"Menu '{menu_name}' deleted",
        }

    @route("/api/builder/actions", methods=["GET"], auth="internal")
    async def list_actions(self, request: Request):
        """List all window actions for menu linking."""
        assert_builder_admin()
        env = env_ctx.get()

        with elevate():
            actions = (
                await get_model("WindowAction")
                .filter()
                .prefetch_related("model", "views", "search_view", "groups")
                .order_by("name ASC")
                .all()
            )

        return [
            {
                "id": action.id,
                "name": action.name,
                "identifier": action.identifier,
                "model": action.model.model if action.model else None,
                "model_id": action.model.id if action.model else None,
                "model_verbose_name": action.model.display_name if action.model else None,
                "module": action.module,
                "is_custom": action.module == "custom",
                "search_view_id": action.search_view.id if action.search_view else None,
                "modes": action.modes,
                "view_ids": [v.id for v in (action.views or [])],
                "group_ids": [g.id for g in (action.groups or [])],
            }
            for action in actions
        ]

    @route("/api/builder/actions/{action_id}", methods=["GET"], auth="internal")
    async def get_action(self, request: Request, action_id: int):
        """Get a single action with all details."""
        assert_builder_admin()
        env = env_ctx.get()

        with elevate():
            action = (
                await get_model("WindowAction")
                .filter(id=action_id)
                .prefetch_related("model", "views", "search_view", "groups")
                .first()
            )

        if not action:
            raise HTTPException(status_code=404, detail=t("That action no longer exists."))

        return {
            "id": action.id,
            "name": action.name,
            "identifier": action.identifier,
            "model": action.model.model if action.model else None,
            "model_id": action.model.id if action.model else None,
            "model_verbose_name": action.model.display_name if action.model else None,
            "module": action.module,
            "is_custom": action.module == "custom",
            "window": action.window,
            "type": action.type,
            "client_action": action.client_action,
            "context": action.action_ctx,
            "limit": action.limit,
            "global_filter": action.global_filter,
            "search_view_id": action.search_view.id if action.search_view else None,
            "modes": action.modes,
            "help_icon": action.help_icon,
            "help_title": action.help_title,
            "help_message": action.help_message,
            "views": [
                {
                    "id": v.id,
                    "name": v.name,
                    "identifier": v.identifier,
                    "type": v.type,
                }
                for v in (action.views or [])
            ],
            "groups": [
                {
                    "id": g.id,
                    "name": g.name,
                    "category": g.category,
                }
                for g in (action.groups or [])
            ],
        }

    @route("/api/builder/actions", methods=["POST"], auth="internal")
    async def create_action(self, request: Request):
        """Create a new window action."""
        assert_builder_admin()
        from fullfinity.engine.websocket import broadcast_permissions_update

        env = env_ctx.get()
        body = await request.json()

        # Validate required fields
        if not body.get("name"):
            raise HTTPException(status_code=400, detail=t("Give it a name."))
        if not body.get("model_name"):
            raise HTTPException(status_code=400, detail=t("Choose a model."))

        with elevate():
            # Get model registry entry
            model_reg = await get_model("ModelRegistry").filter(model=body["model_name"]).first()
            if not model_reg:
                raise HTTPException(status_code=404, detail=t("That model no longer exists."))

            # Generate identifier if not provided
            identifier = body.get("identifier")
            if not identifier:
                base_identifier = body["name"].lower().replace(" ", "_")
                identifier = f"{base_identifier}_action_custom"
                # Ensure uniqueness
                existing = await get_model("WindowAction").filter(identifier=identifier).first()
                counter = 1
                while existing:
                    identifier = f"{base_identifier}_{counter}_action_custom"
                    existing = await get_model("WindowAction").filter(identifier=identifier).first()
                    counter += 1

            # Get search view if specified
            search_view = None
            if body.get("search_view_id"):
                search_view = await get_model("UiView").filter(id=body["search_view_id"]).first()

            # Create action
            action = await get_model("WindowAction").create(
                name=body["name"],
                identifier=identifier,
                model=model_reg,
                module="custom",
                window=body.get("window", "Current Window"),
                type=body.get("type", "Window"),
                client_action=body.get("client_action"),
                # The field is `action_ctx`; `context` is not a field, so the create raised on
                # every call and no action could be made from the Builder.
                action_ctx=body.get("context"),
                limit=body.get("limit", 100),
                global_filter=body.get("global_filter"),
                search_view=search_view,
                modes=body.get("modes", "List, Form"),
                help_icon=body.get("help_icon", "FileX2"),
                help_title=body.get("help_title", "No Records Found"),
                help_message=body.get("help_message", "We could not find any records to display here."),
            )

            # Link views if specified
            if body.get("view_ids"):
                await action.update(views=[["link", vid] for vid in body["view_ids"]])

            # Add groups if specified
            if body.get("group_ids"):
                await action.update(groups=[["link", gid] for gid in body["group_ids"]])

        await broadcast_permissions_update()

        return {
            "id": action.id,
            "identifier": action.identifier,
            "message": f"Action '{action.name}' created",
        }

    @route("/api/builder/actions/{action_id}", methods=["PUT"], auth="internal")
    async def update_action(self, request: Request, action_id: int):
        """Update an existing action."""
        assert_builder_admin()
        from fullfinity.engine.websocket import broadcast_permissions_update

        env = env_ctx.get()
        body = await request.json()

        with elevate():
            action = await get_model("WindowAction").filter(id=action_id).first()

            if not action:
                raise HTTPException(status_code=404, detail=t("That action no longer exists."))

            update_data = {}

            # Update basic fields
            if "name" in body:
                update_data["name"] = body["name"]
            if "window" in body:
                update_data["window"] = body["window"]
            if "type" in body:
                update_data["type"] = body["type"]
            if "client_action" in body:
                update_data["client_action"] = body["client_action"]
            if "context" in body:
                update_data["action_ctx"] = body["context"]
            if "limit" in body:
                update_data["limit"] = body["limit"]
            if "global_filter" in body:
                update_data["global_filter"] = body["global_filter"]
            if "modes" in body:
                update_data["modes"] = body["modes"]
            if "help_icon" in body:
                update_data["help_icon"] = body["help_icon"]
            if "help_title" in body:
                update_data["help_title"] = body["help_title"]
            if "help_message" in body:
                update_data["help_message"] = body["help_message"]

            # Update search view
            if "search_view_id" in body:
                if body["search_view_id"] is None:
                    update_data["search_view"] = None
                else:
                    search_view = await get_model("UiView").filter(id=body["search_view_id"]).first()
                    if search_view:
                        update_data["search_view"] = search_view

            # Update views (replace all)
            if "view_ids" in body:
                update_data["views"] = [["clear"]] + [["link", vid] for vid in body["view_ids"]]

            # Update groups (replace all)
            if "group_ids" in body:
                update_data["groups"] = [["clear"]] + [["link", gid] for gid in body["group_ids"]]

            if update_data:
                await action.update(**update_data)

        await broadcast_permissions_update()

        return {
            "id": action.id,
            "message": f"Action '{action.name}' updated",
        }

    @route("/api/builder/actions/{action_id}", methods=["DELETE"], auth="internal")
    async def delete_action(self, request: Request, action_id: int):
        """Delete an action."""
        assert_builder_admin()
        from fullfinity.engine.websocket import broadcast_permissions_update

        env = env_ctx.get()

        with elevate():
            action = await get_model("WindowAction").filter(id=action_id).first()

            if not action:
                raise HTTPException(status_code=404, detail=t("That action no longer exists."))

            # Only allow deleting custom actions
            if action.module != "custom":
                raise HTTPException(
                    status_code=403,
                    detail=t("This action comes with an app, so it can't be deleted. Only actions made in the Builder can be."),
                )

            # Check if any menus are using this action
            menus_using = await get_model("UiMenu").filter(action=action_id).count()
            if menus_using > 0:
                raise HTTPException(
                    status_code=400,
                    detail=t_plural("{count} menu still opens this action. Unlink it first.", "{count} menus still open this action. Unlink them first.", count=menus_using),
                )

            action_name = action.name
            await action.delete()

        await broadcast_permissions_update()

        return {
            "message": f"Action '{action_name}' deleted",
        }

    @route("/api/builder/model-views-for-action/{model_name}", methods=["GET"], auth="internal")
    async def get_model_views_for_action(self, request: Request, model_name: str):
        """Get all views for a model, for use in action configuration."""
        assert_builder_admin()
        env = env_ctx.get()

        with elevate():
            views = await get_model("UiView").filter(model=model_name).all()

        # Group views by type
        result = {
            "Form": [],
            "List": [],
            "Kanban": [],
            "Search": [],
            "Calendar": [],
            "Chart": [],
            "Pivot": [],
        }

        for view in views:
            view_data = {
                "id": view.id,
                "name": view.name,
                "identifier": view.identifier,
                "type": view.type,
                "module": view.module,
                "is_custom": view.module == "custom",
            }
            if view.type in result:
                result[view.type].append(view_data)
            else:
                # Handle any other view types
                if view.type not in result:
                    result[view.type] = []
                result[view.type].append(view_data)

        return {
            "model": model_name,
            "views": result,
        }
