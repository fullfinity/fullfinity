from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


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

    @Model.validate("name")
    async def check_model_name_unique(self):
        """Ensure model name doesn't conflict with Python-defined models."""
        env = env_ctx.get()
        # Check against Python-defined models in registry
        existing = await get_model("ModelRegistry").filter(model=self.name, module__neq="custom").first()
        if existing:
            raise UserError(f"Model name '{self.name}' is already used by module '{existing.module}'")

    @Model.validate("technical_name")
    async def check_technical_name_format(self):
        """Ensure technical name follows conventions."""
        import re

        if not self.technical_name:
            return
        # Must start with cm_ and be lowercase alphanumeric with underscores
        if not re.match(r"^cm_[a-z][a-z0-9_]*$", self.technical_name):
            raise UserError(
                "Technical name must start with 'cm_' and contain only lowercase letters, numbers, and underscores"
            )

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
        return result

    async def update(cls, records, **vals):
        """Update custom model. Handles technical_name regeneration if name changes."""
        from fullfinity.engine.logging import logger

        # Auto-generate technical_name if name changed and technical_name not provided
        if "name" in vals and "technical_name" not in vals:
            vals["technical_name"] = await cls._generate_technical_name(vals["name"])
            logger.info(f"CustomModel.update: regenerated technical_name={vals['technical_name']}")

        result = await super().update(records, **vals)

        # Rebuild model cache
        env = env_ctx.get()
        await env.build_caches(clear_cache=True)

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
            # Check if table exists
            check_query = """
                SELECT EXISTS (
                    SELECT FROM information_schema.tables
                    WHERE table_name = $1
                )
            """
            exists = await ddl_conn.fetchval(check_query, self.technical_name)

            if exists:
                logger.info(f"Table '{self.technical_name}' already exists")
                return

            # Create the table - always include active column (archivable is behavioral only)
            query = f'''
                CREATE TABLE "{self.technical_name}" (
                    id SERIAL PRIMARY KEY,
                    identifier VARCHAR(255),
                    active BOOLEAN DEFAULT TRUE,
                    company_id INTEGER REFERENCES company(id),
                    created_by_id INTEGER REFERENCES sysuser(id),
                    updated_by_id INTEGER REFERENCES sysuser(id),
                    created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            '''
            logger.info(f"Creating custom table: {self.technical_name}")
            await ddl_conn.execute(query)
            logger.info(f"Successfully created table: {self.technical_name}")

    async def _migrate_custom_table(self):
        """Migrate the custom table when fields are added/modified."""
        # This will be called when custom fields are added
        # The actual migration is handled by CustomField.save()
        pass

    async def _drop_custom_table(self):
        """Drop the database table for this custom model."""
        env = env_ctx.get()
        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as ddl_conn:
            await ddl_conn.execute(f'DROP TABLE IF EXISTS "{self.technical_name}" CASCADE')

    async def delete(cls, records):
        """Clean up everything when custom model is deleted."""
        env = env_ctx.get()

        for record in records:
            identifier_prefix = record.technical_name

            # 1. Drop the custom table
            await record._drop_custom_table()

            # 2. Delete generated views, actions, menus
            views = await get_model("UiView").filter(identifier__startswith=identifier_prefix).all()
            for view in views:
                await view.delete()

            actions = await get_model("WindowAction").filter(identifier__startswith=identifier_prefix).all()
            for action in actions:
                await action.delete()

            menus = await get_model("UiMenu").filter(identifier__startswith=identifier_prefix).all()
            for menu in menus:
                await menu.delete()

            # 3. Delete ModelAccess records
            model_reg = await get_model("ModelRegistry").filter(model=record.name).first()
            if model_reg:
                access_records = await get_model("ModelAccess").filter(model=model_reg.id).all()
                for access in access_records:
                    await access.delete()
                await model_reg.delete()

            # 4. CustomField records deleted automatically via CASCADE

        # 5. Call parent delete
        result = await super().delete(records)

        # 6. Rebuild model cache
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
                default_view=list_view,
                search_view=search_view,
                modes=modes_str,
            )

            # Link views to action
            view_links = []
            if list_view:
                view_links.append(["L", list_view.id])
            if form_view:
                view_links.append(["L", form_view.id])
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
                    "properties": {"widget": self._get_widget_for_type(field.field_type, is_list=True)},
                }
            )

        return [{"editable": False, "content": content}]

    async def _generate_form_view_arch(self):
        """Generate default form view architecture."""
        fields = sorted(self.custom_fields or [], key=lambda f: f.sequence)

        # Separate regular fields from O2M fields
        regular_fields = [f for f in fields if f.field_type != "OneToMany"]
        o2m_fields = [f for f in fields if f.field_type == "OneToMany"]

        arch = []

        # Build rows for regular fields (2 per row)
        if regular_fields:
            rows = []
            i = 0
            while i < len(regular_fields):
                row_content = []
                # Add first field
                field = regular_fields[i]
                row_content.append(
                    {
                        "type": "column",
                        "span": 6,
                        "content": [
                            {
                                "type": "field",
                                "name": field.name,
                                "properties": {
                                    "widget": self._get_widget_for_type(field.field_type),
                                    "label": field.label,
                                },
                            }
                        ],
                    }
                )
                i += 1

                # Add second field if available
                if i < len(regular_fields):
                    field = regular_fields[i]
                    row_content.append(
                        {
                            "type": "column",
                            "span": 6,
                            "content": [
                                {
                                    "type": "field",
                                    "name": field.name,
                                    "properties": {
                                        "widget": self._get_widget_for_type(field.field_type),
                                        "label": field.label,
                                    },
                                }
                            ],
                        }
                    )
                    i += 1

                rows.append({"type": "row", "content": row_content})

            arch.append({"type": "fieldset", "title": "Details", "content": rows})

        # Add O2M fields as separate accordions (full width with List widget)
        for field in o2m_fields:
            arch.append(
                {
                    "type": "accordion",
                    "title": field.label,
                    "defaultOpen": True,
                    "content": [
                        {"type": "field", "name": field.name, "properties": {"widget": "List", "editable": True}}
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

    def _get_widget_for_type(self, field_type: str, is_list: bool = False) -> str:
        """Map field type to default widget."""
        if is_list:
            widget_map = {
                "Char": "Text",
                "Text": "Text",
                "Integer": "Text",
                "Float": "Text",
                "Boolean": "Checkbox",
                "Monetary": "Text",
                "Date": "Text",
                "Datetime": "Text",
                "Selection": "Badge",
                "ManyToOne": "Text",
                "ManyToMany": "Text",
                "OneToMany": "Text",
                "File": "Text",
            }
        else:
            widget_map = {
                "Char": "TextInput",
                "Text": "TextArea",
                "Integer": "NumberInput",
                "Float": "NumberInput",
                "Boolean": "Checkbox",
                "Monetary": "Monetary",
                "Date": "DatePicker",
                "Datetime": "DateTimePicker",
                "Selection": "SelectCombo",
                "ManyToOne": "DataCombo",
                "OneToOne": "DataCombo",
                "ManyToMany": "MultiCombo",
                "OneToMany": "List",
                "File": "FileUpload",
            }
        return widget_map.get(field_type, "TextInput")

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

        # Internal user group (core_internal) - full access for internal users
        internal_group = await get_model("Group").filter(identifier="core_internal").first()
        if internal_group:
            await get_model("ModelAccess").create(
                name=f"access_{self.technical_name}_internal",
                identifier=f"access_{self.technical_name}_internal",
                model=model_reg,
                group=internal_group,
                read_perm=True,
                write_perm=True,
                create_perm=True,
                delete_perm=True,
                module="custom",
            )


class CustomField(Model):
    """
    User-defined custom field. Can belong to a CustomModel or extend
    an existing Python-defined model.
    """

    _verbose_name = "Custom Field"

    name = Char(max_length=63, required=True, description="Field Name")
    # No prefix - validated against existing Python fields to prevent collision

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
    min_value = Float(description="Minimum Value")
    max_value = Float(description="Maximum Value")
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
    active = Boolean(default=True)

    @Model.validate("name", "target_model")
    async def check_field_name_unique(self):
        """Ensure field name doesn't conflict with Python-defined fields."""
        if not self.target_model:
            return  # Custom model fields don't need this check against Python fields

        await self.fetch_related("target_model")
        env = env_ctx.get()

        # Check against Python-defined fields
        existing = (
            await get_model("Field").filter(model=self.target_model.id, name=self.name, module__neq="custom").first()
        )
        if existing:
            raise UserError(f"Field name '{self.name}' is already used on {self.target_model.display_name}")

    @Model.validate("name")
    async def check_field_name_format(self):
        """Ensure field name follows conventions."""
        import re

        if not self.name:
            return
        # Must be lowercase alphanumeric with underscores, start with letter
        if not re.match(r"^[a-z][a-z0-9_]*$", self.name):
            raise UserError(
                "Field name must start with a lowercase letter and contain only lowercase letters, numbers, and underscores"
            )

    @Model.validate("custom_model", "target_model")
    async def check_model_exclusive(self):
        """Ensure either custom_model or target_model is set, not both."""
        if self.custom_model and self.target_model:
            raise UserError("A custom field can belong to either a custom model or an existing model, not both")
        if not self.custom_model and not self.target_model:
            raise UserError("A custom field must belong to either a custom model or an existing model")

    async def create(cls, records):
        """Create custom field and add column to database table."""
        from fullfinity.engine.logging import logger

        result = await super().create(records)
        env = env_ctx.get()

        for instance in result:
            cm_val = instance._data.get("custom_model")
            cm_id = cm_val.id if isinstance(cm_val, Model) else cm_val
            tm_val = instance._data.get("target_model")
            tm_id = tm_val.id if isinstance(tm_val, Model) else tm_val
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
        for record in records:
            if "field_type" in vals and vals["field_type"] != record.field_type:
                raise UserError(
                    f"A field's type cannot be changed after creation "
                    f"(field '{record.name}': {record.field_type} → {vals['field_type']}). "
                    f"Delete the field and recreate it with the new type."
                )
            if "name" in vals and vals["name"] != record.name:
                raise UserError(
                    f"A field's name cannot be changed after creation (field '{record.name}'). "
                    f"Delete the field and recreate it."
                )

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
        if widen:
            pool = await env.db_manager.get_pool(env.db_name)
            async with pool.acquire() as ddl_conn:
                for table_name, column_name, new_len in widen:
                    await ddl_conn.execute(
                        f'ALTER TABLE "{table_name}" ALTER COLUMN "{column_name}" TYPE VARCHAR({new_len})'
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
            # Check if column already exists
            check_query = """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = $1 AND column_name = $2
            """
            existing = await ddl_conn.fetch(check_query, table_name, column_name)
            if existing:
                logger.info(f"Column '{column_name}' already exists in table '{table_name}'")
                return  # Column already exists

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
            await ddl_conn.execute(query)
            logger.info(f"Successfully added column '{column_name}' to table '{table_name}'")

            # Create index if requested
            if self.index:
                index_query = (
                    f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{column_name}" ON "{table_name}" ("{column_name}")'
                )
                await ddl_conn.execute(index_query)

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
            logger.info(f"Creating M2M junction table '{through_table}'")
            await ddl_conn.execute(f'''
                CREATE TABLE IF NOT EXISTS "{through_table}" (
                    "{source_col}" INTEGER REFERENCES "{source_table}"(id) ON DELETE CASCADE,
                    "{target_col}" INTEGER REFERENCES "{target_table}"(id) ON DELETE CASCADE,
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
            "Float": "DOUBLE PRECISION",
            "Boolean": "BOOLEAN DEFAULT FALSE",
            "Monetary": "NUMERIC",
            "Date": "DATE",
            "Datetime": "TIMESTAMP",
            "Selection": f"VARCHAR({self.max_length or 255})",
            "JSON": "JSONB",
            "ManyToOne": "INTEGER",  # FK column handled in _add_column_to_table
            "OneToOne": "INTEGER",  # FK column handled in _add_column_to_table
            "File": "INTEGER",  # references attachment id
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
        """Drop the column (or junction table) when a field is deleted."""
        env = env_ctx.get()

        for record in records:
            table_name = await record._resolve_table_name()
            if not table_name:
                continue
            await record._drop_field_storage(table_name)

        result = await super().delete(records)

        # Rebuild model cache
        await env.build_caches(clear_cache=True)

        return result

    async def _drop_field_storage(self, table_name: str):
        """Drop the storage backing this field, symmetric with creation.

        ManyToMany drops its junction table; OneToMany owns nothing; everything
        else drops its column (FKs use the `<name>_id` column name).
        """
        env = env_ctx.get()
        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as ddl_conn:
            if self.field_type == "ManyToMany":
                await ddl_conn.execute(f'DROP TABLE IF EXISTS "{self._m2m_through_table_name()}"')
                return
            column_name = self._storage_column_name()
            if column_name is None:
                return  # OneToMany: reverse relation, no storage to drop
            await ddl_conn.execute(f'ALTER TABLE "{table_name}" DROP COLUMN IF EXISTS "{column_name}"')


class FkCustomModelMenu(Model):
    """Junction table for CustomModel parent menu relationship."""

    custom_model = ManyToOne("CustomModel", related_name="menu_relations", on_delete="CASCADE")
    menu = ManyToOne("UiMenu", related_name="custom_model_relations", on_delete="CASCADE")
