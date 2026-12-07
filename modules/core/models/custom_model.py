# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine import default_widgets
from fullfinity.engine.db import ID_SQL_TYPE, FK_SQL_TYPE
from fullfinity.engine.fields import identifier_shaped_choices, model_label
from fullfinity.engine.models import RESERVED_FIELD_NAMES as ENGINE_RESERVED_FIELD_NAMES


# Columns every custom table is created with (see `_ensure_custom_table_exists`), and the
# names of the engine fields they back. A custom field by one of these names would SHARE
# the real column — and deleting that field would DROP it, with its data.
_RESERVED_COLUMNS = frozenset({
    "id", "identifier", "active", "company_id", "created_by_id", "updated_by_id",
    "created_date", "updated_date",
})
# Plus every name the engine itself refuses for a field (a record already answers to `env`,
# `ctx`, …) — accepting one here would make the model fail to compose.
_RESERVED_FIELD_NAMES = (
    _RESERVED_COLUMNS
    | frozenset({"company", "created_by", "updated_by", "display_name"})
    | ENGINE_RESERVED_FIELD_NAMES
)


def _schema_without(env, model_name, field_name=None):
    """The live schema as it would be once `model_name` (or just its `field_name`) is gone."""
    from fullfinity.engine.reference_surfaces import LiveSchema

    class _Without(LiveSchema):
        def has_model(self, name):
            if field_name is None and name == model_name:
                return False
            return super().has_model(name)

        def fields_of(self, name):
            if field_name is None and name == model_name:
                return None
            fields = super().fields_of(name)
            if fields is not None and name == model_name and field_name:
                fields = {k: v for k, v in fields.items() if k != field_name}
            return fields

    return _Without(env)


def _arch_mentions_field(node, field_name) -> bool:
    """Whether a view arch (or an inheriting view's operations) uses `field_name`: any node
    named by it (field, statusbar, linkButton, a search `group`/`browsepanel`, `sum`…), an
    operation target, a container key naming it (`reorderable`, `hierarchy`, a group-by
    entry), or a Q-expression reading it (`visible`, a search `filter`). Walks every value, so
    a List's mobile `card:` and nested blocks are covered."""
    import re

    # The name as a whole path step: alone, or followed by a `__lookup` / `__subfield`.
    in_q = re.compile(rf"(?<![\w.]){re.escape(field_name)}(?=__|[^\w]|$)")
    if isinstance(node, list):
        return any(_arch_mentions_field(item, field_name) for item in node)
    if isinstance(node, str):
        return "Q(" in node and bool(in_q.search(node))
    if not isinstance(node, dict):
        return False
    if node.get("name") == field_name or node.get("field") == field_name:
        return True
    for key in ("reorderable", "hierarchy", "row_color_field", "color_field", "sectionAndNote", "group_scope"):
        if node.get(key) == field_name:
            return True
    target = node.get("target")
    if isinstance(target, dict) and field_name in (target.get("field"), target.get("statusbar"), target.get("linkButton")):
        return True
    return any(_arch_mentions_field(v, field_name) for v in node.values() if isinstance(v, (list, dict, str)))


async def _uses_that_would_break(model_name, field_name=None, skip=frozenset()) -> list:
    """What stops working if `model_name` (or its `field_name`) is removed: every stored
    reference that resolves today and would not afterwards — record rules, actions, filters,
    automations, report and email bodies (the shared reference surfaces) — plus, for a field,
    the views of its model that show it. `skip` is `{(model, id)}` of records being removed
    together with it. Returns labels for the message, empty when nothing depends on it."""
    from fullfinity.engine.reference_surfaces import (
        REFERENCE_SURFACES, LiveSchema, record_mentions, validate_record_references,
    )

    env = env_ctx.get()
    live = LiveSchema(env)
    without = _schema_without(env, model_name, field_name)
    uses = []
    # Only a record that MENTIONS the name can break; checking the rest (every action, menu,
    # template…) through the full validators on every delete was the cost of this scan.
    token = field_name or model_name
    for surface_model in sorted({surface.model for surface in REFERENCE_SURFACES}):
        if surface_model not in env.model_registry:
            continue
        SurfaceModel = get_model(surface_model)
        for record in await SurfaceModel.filter().include_archived().all():
            if (surface_model, record.id) in skip or not record_mentions(record, token):
                continue
            after = await validate_record_references(record, env, schema=without)
            if not after:
                continue
            before = {finding[2] for finding in await validate_record_references(record, env, schema=live)}
            if any(finding[2] not in before for finding in after):
                uses.append(f"{model_label(SurfaceModel)} \u201c{record.display_name}\u201d")
    if field_name:
        UiView = get_model("UiView")
        for view in await UiView.filter(model=model_name).include_archived().all():
            if ("UiView", view.id) not in skip and _arch_mentions_field(view.arch, field_name):
                uses.append(f"{model_label(UiView)} \u201c{view.name}\u201d")
        # A one-to-many on another model whose link back is this field.
        CustomField = get_model("CustomField")
        for back in await CustomField.filter(
            field_type="OneToMany", related_model=model_name, related_name=field_name
        ).include_archived().all():
            uses.append(f"{model_label(CustomField)} \u201c{back.label}\u201d")
    return uses


async def _bounded_lock_wait(env):
    """DDL in the request's transaction takes an exclusive lock: without a bound it would wait
    behind any long reader of the table, and every new reader would queue behind it — the app
    stalls. Ten seconds, then the request fails (and rolls back) instead."""
    await env.conn.execute("SET LOCAL lock_timeout = '10s'")


def _refuse_if_used(subject, uses):
    if uses:
        raise UserError(t(
            "{subject} can't be deleted while it is still used by {uses}. "
            "Remove it from those first, or deprecate it instead.",
            subject=subject,
            uses=summarize_list(uses, limit=3, separator=", "),
        ))


class CustomModel(Model):
    """
    User-defined custom model. Stores model definitions that are dynamically
    loaded at runtime and create corresponding database tables.
    """

    _verbose_name = "Custom Model"
    _collaborate = True

    name = Char(max_length=255, required=True, description="Model Name", index=True)
    # Python class name, e.g., "ProjectTask"

    technical_name = Char(max_length=63, required=True, index=True, description="Technical Name")
    # Table name with cm_ prefix, e.g., "cm_project_task" (invisible to users)

    display_name = Char(max_length=255, required=True, description="Display Name")
    description = Text(description="Description")
    collaborate = Boolean(default=False, description="Enable Collaboration")
    global_search = Boolean(default=False, description="Include in Global Search")
    archivable = Boolean(
        default=True, description="Allow Archiving", hint="If enabled, records can be archived instead of deleted"
    )
    order_by = Char(max_length=255, default="id DESC", description="Default Order")
    icon = Char(max_length=50, default="Box", description="Icon")
    active = Boolean(default=True)

    # Menu configuration (for view generation)
    parent_menu = ManyToOne("UiMenu", related_name="custom_models", on_delete="SET NULL", description="Parent Menu")
    menu_sequence = Integer(default=10, description="Menu Sequence")
    # Root menu properties (used when no parent_menu)
    menu_color = Char(max_length=20, default="#6366F1", description="Menu Color")
    has_screens = Boolean(
        calculate="_calc_has_screens", store=False, description="Screens Created",
        hint="Whether the model's list and form have been created (Generate Views).",
    )

    @Model.calculate()
    async def _calc_has_screens(self):
        # One query for the page: which of these models already have a view of their own.
        names = [record.name for record in self if record.name]
        have = set()
        if names:
            views = await get_model("UiView").filter(
                model__in=names, inherited_view__isnull=True
            ).with_fields("model").all()
            have = {view.model for view in views}
        for record in self:
            record.has_screens = record.name in have

    @Model.validate("name")
    async def check_model_name_unique(self):
        """Ensure model name doesn't conflict with Python-defined models."""
        env = env_ctx.get()
        # Check against Python-defined models in registry
        existing = await get_model("ModelRegistry").filter(model=self.name, module__neq="custom").first()
        if existing:
            raise UserError(t(
                "An app already has a model called \u201c{name}\u201d. Choose a different name.",
                name=existing.display_name or self.name,
            ))

    @Model.validate("name", "technical_name")
    async def check_custom_model_unique(self):
        """Two custom models must never share a name or a table. `technical_name` is derived
        from the name lowercased, so "Task" and "task" (or "Project Task" and "ProjectTask")
        would land on ONE table — and deleting either would drop it under both."""
        clashes = get_model("CustomModel").filter(
            Q(name=self.name) | Q(technical_name=self.technical_name)
        ).include_archived()
        if self.id:
            clashes = clashes.filter(id__neq=self.id)
        clash = await clashes.first()
        if clash:
            raise UserError(t(
                "A custom model called \u201c{other}\u201d already exists, and the two would share "
                "the same storage. Choose a different name.",
                other=clash.display_name,
            ))

    @Model.validate("technical_name")
    async def check_technical_name_format(self):
        """Ensure technical name follows conventions."""
        import re

        if not self.technical_name:
            return
        # Must start with cm_ and be lowercase alphanumeric with underscores
        if not re.match(r"^cm_[a-z][a-z0-9_]*$", self.technical_name):
            raise UserError(t(
                "A model's name can only contain letters and numbers, and must start with a letter."
            ))

    async def _generate_technical_name(cls, name):
        """Generate technical_name from model name."""
        import re

        clean_name = re.sub(r"[^a-zA-Z0-9]+", "_", name).lower().strip("_")
        return f"cm_{clean_name}"

    async def create(cls, records):
        """Create custom model and its database table."""
        from fullfinity.engine.logging import logger

        # Auto-generate technical_name for each record if not provided
        for record in records:
            if not record.get("technical_name") and record.get("name"):
                record["technical_name"] = await cls._generate_technical_name(record["name"])
                logger.info(f"CustomModel.create: generated technical_name={record['technical_name']}")

        result = await super().create(records)

        # Create tables and rebuild cache for each new model
        env = env_ctx.get()
        for instance in result:
            logger.info(f"CustomModel.create: creating table for {instance.technical_name}")
            await instance._ensure_custom_table_exists()

        await env.build_caches(clear_cache=True)
        # Validate order_by references the (now-registered) custom model's real fields.
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        """Update custom model. Handles technical_name regeneration if name changes."""
        from fullfinity.engine.logging import logger

        # The name IS the model's identity: its class name (which views, actions and every
        # reference store) and, derived from it, its table. Renaming would move the model to
        # a table that doesn't exist and orphan the real one. The label users see is
        # `display_name`, which is freely editable.
        for record in records:
            renamed = vals.get("name", record.name) != record.name
            retabled = vals.get("technical_name", record.technical_name) != record.technical_name
            if renamed or retabled:
                raise UserError(t(
                    "A custom model's name can't be changed after it is created. "
                    "Change its display name instead."
                ))

        result = await super().update(records, **vals)

        # Rebuild model cache
        env = env_ctx.get()
        await env.build_caches(clear_cache=True)

        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result

    async def _ensure_custom_table_exists(self):
        """Ensure the database table exists for this custom model.

        Uses a separate connection with immediate commit so the table is visible
        to subsequent requests that may create fields.

        Called BEFORE the CustomModel record is saved to prevent orphaned records.
        """
        from fullfinity.engine.logging import logger

        env = env_ctx.get()
        pool = await env.db_manager.get_pool(env.db_name)

        async with pool.acquire() as ddl_conn:
            # Never wait indefinitely on a lock (this connection is not the request's).
            await ddl_conn.execute("SET lock_timeout = '10s'")
            # Check if table exists
            check_query = """
                SELECT EXISTS (
                    SELECT FROM information_schema.tables
                    WHERE table_name = $1
                )
            """
            exists = await ddl_conn.fetchval(check_query, self.technical_name)

            if exists:
                # `cm_` tables are made only by CustomModel, and check_custom_model_unique
                # guarantees no other custom model has this technical name — so an existing
                # table here has NO owner: it is left over from a create that was rolled back
                # (this DDL commits on its own connection) or a delete that failed after the
                # rows went. Its stale columns must not be adopted, so an EMPTY one is
                # replaced; one holding rows is never dropped.
                has_rows = await ddl_conn.fetchval(f'SELECT EXISTS (SELECT 1 FROM "{self.technical_name}")')
                if has_rows:
                    raise UserError(t(
                        "A model called \u201c{name}\u201d existed before and its records are still "
                        "stored. Choose a different name.",
                        name=self.display_name,
                    ))
                logger.warning(f"Replacing unowned empty leftover table '{self.technical_name}'")
                await env.db_manager.execute_ddl(ddl_conn, f'DROP TABLE "{self.technical_name}" CASCADE')

            # Create the table - always include active column (archivable is behavioral only)
            query = f'''
                CREATE TABLE "{self.technical_name}" (
                    id {ID_SQL_TYPE} PRIMARY KEY,
                    identifier VARCHAR(255),
                    -- Every custom model has a `name` (the loader guarantees the field: it is the
                    -- display name), so it has its column from the start.
                    name VARCHAR(255),
                    active BOOLEAN DEFAULT TRUE,
                    company_id {FK_SQL_TYPE} REFERENCES company(id),
                    created_by_id {FK_SQL_TYPE} REFERENCES sysuser(id),
                    updated_by_id {FK_SQL_TYPE} REFERENCES sysuser(id),
                    created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            '''
            logger.info(f"Creating custom table: {self.technical_name}")
            await env.db_manager.execute_ddl(ddl_conn, query)
            logger.info(f"Successfully created table: {self.technical_name}")
    async def _drop_custom_table(self):
        """Drop the database table for this custom model — in the REQUEST's transaction.

        Postgres DDL is transactional, so the drop commits or rolls back with the record
        deletes. (On a separate connection it waited forever for locks this same request's
        transaction held on the table — and when it did run, it could not be undone.)
        """
        env = env_ctx.get()
        await _bounded_lock_wait(env)
        await env.db_manager.execute_ddl(env.conn, f'DROP TABLE IF EXISTS "{self.technical_name}" CASCADE')

    async def delete(cls, records):
        """Delete custom models with everything generated for them — and nothing else.

        Checked first, before anything is removed: a model that other models' fields point
        at, or that saved records still reference (record rules, filters, automations, report
        bodies…), is refused with what uses it. Its own views, actions and menus go with it
        (matched by MODEL, not by identifier prefix — a prefix match also swept up `TaskItem`'s
        screens when `Task` was deleted). The table is dropped LAST, once every check has
        passed and the records are gone: DDL runs on its own connection and can't roll back.
        """
        env = env_ctx.get()
        UiView = get_model("UiView")
        WindowAction = get_model("WindowAction")
        UiMenu = get_model("UiMenu")
        ModelRegistry = get_model("ModelRegistry")

        plan = []
        for record in records:
            # Links from anywhere else — another custom model, or a built-in one (whose
            # fields have NO custom_model, which a bare `~Q(custom_model=…)` would skip: SQL's
            # NOT over NULL is NULL). Models deleted together may link to each other.
            other_fields = await get_model("CustomField").filter(
                Q(related_model=record.name),
                Q(custom_model__isnull=True) | ~Q(custom_model__in=[r.id for r in records]),
            ).include_archived().all()
            model_reg = await ModelRegistry.filter(model=record.name).first()
            views = await UiView.filter(model=record.name).include_archived().all()
            actions = (
                await WindowAction.filter(model=model_reg.id).include_archived().all() if model_reg else []
            )
            menus = (
                await UiMenu.filter(action__in=[a.id for a in actions]).include_archived().all() if actions else []
            )
            skip = frozenset(
                {("CustomModel", record.id)}
                | {("UiView", v.id) for v in views}
                | {("WindowAction", a.id) for a in actions}
                | {("UiMenu", m.id) for m in menus}
            )
            uses = [
                f"{model_label(get_model('CustomField'))} \u201c{f.label}\u201d" for f in other_fields
            ] + await _uses_that_would_break(record.name, skip=skip)
            _refuse_if_used(t("The model \u201c{name}\u201d", name=record.display_name), uses)
            # Its many-to-many fields own junction tables outside the model's table.
            junctions = await get_model("CustomField").filter(
                custom_model=record.id, field_type="ManyToMany"
            ).include_archived().all()
            plan.append((record, model_reg, views, actions, menus, junctions))

        for record, model_reg, views, actions, menus, _junctions in plan:
            for menu in menus:
                await menu.delete()
            for action in actions:
                await action.delete()
            for view in views:
                await view.delete()
            if model_reg:
                for access in await get_model("ModelAccess").filter(model=model_reg.id).include_archived().all():
                    await access.delete()
                await model_reg.delete()
            # CustomField records go via CASCADE.

        result = await super().delete(records)

        for record, *_rest, junctions in plan:
            await record._drop_custom_table()
            for field in junctions:
                await field._drop_field_storage(record.technical_name)

        await env.build_caches(clear_cache=True)
        return result

    async def action_generate_views(self, options=None):
        """Generate default views, action, and menu for this custom model.

        Args:
            options: dict with keys:
                - list_view: bool (default True)
                - form_view: bool (default True)
                - search_view: bool (default True)
                - action: bool (default True)
                - menu: bool (default True)
        """
        if options is None:
            options = {}

        generate_list = options.get("list_view", True)
        generate_form = options.get("form_view", True)
        generate_search = options.get("search_view", True)
        generate_action = options.get("action", True)
        generate_menu = options.get("menu", True)

        env = env_ctx.get()
        await self.fetch_related("custom_fields", "parent_menu")

        created = []
        list_view = None
        form_view = None
        search_view = None
        action = None

        # Generate List View
        if generate_list:
            list_arch = await self._generate_list_view_arch()
            list_view = await get_model("UiView").create(
                name=f"{self.display_name} List",
                identifier=f"{self.technical_name}_list_view",
                model=self.name,
                module="custom",
                type="List",
                arch=list_arch,
            )
            # Generated views meet the views gate's rules like any other Builder view.
            await list_view[0].check_as_the_view_gate_would()
            created.append("list_view")

        # Generate Form View
        if generate_form:
            form_arch = await self._generate_form_view_arch()
            form_view = await get_model("UiView").create(
                name=f"{self.display_name} Form",
                identifier=f"{self.technical_name}_form_view",
                model=self.name,
                module="custom",
                type="Form",
                arch=form_arch,
            )
            # Generated views meet the views gate's rules like any other Builder view.
            await form_view[0].check_as_the_view_gate_would()
            created.append("form_view")

        # Generate Search View
        if generate_search:
            search_arch = await self._generate_search_view_arch()
            search_view = await get_model("UiView").create(
                name=f"{self.display_name} Search",
                identifier=f"{self.technical_name}_search_view",
                model=self.name,
                module="custom",
                type="Search",
                arch=search_arch,
            )
            # Generated views meet the views gate's rules like any other Builder view.
            await search_view[0].check_as_the_view_gate_would()
            created.append("search_view")

        # Get or create ModelRegistry entry (needed for action)
        model_reg = await get_model("ModelRegistry").filter(model=self.name).first()
        if not model_reg:
            model_reg = await get_model("ModelRegistry").create(
                name=self.name,
                model=self.name,
                module="custom",
                table_name=self.technical_name,
                display_name=self.display_name,
            )

        # Create WindowAction
        if generate_action:
            # Build modes based on what views were created
            modes = []
            if generate_list:
                modes.append("List")
            if generate_form:
                modes.append("Form")
            modes_str = ", ".join(modes) if modes else "List, Form"

            action = await get_model("WindowAction").create(
                name=self.display_name,
                identifier=f"{self.technical_name}_action",
                model=model_reg,
                module="custom",
                search_view=search_view,
                modes=modes_str,
            )

            # Link views to action
            view_links = []
            if list_view:
                view_links.append(["link", list_view.id])
            if form_view:
                view_links.append(["link", form_view.id])
            if view_links:
                await action.update(views=view_links)

            created.append("action")

        # Create UiMenu (requires action)
        if generate_menu and action:
            if self.parent_menu:
                # Child menu under parent
                await get_model("UiMenu").create(
                    name=self.display_name,
                    identifier=f"{self.technical_name}_menu",
                    parent=self.parent_menu,
                    action=action,
                    sequence=self.menu_sequence or 10,
                    icon=self.icon or "Box",
                    module="custom",
                )
            else:
                # Root menu (no parent)
                await get_model("UiMenu").create(
                    name=self.display_name,
                    identifier=f"{self.technical_name}_menu",
                    action=action,
                    sequence=self.menu_sequence or 10,
                    icon=self.icon or "Box",
                    menu_color=self.menu_color or "#6366F1",
                    module="custom",
                )
            created.append("menu")

        # Create default access rights
        await self._create_default_access(model_reg)

        # Notify all connected clients to reload permissions
        from fullfinity.engine.websocket import broadcast_permissions_update

        await broadcast_permissions_update()

        return {
            "action_id": action.id if action else None,
            "action_identifier": action.identifier if action else None,
            "created": created,
        }

    async def _generate_list_view_arch(self):
        """Generate default list view architecture."""
        fields = sorted(self.custom_fields or [], key=lambda f: f.sequence)

        content = []
        for field in fields[:10]:  # Limit columns in list
            content.append(
                {
                    "type": "field",
                    "name": field.name,
                    # No widget where the type has a list default (engine/default_widgets.py);
                    # a type with none (a File, a OneToMany) shows as text rather than empty.
                    "properties": (
                        {}
                        if default_widgets.list_widget({"type": field.field_type})
                        else {"widget": "Text"}
                    ),
                }
            )

        root = {"editable": False, "content": content}
        # A `sequence` field is the rows' order: the list draws it as drag handles, never as a
        # number column (the views gate's rule) — so the list declares it reorderable.
        if any(field.name == "sequence" for field in fields):
            root["reorderable"] = "sequence"
        return [root]

    async def _generate_form_view_arch(self):
        """Generate default form view architecture."""
        fields = sorted(self.custom_fields or [], key=lambda f: f.sequence)

        # Separate regular fields from O2M fields. A `sequence` field is never a form input —
        # it is the record's position, set by dragging in its list.
        regular_fields = [f for f in fields if f.field_type != "OneToMany" and f.name != "sequence"]
        o2m_fields = [f for f in fields if f.field_type == "OneToMany"]

        arch = []

        # Two columns, each stacking its own fields — the first half on the left, the rest on
        # the right — so the form reads down a column like every hand-written one, rather than
        # zigzagging left-right through rows of single-field columns.
        #
        # No `label`: a custom field's label IS its description, which the form already shows.
        # Repeating it also pinned the caption, so a deprecated field kept its plain label
        # instead of the "(Deprecated)" its description carries.
        if regular_fields:
            half = (len(regular_fields) + 1) // 2
            columns = [
                {
                    "type": "column",
                    "span": 6,
                    "content": [{"type": "field", "name": field.name} for field in part],
                }
                for part in (regular_fields[:half], regular_fields[half:])
                if part
            ]
            arch.append(
                {
                    "type": "fieldset",
                    "title": "Details",
                    "anchor": "details",
                    "content": [{"type": "row", "content": columns}],
                }
            )

        # Add O2M fields as separate accordions (full width with List widget). Each targetable
        # container carries a stable anchor so the generated view passes the inheritance-stability
        # gate and can be extended by anchor (see VIEW_INHERITANCE_STABILITY_SCOPE.md).
        for field in o2m_fields:
            arch.append(
                {
                    "type": "accordion",
                    "title": field.label,
                    "anchor": f"o2m_{field.name}",
                    "defaultOpen": True,
                    "content": [
                        # No `widget:` — a OneToMany's default IS the embedded List.
                        {"type": "field", "name": field.name, "properties": {"editable": True}}
                    ],
                }
            )

        return arch

    async def _generate_search_view_arch(self):
        """Generate default search view architecture."""
        fields = sorted(self.custom_fields or [], key=lambda f: f.sequence)
        arch = []

        for field in fields:
            if field.field_type in ("Selection", "Boolean", "ManyToOne"):
                arch.append(
                    {
                        "type": "filter" if field.field_type == "Boolean" else "group",
                        "identifier": f"filter_{field.name}",
                        "name": field.name,
                        "description": field.label,
                    }
                )

        return arch

    async def _create_default_access(self, model_reg):
        """Create default access rights for this custom model."""
        env = env_ctx.get()

        # Admin group (core_admin) - full access
        admin_group = await get_model("Group").filter(identifier="core_admin").first()
        if admin_group:
            await get_model("ModelAccess").create(
                name=f"access_{self.technical_name}_admin",
                identifier=f"access_{self.technical_name}_admin",
                model=model_reg,
                group=admin_group,
                read_perm=True,
                write_perm=True,
                create_perm=True,
                delete_perm=True,
                module="custom",
            )

        # Internal users (core_internal) can READ a new model's records; creating, editing and
        # deleting them is the administrators' until someone grants more in the Builder's
        # Access Rights. A new table should not open write/delete to every employee by default.
        internal_group = await get_model("Group").filter(identifier="core_internal").first()
        if internal_group:
            await get_model("ModelAccess").create(
                name=f"access_{self.technical_name}_internal",
                identifier=f"access_{self.technical_name}_internal",
                model=model_reg,
                group=internal_group,
                read_perm=True,
                write_perm=False,
                create_perm=False,
                delete_perm=False,
                module="custom",
            )


class CustomField(Model):
    """
    User-defined custom field. Can belong to a CustomModel or extend
    an existing Python-defined model.
    """

    _verbose_name = "Custom Field"

    name = Char(max_length=63, required=True, description="Field Name")
    # Technical name is auto-derived with a reserved `cf_` prefix (the field analog of the
    # `cm_` custom-model prefix) so it can NEVER collide with a base/first-party field on the
    # same model — now OR in a future release. Users never type it; they set `label`. First-party
    # code is forbidden from using the `cf_` prefix (enforced by a gate test), which is what makes
    # the reservation a guarantee rather than point-in-time luck.
    CUSTOM_FIELD_PREFIX = "cf_"

    # Either custom_model OR target_model is set (not both)
    custom_model = ManyToOne("CustomModel", related_name="custom_fields", on_delete="CASCADE")
    # For adding fields to existing built-in models
    target_model = ManyToOne(
        "ModelRegistry", related_name="custom_fields", on_delete="CASCADE", description="Target Model"
    )

    label = Char(max_length=255, required=True, description="Label")
    field_type = Selection(
        choices=[
            "Char",
            "Text",
            "Integer",
            "BigInt",
            "Float",
            "Boolean",
            "Monetary",
            "Date",
            "Datetime",
            "Selection",
            "JSON",
            "ManyToOne",
            "OneToOne",
            "OneToMany",
            "ManyToMany",
            "File",
            "Binary",
        ],
        required=True,
        max_length=50,
        description="Field Type",
    )

    # Type-specific options
    max_length = Integer(default=255, description="Max Length")
    min_value = Float(nullable=True, description="Minimum Value")
    max_value = Float(nullable=True, description="Maximum Value")
    precision = Integer(default=2, description="Decimal Precision")
    selection_options = JSON(description="Selection Choices")  # ["Draft", "In Progress", "Done"]
    related_model = Char(max_length=255, description="Related Model")  # For ManyToOne/ManyToMany
    related_name = Char(max_length=255, description="Related Name")
    on_delete = Selection(
        choices=["SET NULL", "CASCADE", "RESTRICT"], default="SET NULL", max_length=20, description="On Delete"
    )

    # Common options
    required = Boolean(default=False, description="Required")
    readonly = Boolean(default=False, description="Read Only")
    default_value = Char(max_length=255, description="Default Value")
    hint = Text(description="Hint")
    index = Boolean(default=False, description="Create Index")
    sequence = Integer(default=10, description="Sequence")
    # `active` is the engine's universal record-archive flag (present on every model; it is NOT
    # removable — see env.py "active always exists on all models"). It deliberately does NOT
    # control field registration: field composition ignores it (see env._load_custom_models /
    # _load_custom_fields_for_existing_models), so archiving a field record can never silently
    # de-register it and break references. Field retirement is `deprecated`, below.
    active = Boolean(default=True)
    # The SAFE, reversible "stop using this field" state — the only field-retirement control.
    # A deprecated field STAYS in the registry and fully resolvable, so every reference to it
    # (Q-expressions, record rules, reports, automations) keeps working and nothing hard-fails.
    # The composition instead neutralises it: never required (else a hidden field makes record
    # creation unsatisfiable — the custom column is nullable, so this is metadata-only, no DDL),
    # read-only (no new writes into a retired field), relabelled "(Deprecated)", and gated out
    # of the "add field" palette. Hard delete (guarded by a reference scan) stays the
    # destructive terminal step; the column data is untouched by deprecation either way.
    deprecated = Boolean(default=False, description="Deprecated")

    async def _owner_model_name(self) -> str | None:
        """The class name of the model this field is added to."""
        if self.custom_model:
            await self.fetch_related("custom_model")
            return self.custom_model.name
        if self.target_model:
            await self.fetch_related("target_model")
            return self.target_model.model
        return None

    @Model.validate("name", "field_type", "target_model", "custom_model")
    async def check_field_name_unique(self):
        """A custom field must have storage of its own.

        Two fields on one model by the same name (or the same column: a Char `owner_id`
        beside a ManyToOne `owner`) would share a column, and so would a field named after
        one of the columns every custom table is created with (`active`, `company_id`, …) —
        and deleting such a field DROPS the column the other one still uses.
        """
        if not self.name:
            return
        column = self._storage_column_name()
        if self.name in _RESERVED_FIELD_NAMES or (column and column in _RESERVED_COLUMNS):
            raise UserError(t(
                "\u201c{label}\u201d can't use that name: it belongs to a field every record already has.",
                label=self.label or self.name,
            ))

        CustomField = get_model("CustomField")
        siblings = CustomField.filter(
            custom_model=self.custom_model.id if self.custom_model else None,
            target_model=self.target_model.id if self.target_model else None,
        ).include_archived()
        if self.id:
            siblings = siblings.filter(id__neq=self.id)
        for other in await siblings.all():
            other_column = other._storage_column_name()
            if other.name == self.name or (column and other_column == column):
                raise UserError(t(
                    "\u201c{label}\u201d can't use that name: \u201c{other}\u201d already does.",
                    label=self.label or self.name, other=other.label,
                ))

        if self.target_model:
            await self.fetch_related("target_model")
            # A field the model itself defines in code.
            existing = await get_model("Field").filter(
                model=self.target_model.id, name=self.name, module__neq="custom"
            ).first()
            if existing:
                raise UserError(t(
                    "\u201c{label}\u201d can't use that name: {model} already has a field by it.",
                    label=self.label or self.name, model=self.target_model.display_name,
                ))

    @Model.validate("field_type", "related_model", "related_name")
    async def check_relation(self):
        """A relation must point at a real model, and a one-to-many needs the many-to-one on
        that model which links its records back here — that link IS its storage."""
        if self.field_type not in ("ManyToOne", "OneToOne", "ManyToMany", "OneToMany"):
            return
        from fullfinity.engine.reference_surfaces import LiveSchema

        env = env_ctx.get()
        schema = LiveSchema(env)
        if not self.related_model or not schema.has_model(self.related_model):
            raise ValidationError(t("Choose the model this field links to."))
        if self.field_type != "OneToMany":
            return
        owner = await self._owner_model_name()
        link = (schema.fields_of(self.related_model) or {}).get(self.related_name or "")
        if not link or link.get("type") != "ManyToOne" or link.get("related_model") != owner:
            raise ValidationError(t(
                "Choose the field on the linked model that points back to this one. "
                "Add a link field there first if it has none."
            ))

    @Model.validate("name")
    async def check_field_name_format(self):
        """Ensure field name follows conventions.

        New fields are `cf_`-prefixed (derived in `create`). Legacy pre-prefix names are still
        accepted here so updating an existing custom field (e.g. widening `max_length`) doesn't
        fail before the back-migration carries it to `cf_`; the `cf_` guarantee for *new* fields
        comes from `create`, not from a hard reject here.
        """
        import re

        if not self.name:
            return
        # `cf_<name>` (new) or a bare legacy name (pre-migration) — both lowercase alnum/underscore.
        if not re.match(r"^[a-z][a-z0-9_]*$", self.name):
            raise UserError(t(
                "A field's name can only contain lowercase letters, numbers and underscores, and must start with a letter."
            ))

    @Model.validate("field_type", "selection_options", "max_length")
    async def check_selection_options(self):
        """A dropdown needs its options, written the way users read them.

        A Selection is composed straight from `selection_options`, so an empty list (or one the
        Selection field refuses: identifier-shaped "in_progress" instead of "In Progress") would
        not just leave a useless dropdown — it would fail to compose and take the model's cache
        rebuild down with it. Refused here, at the save, with the options named."""
        if self.field_type != "Selection":
            return
        options = self.selection_options
        if isinstance(options, str):
            import json

            try:
                options = json.loads(options)
            except ValueError:
                options = None
        if not isinstance(options, list) or not options:
            raise ValidationError(t("A dropdown field needs at least one option."))
        if any(not isinstance(o, str) or not o.strip() or o != o.strip() for o in options):
            raise ValidationError(t("Each dropdown option needs text, with no leading or trailing spaces."))
        repeated = sorted({o for o in options if options.count(o) > 1})
        if repeated:
            raise ValidationError(t(
                "Each dropdown option must be different: {options}",
                options=summarize_list(repeated, limit=3, separator=", "),
            ))
        shaped = identifier_shaped_choices(options)
        if shaped:
            raise ValidationError(t(
                "Write options the way people read them (\"In Progress\", not \"in_progress\"): {options}",
                options=summarize_list(shaped, limit=3, separator=", "),
            ))
        longest = max(len(o) for o in options)
        if longest > (self.max_length or 255):
            raise ValidationError(t(
                "An option is {length} characters long; options may be at most {limit}.",
                length=longest, limit=self.max_length or 255,
            ))

    @Model.validate("custom_model", "target_model")
    async def check_model_exclusive(self):
        """Ensure either custom_model or target_model is set, not both."""
        if self.custom_model and self.target_model:
            raise UserError(t("A field belongs to one model. Choose either a custom model or an existing one."))
        if not self.custom_model and not self.target_model:
            raise UserError(t("Choose the model to add the field to."))

    @classmethod
    def _slug(cls, source: str) -> str:
        """A lowercase snake identifier from arbitrary text; strips any leading `cf_` so
        re-deriving an already-prefixed source never yields `cf_cf_`."""
        import re

        slug = re.sub(r"[^a-zA-Z0-9]+", "_", source or "").lower().strip("_")
        return re.sub(rf"^{cls.CUSTOM_FIELD_PREFIX}+", "", slug)

    async def _free_reverse_name(cls, vals) -> str:
        """A reverse-accessor name not yet used on the related model: `<owner>_<field>`,
        suffixed `_2`, `_3`… when taken."""
        from fullfinity.engine.reference_surfaces import LiveSchema

        env = env_ctx.get()
        owner = None
        if vals.get("custom_model"):
            cm = await get_model("CustomModel").filter(id=vals["custom_model"]).include_archived().first()
            owner = cm.technical_name.removeprefix("cm_") if cm else None
        elif vals.get("target_model"):
            reg = await get_model("ModelRegistry").filter(id=vals["target_model"]).first()
            owner = reg.table_name if reg else None
        base = cls._slug(f"{owner or 'custom'}_{vals.get('name') or ''}") or "custom_link"
        taken = set(LiveSchema(env).fields_of(vals.get("related_model")) or {})
        name, n = base, 2
        while name in taken:
            name, n = f"{base}_{n}", n + 1
        return name

    @classmethod
    def _derive_field_name(cls, vals) -> str:
        """Reserved `cf_<slug>` technical name for a base-model custom field: the name the user
        typed, prefixed (falling back to the label when no name was given). The typed name is
        what they asked for — it is namespaced, never replaced by something derived from the
        label. The Builder shows this exact result before saving; the cases it is checked
        against are `tests/cf_name_cases.json`, shared with the frontend's copy of the rule."""
        slug = cls._slug(vals.get("name") or vals.get("label") or "")
        return f"{cls.CUSTOM_FIELD_PREFIX}{slug}" if slug else cls.CUSTOM_FIELD_PREFIX.rstrip("_")

    @classmethod
    def _resulting_name(cls, vals) -> str:
        """The technical name a new custom field is saved under — the one answer to it.

        A base-model (target_model) field is namespaced `cf_<typed name>` so it can't collide
        with a field a future release adds; a custom-MODEL field lives in its own `cm_` table and
        keeps the name as typed (or a slug of the label when none was typed)."""
        name = vals.get("name")
        if vals.get("target_model"):
            if name and name.startswith(cls.CUSTOM_FIELD_PREFIX):
                return name
            return cls._derive_field_name(vals)
        return name or cls._slug(vals.get("label") or "")

    async def create(cls, records):
        """Create custom field and add column to database table."""
        from fullfinity.engine.logging import logger

        # Reserve the `cf_` namespace for base-model (target_model) custom fields: they become a
        # real column on the base table, so a bare name could collide with a field a future
        # release adds. Deriving the technical name with the prefix makes that impossible. A
        # custom-MODEL field lives in an isolated `cm_` table (no first-party fields to collide
        # with), so it keeps its bare name. (Existing pre-prefix base-model fields are carried to
        # `cf_` by the back-migration; the format validator tolerates them until then.)
        for record in records:
            # DERIVED: the namespaced form of the name asked for (see `_resulting_name`).
            record["name"] = cls._resulting_name(record)
            # DEFAULT: the reverse accessor a relation adds to the model it points at. Left
            # blank, the engine falls back to the owner's lowercased class name and silently
            # skips it when that name is taken — so a second link from the same model got no
            # reverse at all. Derive one that is free.
            if record.get("field_type") in ("ManyToOne", "OneToOne", "ManyToMany") and not record.get("related_name"):
                record["related_name"] = await cls._free_reverse_name(record)

        result = await super().create(records)
        env = env_ctx.get()

        for instance in result:
            cm_id = instance.custom_model_id
            tm_id = instance.target_model_id
            if cm_id:
                # Field on custom model - add column to custom table
                await instance.fetch_related("custom_model")
                logger.info(
                    f"CustomField.create: custom_model={instance.custom_model}, technical_name={instance.custom_model.technical_name}"
                )
                await instance._add_column_to_table(instance.custom_model.technical_name)
            elif tm_id:
                # Field on existing model - add column to existing table
                await instance.fetch_related("target_model")
                logger.info(
                    f"CustomField.create: target_model={instance.target_model}, table_name={instance.target_model.table_name}"
                )
                await instance._add_column_to_table(instance.target_model.table_name)

        # Rebuild model cache
        await env.build_caches(clear_cache=True)

        return result

    async def action_deprecate(self):
        """Retire the field without breaking anything that names it: it stays resolvable (views,
        reports, rules and automations keep working), but is hidden, read-only and labelled
        "(Deprecated)". Reversible, so it needs none of the reference checks a delete runs."""
        for record in self:
            await record.update(deprecated=True)

    async def action_restore(self):
        """Bring a deprecated field back into use."""
        for record in self:
            await record.update(deprecated=False)

    async def update(cls, records, **vals):
        """Update a custom field.

        `name` and `field_type` are **immutable after creation** — changing
        either would require migrating the underlying column (rename, or full
        type conversion), which is out of scope. Both are rejected here so the
        contract holds for every caller, not just the HTTP route. To change a
        field's type, delete it and recreate it.

        A grown `max_length` (Char/Selection) widens the VARCHAR column in place,
        which is the one safe, lossless column migration.
        """
        # The cf_ back-migration is the one sanctioned renamer of a field's technical name
        # (carrying a legacy field into the reserved namespace); it sets this context flag.
        cf_migration = any(record.ctx.get("cf_migration") for record in records)
        for record in records:
            if "field_type" in vals and vals["field_type"] != record.field_type:
                raise UserError(
                    t(
                        "The type of \u201c{label}\u201d can't be changed after it is created. "
                        "Delete the field and add it again with the new type.",
                        label=record.label,
                    )
                )
            if "name" in vals and vals["name"] != record.name and not cf_migration:
                raise UserError(
                    t(
                        "The name of \u201c{label}\u201d can't be changed after it is created. "
                        "Change its label instead.",
                        label=record.label,
                    )
                )

        # A dropdown option can't be taken away while records hold it: they would keep a value
        # the field no longer offers, which the form can't show or set back.
        if "selection_options" in vals:
            import json

            new_options = vals["selection_options"]
            if isinstance(new_options, str):
                new_options = json.loads(new_options)
            env = env_ctx.get()
            for record in records:
                if record.field_type != "Selection":
                    continue
                old_options = record.selection_options or []
                if isinstance(old_options, str):
                    old_options = json.loads(old_options)
                removed = [o for o in old_options if o not in (new_options or [])]
                table_name = await record._resolve_table_name()
                if not removed or not table_name:
                    continue
                rows = await env.conn.fetch(
                    f'SELECT DISTINCT "{record._storage_column_name()}" AS value FROM "{table_name}" '
                    f'WHERE "{record._storage_column_name()}" = ANY($1::text[])',
                    removed,
                )
                in_use = [row["value"] for row in rows]
                if in_use:
                    raise UserError(t(
                        "Some records still use {options}. Change those records first, then remove the option.",
                        options=summarize_list(in_use, limit=3, separator=", "),
                    ))

        # Capture VARCHAR columns that need widening (compare before vals apply).
        widen = []  # list of (table_name, column_name, new_length)
        if "max_length" in vals:
            for record in records:
                if record.field_type not in ("Char", "Selection"):
                    continue
                old_len = record.max_length or 255
                new_len = vals["max_length"] or 255
                if new_len > old_len:
                    table_name = await record._resolve_table_name()
                    if table_name:
                        widen.append((table_name, record._storage_column_name(), new_len))

        result = await super().update(records, **vals)

        env = env_ctx.get()

        # Apply column widening (additive — never narrows, never loses data).
        # On the REQUEST's connection: this same update may already have read the table (the
        # dropdown-option guard), and a second connection would wait on that lock.
        if widen:
            await _bounded_lock_wait(env)
            for table_name, column_name, new_len in widen:
                await env.db_manager.execute_ddl(
                    env.conn, f'ALTER TABLE "{table_name}" ALTER COLUMN "{column_name}" TYPE VARCHAR({new_len})'
                )

        # Rebuild model cache
        await env.build_caches(clear_cache=True)

        return result

    def _is_fk_field(self) -> bool:
        """ManyToOne/OneToOne are stored in a `<name>_id` INTEGER FK column."""
        return self.field_type in ("ManyToOne", "OneToOne")

    def _storage_column_name(self) -> str | None:
        """Name of the column backing this field on its own table.

        Returns None for field types that own no column here:
        OneToMany (reverse relation) and ManyToMany (junction table).
        """
        if self.field_type in ("OneToMany", "ManyToMany"):
            return None
        return f"{self.name}_id" if self._is_fk_field() else self.name

    def _m2m_through_table_name(self) -> str:
        """Junction-table name for a ManyToMany field.

        Must match the name the runtime loader derives for the same field
        (see env._create_field_instance_from_db) so the ORM and this DDL agree.
        """
        return f"FkCustom{self.id}_{self.name.title()}"

    async def _add_column_to_table(self, table_name: str):
        """Create the column (or junction table) backing this field.

        Mirrors the engine's own DDL conventions (db.py `map_field_type` /
        `_generate_create_m2m_table_query`) so runtime-added custom fields are
        readable by the ORM:
          - ManyToOne/OneToOne live in a `<name>_id` INTEGER FK column.
          - ManyToMany owns no column here; it gets a junction table.
          - OneToMany is a reverse relation and owns no storage at all.

        Uses a separate connection with immediate commit so the column is visible
        to subsequent operations.
        """
        from fullfinity.engine.logging import logger

        env = env_ctx.get()

        # Relational fields without a column on this table.
        if self.field_type == "ManyToMany":
            await self._ensure_m2m_through_table(table_name)
            return
        if self.field_type == "OneToMany":
            return

        column_type = self._get_sql_type()
        if column_type is None:
            logger.warning(
                f"CustomField '{self.name}' (type '{self.field_type}') has no SQL "
                f"column type; skipping column creation on '{table_name}'"
            )
            return

        column_name = self._storage_column_name()

        logger.info(f"Adding column '{column_name}' to table '{table_name}'")

        # Use a separate connection for DDL operations
        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as ddl_conn:
            # Never wait indefinitely on a lock (this connection is not the request's).
            await ddl_conn.execute("SET lock_timeout = '10s'")
            # Check if column already exists
            check_query = """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = $1 AND column_name = $2
            """
            existing = await ddl_conn.fetch(check_query, table_name, column_name)
            if existing and self.custom_model_id and column_name == "name":
                # Every custom table is created with its `name` column (the display name the
                # loader guarantees), and records already hold names in it. The Name field
                # ADOPTS that column — replacing it would drop every record's name.
                return
            if existing:
                # check_field_name_unique has already refused every name that belongs to
                # something — an engine column, a field the model defines in code, another
                # custom field — so a column still here has no owner: left over from a create
                # that was rolled back (this DDL commits on its own connection). It may have
                # another type, so an EMPTY one is replaced; one holding data is never dropped.
                has_data = await ddl_conn.fetchval(
                    f'SELECT EXISTS (SELECT 1 FROM "{table_name}" WHERE "{column_name}" IS NOT NULL)'
                )
                if has_data:
                    raise UserError(t(
                        "\u201c{label}\u201d can't be added: this model already holds data under that "
                        "name from an earlier field. Choose a different name.",
                        label=self.label or self.name,
                    ))
                logger.warning(f"Replacing unowned empty leftover column '{table_name}.{column_name}'")
                await env.db_manager.execute_ddl(ddl_conn, f'ALTER TABLE "{table_name}" DROP COLUMN "{column_name}"')

            # Build ALTER TABLE query
            query = f'ALTER TABLE "{table_name}" ADD COLUMN "{column_name}" {column_type}'

            # Add foreign key constraint for ManyToOne / OneToOne
            if self._is_fk_field() and self.related_model:
                # Get the related model's table name
                related_reg = await get_model("ModelRegistry").filter(model=self.related_model).first()
                if related_reg:
                    unique = " UNIQUE" if self.field_type == "OneToOne" else ""
                    query = (
                        f'ALTER TABLE "{table_name}" '
                        f'ADD COLUMN "{column_name}" INTEGER{unique} '
                        f'REFERENCES "{related_reg.table_name}"(id) '
                        f"ON DELETE {self.on_delete or 'SET NULL'}"
                    )

            logger.info(f"Executing: {query}")
            await env.db_manager.execute_ddl(ddl_conn, query)
            logger.info(f"Successfully added column '{column_name}' to table '{table_name}'")

            # Create index if requested
            if self.index:
                index_query = (
                    f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{column_name}" ON "{table_name}" ("{column_name}")'
                )
                await env.db_manager.execute_ddl(ddl_conn, index_query)

    async def _ensure_m2m_through_table(self, source_table: str):
        """Create the junction table backing a ManyToMany field.

        Layout mirrors the engine's `_generate_create_m2m_table_query`
        (`<source>_id` / `<target>_id` FK columns, UNIQUE pair, two indexes) and
        the table name matches the loader's, so the auto-generated startup DDL and
        this runtime DDL converge on the same table (both `IF NOT EXISTS`).
        """
        from fullfinity.engine.logging import logger

        if not self.related_model:
            logger.warning(f"ManyToMany field '{self.name}' has no related_model; skipping junction table")
            return

        related_reg = await get_model("ModelRegistry").filter(model=self.related_model).first()
        if not related_reg:
            logger.warning(
                f"ManyToMany field '{self.name}' related_model '{self.related_model}' "
                f"not found; skipping junction table"
            )
            return

        target_table = related_reg.table_name
        through_table = self._m2m_through_table_name()
        source_col = f"{source_table}_id"
        target_col = f"{target_table}_id"

        env = env_ctx.get()
        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as ddl_conn:
            # Never wait indefinitely on a lock (this connection is not the request's).
            await ddl_conn.execute("SET lock_timeout = '10s'")
            logger.info(f"Creating M2M junction table '{through_table}'")
            await env.db_manager.execute_ddl(ddl_conn, f'''
                CREATE TABLE IF NOT EXISTS "{through_table}" (
                    "{source_col}" {FK_SQL_TYPE} REFERENCES "{source_table}"(id) ON DELETE CASCADE,
                    "{target_col}" {FK_SQL_TYPE} REFERENCES "{target_table}"(id) ON DELETE CASCADE,
                    UNIQUE ("{source_col}", "{target_col}")
                )
            ''')
            await ddl_conn.execute(
                f'CREATE INDEX IF NOT EXISTS "idx_{through_table}_{source_col}" ON "{through_table}" ("{source_col}")'
            )
            await ddl_conn.execute(
                f'CREATE INDEX IF NOT EXISTS "idx_{through_table}_{target_col}" ON "{through_table}" ("{target_col}")'
            )

    def _get_sql_type(self) -> str | None:
        """SQL column type for this field, mirroring the engine's `map_field_type`.

        Returns None for field types that own no column on the table
        (OneToMany reverse relations and ManyToMany junctions).
        """
        type_map = {
            "Char": f"VARCHAR({self.max_length or 255})",
            "Text": "TEXT",
            "Integer": "INTEGER",
            "BigInt": "BIGINT",
            "Float": "DOUBLE PRECISION",
            "Boolean": "BOOLEAN DEFAULT FALSE",
            "Monetary": "NUMERIC",
            "Date": "DATE",
            "Datetime": "TIMESTAMP",
            "Selection": f"VARCHAR({self.max_length or 255})",
            "JSON": "JSONB",
            "ManyToOne": FK_SQL_TYPE,  # FK column handled in _add_column_to_table
            "OneToOne": FK_SQL_TYPE,  # FK column handled in _add_column_to_table
            "File": FK_SQL_TYPE,  # references attachment id (matches id column width)
            "Binary": "BYTEA",
            "OneToMany": None,  # reverse relation, no column
            "ManyToMany": None,  # junction table, no column
        }
        return type_map.get(self.field_type, "VARCHAR(255)")

    async def _resolve_table_name(self) -> str | None:
        """Table the field's storage lives on: the custom model's table, or the
        target built-in model's table. None if neither side is set."""
        if self.target_model_id:
            await self.fetch_related("target_model")
            return self.target_model.table_name
        if self.custom_model_id:
            await self.fetch_related("custom_model")
            return self.custom_model.technical_name
        return None

    async def delete(cls, records):
        """Delete custom fields and their storage — refused while anything still uses them.

        Every stored reference to the field (views of its model that show it, record rules,
        filters, automations, report bodies…) is checked first; a field still in use is
        refused with what uses it, and deprecating it is the non-destructive alternative.
        The column (or junction table) is dropped LAST, once the records are gone: DDL runs
        on its own connection and can't roll back with the request.
        """
        env = env_ctx.get()

        plan = []
        for record in records:
            if record.custom_model_id and record.name == "name":
                # The model's display name: every reference, picker and title shows it, and
                # the loader would put the field straight back without its storage.
                raise UserError(t("A model's Name field can't be deleted. Rename its label instead."))
            model_name = await record._owner_model_name()
            if model_name:
                uses = await _uses_that_would_break(model_name, record.name)
                _refuse_if_used(t("The field \u201c{label}\u201d", label=record.label), uses)
            plan.append((record, await record._resolve_table_name()))

        result = await super().delete(records)

        for record, table_name in plan:
            if table_name:
                await record._drop_field_storage(table_name)

        # Rebuild model cache
        await env.build_caches(clear_cache=True)

        return result

    async def _drop_field_storage(self, table_name: str):
        """Drop the storage backing this field, symmetric with creation.

        ManyToMany drops its junction table; OneToMany owns nothing; everything
        else drops its column (FKs use the `<name>_id` column name).
        """
        # In the REQUEST's transaction, like _drop_custom_table: atomic with the record
        # delete, and no cross-connection wait on locks this request already holds.
        env = env_ctx.get()
        await _bounded_lock_wait(env)
        if self.field_type == "ManyToMany":
            await env.db_manager.execute_ddl(env.conn, f'DROP TABLE IF EXISTS "{self._m2m_through_table_name()}"')
            return
        column_name = self._storage_column_name()
        if column_name is None:
            return  # OneToMany: reverse relation, no storage to drop
        await env.db_manager.execute_ddl(env.conn, f'ALTER TABLE "{table_name}" DROP COLUMN IF EXISTS "{column_name}"')


class FkCustomModelMenu(Model):
    """Junction table for CustomModel parent menu relationship."""

    _api_doc = False  # internal junction table — not part of the public API surface
    # Declared, because nothing infers it here: the engine stamps `_is_through_table` on a
    # model named as some ManyToMany's `through=`, and no relation names this one — it is
    # written and read directly. Without the flag it reads as an ordinary model and gets
    # offered as one (the assistant listed `FkCustomModelMenu` among the things a user
    # could ask questions about).
    _is_through_table = True

    custom_model = ManyToOne("CustomModel", related_name="menu_relations", on_delete="CASCADE")
    menu = ManyToOne("UiMenu", related_name="custom_model_relations", on_delete="CASCADE")
