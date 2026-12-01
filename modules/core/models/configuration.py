# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx, elevate_ctx
from fullfinity.engine.models import serialize_company_scoped_o2m
from fullfinity.engine.utils import serialize
from fullfinity.modules.core.models._client_actions import app_reload
import json


def _is_resolver_setting(field):
    """True for a relational setting whose ``default=`` is a callable RESOLVER.

    A relational setting is an OVERRIDE — blank means "work it out at the point of use" —
    so its default can never be a stored value: the id of a seeded record isn't knowable at
    authoring time, and a stored default would make a deliberate clear indistinguishable
    from never having set it. A callable is therefore read as a resolver: never written,
    evaluated by `get_config` on every read, and shown on the form as a placeholder rather
    than a value. See `Model._default_is_resolver`.
    """
    return (
        field is not None
        and isinstance(field, (ManyToOne, OneToOne, ManyToMany))
        and callable(field.default)
    )


class Configuration(Model):
    """
    Transient configuration model for UI.

    Modules can extend this via __inherit__ to add their own settings.

    Field storage:
        - company_scoped=True: Stored in CompanyConfig (per-company), handled by ORM
        - Global fields (no company_scoped): Stored in Params, handled manually

    Example usage in another module:

        class ConfigurationCRM(Model):
            __inherit__ = "Configuration"

            # Company-scoped settings - use company_scoped=True
            crm_auto_assign = Boolean(
                default=False,
                description="Auto-assign leads",
                company_scoped=True
            )
            crm_default_stage = ManyToOne(
                "CrmStage",
                description="Default Lead Stage",
                company_scoped=True
            )

    Supported field types for company_scoped:
        - Scalar types (Char, Text, Boolean, Integer, Float, etc.)
        - ManyToOne (stores single ID, returns hydrated record)
        - ManyToMany (stores list of IDs, returns hydrated records)

    NOT supported:
        - OneToMany (doesn't make sense for configuration)
    """

    _transient = True
    _verbose_name = "Configuration"

    # Fields that should not be persisted (base model fields)
    _non_config_fields = {
        "id",
        "identifier",
        "active",
        "created_date",
        "updated_date",
        "created_by",
        "updated_by",
        "display_name",
    }

    # Global settings (stored in Params - not company-specific)
    # These use the standard field definition (no company_scoped) and are
    # handled specially in _default_get and action_save
    system_name = Char(
        max_length=255,
        default="Fullfinity",
        description="System Name",
        hint="Name displayed in the browser title and emails",
    )
    allow_signup = Boolean(
        default=False, description="Allow User Signup", hint="Allow new users to register themselves"
    )
    session_timeout = Integer(
        default=480,
        description="Session Timeout (minutes)",
        hint="Automatically log out users after this many minutes of inactivity",
    )
    default_language = ManyToOne(
        "Language",
        related_name="config_default_lang",
        description="Default Language",
        hint="The language new users start in. Each person can change their own in Preferences.",
        on_delete="SET NULL",
        filter="Q(active=True)",
    )
    base_url = Char(
        max_length=255,
        description="Base URL",
        hint="Public URL for reports and emails (auto-detected, override if needed)",
    )
    base_url_locked = Boolean(
        default=False,
        description="Lock Base URL",
        hint="When locked, the base URL won't be auto-updated when the server changes",
    )

    # Company-scoped settings (stored in CompanyConfig)
    report_layout = ManyToOne(
        "ReportTemplate",
        related_name="config_report_layouts",
        description="Report Layout",
        hint="Header and footer layout for PDF reports",
        company_scoped=True,
        on_delete="SET NULL",
        # A RESOLVER, not a stored default: blank means "the layout we ship", so a fresh
        # database prints with a real header/footer, the form shows which layout that is,
        # and clearing the picker goes back to it instead of pinning a copy.
        default=lambda self: self._default_report_layout(),
        # The standalone wrapper is a Layout only so a certificate or label can name it: it
        # has no letterhead, so as the company's skin it would strip every invoice and order.
        filter="Q(template_type='Layout') & Q(identifier__neq='layout_standalone')",
    )

    async def _default_report_layout(self):
        """The layout every report falls back to — shipped in `data/`, so it always exists."""
        return await get_model("ReportTemplate").filter(identifier="company_standard_layout").first()

    async def _resolve_shipped_report(self, identifier):
        """Resolve a report a module ships, by its stable `identifier` — the resolver behind
        every "default certificate/template" setting.

        Deliberately by identifier and never "the first ReportAction": an unconstrained
        first-of-type grabs whatever sorted first (an invoice PDF as a course certificate),
        which is the failure mode a blank setting is supposed to avoid, not cause.
        """
        return await get_model("ReportAction").filter(identifier=identifier).first()

    brand_color = Char(
        max_length=7,
        default="#1a1a1a",
        description="Brand Color",
        hint="Primary color for email headers and buttons, and for PDF report accents, borders and highlights (hex format)",
        company_scoped=True,
    )
    report_font = Selection(
        choices=["System Default", "Inter", "Roboto", "Open Sans", "Lato", "Source Sans Pro", "Libre Baskerville"],
        default="System Default",
        max_length=50,
        description="Report Font",
        hint="Font family for PDF reports",
        company_scoped=True,
    )

    # Portal settings
    use_portal = Boolean(
        default=False,
        description="Use Portal",
        hint="Enable customer/vendor self-service portal for accessing quotes, orders, and invoices",
        company_scoped=True,
    )

    # Security
    require_2fa = Boolean(
        default=False,
        description="Require Two-Factor Authentication",
        hint="Force every user of this company to set up an authenticator app before they can sign in",
        company_scoped=True,
    )

    def _default_is_resolver(self, field_name):
        """A relational setting's callable `default=` resolves on read — see the base hook
        and `_is_resolver_setting`. Keeping it off the transient is what leaves the picker
        blank, so clearing a setting stays possible and keeps meaning "resolve this".
        """
        return _is_resolver_setting(self._fields.get(field_name))
    def _config_company_id(cls):
        """The single company that company_scoped settings read/write against: the user's
        DEFAULT company (`env.company_id` → `User.default_company`), a deterministic stored
        value. NOT `active_company_ids[0]` (the view multi-select, order-arbitrary). To
        configure a different company, the user sets it as their default."""
        return env_ctx.get().company_id

    async def _default_get(cls, context: dict = None) -> dict:
        """
        Override _default_get to load configuration values.

        This is called when the Configuration form is opened to populate
        the form with saved configuration values.

        - Global fields: load from Params
        - company_scoped fields: load from CompanyConfig (handled by ORM automatically)
        """
        # Get base defaults first
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        company_id = cls._config_company_id()
        Params = get_model("Params")
        CompanyConfig = get_model("CompanyConfig")

        # Load global fields from Params
        for field_name, field in cls._fields.items():
            if field_name in cls._non_config_fields:
                continue

            # Install-on-toggle: mirror the switch from real module install state (the
            # source of truth), not from a stored Param — so it reads correctly however
            # the app was installed (this form or the Apps screen).
            installs_app = getattr(field, "installs_app", None)
            if installs_app:
                defaults[field_name] = await cls._module_installed(installs_app)
                continue

            # Skip company_scoped fields - they're handled by load_company_scoped_fields
            if getattr(field, "company_scoped", False):
                # Load company_scoped fields from CompanyConfig
                value = await CompanyConfig.get_value(field_name, company_id)
                if value is not None:
                    # For M2O fields, hydrate int ID to model instance so that
                    # both serialize(defaults) and initialize_defaults/setattr work
                    if isinstance(field, (ManyToOne, OneToOne)) and isinstance(value, int):
                        defaults[field_name] = await cls._hydrate_setting_relation(field, value)
                    # For M2M fields the stored value is a list of ids. serialize() of this
                    # defaults dict can only build {id, display_name} chips from Model
                    # instances (utils.serialize dict branch) — a raw id list falls through
                    # unchanged and renders as blank, label-less pills. Hydrate to records
                    # here, mirroring the M2O branch above (.all() populates display_name).
                    elif isinstance(field, ManyToMany) and isinstance(value, list) and value:
                        defaults[field_name] = await cls._hydrate_setting_relation(field, value)
                    # A company_scoped O2M stores a list of value-object rows (dicts).
                    # Rebuild them into transient child instances — the in-memory shape the
                    # form grid renders and action_save serializes back (see models.py).
                    elif isinstance(field, OneToMany) and isinstance(value, list) and value:
                        from fullfinity.engine.models import build_company_scoped_o2m

                        defaults[field_name] = await build_company_scoped_o2m(field, value)
                    else:
                        defaults[field_name] = value
                continue

            # Skip non-stored fields (except we want store=True for Params fields)
            if isinstance(field, (OneToMany, ManyToMany)):
                continue

            # Load global field from Params (via in-process cache)
            from fullfinity.engine.ormcache import get_all_params

            all_params = await get_all_params(env.db_name)

            raw_value = all_params.get(field_name)
            if raw_value is not None:
                value = cls._deserialize_param(raw_value, field)
                # For M2O fields, hydrate int ID to model instance
                if isinstance(field, (ManyToOne, OneToOne)) and isinstance(value, int):
                    value = await cls._hydrate_setting_relation(field, value)
                defaults[field_name] = value

        return defaults

    async def _hydrate_setting_relation(cls, field, value):
        """Turn a stored relational setting (an id, or a list of ids) into the record(s) the
        form renders — unless this user may not read that model, in which case the stored
        value is handed straight back.

        A settings snapshot spans every installed app, so it necessarily names models the
        reader has no business in. Hydrating them unconditionally made an unrelated app's ACL
        refuse the whole snapshot: printing a barcode label as a warehouse user loaded the
        accounting Journal setting, was denied on Journal, and the render failed with a
        permission error about a model the label never mentions. Nothing is leaked by
        stopping short — those settings already carry a `groups=` gate, serialize() drops
        what the user may not see, and `_comparable_value` reduces a record to its id anyway,
        so an unhydrated id compares identically on save.
        """
        related_model = get_model(field.related_model)
        if not related_model.probe_access("read"):
            return value
        if isinstance(field, ManyToMany):
            records = await related_model.filter(id__in=value).all()
            return RecordList(records) if records else value
        instance = await related_model.filter(id=value).first()
        return instance or value

    def _comparable_value(self, field_name):
        """This field's value reduced to something two transients can be compared by.

        Relations have to be flattened first: the submitted side may hold a hydrated record
        while the pristine side holds a bare id (or the reverse), and comparing those
        directly reports a change on every save. Reduce both to ids — the same shape
        `save_company_scoped_fields` ultimately stores — so the comparison asks the real
        question: would this write a different value than the one already there?
        """
        # The field name arrives as data (we iterate the model's own fields), which is the
        # one case the no-getattr rule allows for — and the pre-existing idiom in this method.
        value = getattr(self, field_name, None)
        field = self._fields[field_name]

        if isinstance(field, (ManyToOne, OneToOne)):
            if isinstance(value, Model):
                return value.id
            return value if isinstance(value, int) else None

        if isinstance(field, ManyToMany):
            return sorted(item.id if isinstance(item, Model) else item for item in (value or []))

        if isinstance(field, OneToMany):
            # Value-object children: compare the serialized rows, exactly what gets stored.
            return serialize_company_scoped_o2m(field, value)

        return value

    def _value_changed(self, field_name, pristine):
        """True when the submitted value differs from the one the form displayed. A
        credential's mask coming back is the form displaying it, untouched."""
        if self._fields[field_name].is_returned_mask(getattr(self, field_name, None)):
            return False
        return self._comparable_value(field_name) != pristine._comparable_value(field_name)

    async def new(cls, vals: dict, init_mode=True, ctx: dict = None, _skip_defaults=False):
        """Build the settings transient AND record which fields the caller actually supplied.

        `action_save` reconciles install-toggles (install/uninstall an app) only for fields
        that were SUBMITTED — see `_config_field_provided`. A transient built from a partial
        payload (one settings tab, or a test's `Config.new({...})`) leaves every OTHER
        company_scoped field at its Python default; a defaulted install-toggle read as "off"
        would uninstall an app the caller never touched (that's the source of the "saving one
        tab uninstalls another app" footgun). Recording the provided-set here — the only place
        that knows the caller's actual `vals` — makes that guard work for every construction
        path, not just the execute endpoint.
        """
        record = await super().new(vals, init_mode=init_mode, ctx=ctx, _skip_defaults=_skip_defaults)
        record._provided_fields = set((vals or {}).keys())
        return record

    def _config_field_provided(self, field_name):
        """True if the caller actually submitted this field on the settings form.

        The settings form may post only the tab/fields it rendered, so a transient built
        from that payload has every OTHER field at its Python default. Treating a defaulted
        (unsubmitted) install-toggle as "off" would uninstall an app the user never touched.
        `Configuration.new` records the provided-set from the caller's `vals`; only a transient
        built some other way (no provided-set at all) falls back to "assume provided".
        """
        provided = getattr(self, "_provided_fields", None)
        return provided is None or field_name in provided

    def persist_setting(self, field_name, value):
        """Set a setting from inside a save hook so that it actually survives the save.

        `action_save` writes only the fields the caller submitted (see
        `_config_field_provided` — the form posts every tab it rendered, so "submitted" has
        to mean "chosen"). A value a hook computes *during* the save was by definition never
        submitted, so a plain ``self.x = ...`` is dropped on the floor: the hook appears to
        work, the in-memory record carries the value, and nothing reaches storage.

        That is how an `action_save` override that mints a secret on first enable — an access
        token, a webhook signing key — can mint a fresh one on every single save and store
        none of them. Assign through this instead::

            if self.terminal_enabled and not self.terminal_token:
                self.persist_setting("terminal_token", secrets.token_urlsafe(24))

        Not to be confused with ``CompanyConfig.set_value``, which writes company-scoped
        STORAGE directly. This one routes the value through the save already in flight, so it
        lands in one write path and one transaction and works whichever backend the field
        uses (Params for a global setting, CompanyConfig for a company_scoped one).
        """
        if field_name not in self._fields:
            raise ValidationError(
                t("Configuration has no setting '{field_name}'", field_name=field_name)
            )
        setattr(self, field_name, value)
        provided = getattr(self, "_provided_fields", None)
        if provided is not None:
            provided.add(field_name)

    async def action_save(self):
        """
        Persist configuration values.

        - Global fields: save to Params
        - company_scoped fields: save to CompanyConfig via ORM
        """
        env = env_ctx.get()
        company_id = self._config_company_id()

        Params = get_model("Params")
        CompanyConfig = get_model("CompanyConfig")

        # --- Authorization ---
        # Configuration is transient (no ModelAccess of its own) and the writes below run
        # under elevate(), so the settings form is the actual security boundary: a caller
        # may change a setting only if they pass the field's `groups` gate. This reuses the
        # same per-field `groups=` used everywhere else — a member (or core_admin, which
        # bypasses) may write it; an UNLABELED config field has no model-ACL baseline to
        # fall back on (transient), so it defaults to core_admin only. group_names is the
        # implied-inclusive closure, so core_admin — which implies every app manager — can
        # always write. The guard is skipped for trusted internal callers: code that is
        # already elevated (install / seed / migrations) or a system context with no end
        # user. It MUST be read here, before the elevate() block below flips elevate_ctx on.
        guard = not elevate_ctx.get() and env is not None and env.user_id is not None
        allowed_groups = set(env.user_data.get("group_names", [])) if guard else set()

        def _may_write(field):
            if not guard or "core_admin" in allowed_groups:
                return True
            if field.groups:
                return bool(allowed_groups.intersection(field.groups))
            return False  # unlabeled transient config field → core_admin only

        # Get previous value of use_portal before saving
        prev_use_portal = await CompanyConfig.get_value("use_portal", company_id)
        new_use_portal = getattr(self, "use_portal", False)
        portal_field = self._fields.get("use_portal")
        may_change_portal = portal_field is not None and _may_write(portal_field)

        # Capture install-on-toggle switches and their prior install state (source of
        # truth) before anything changes: {field_name: (app_identifier, was_installed)}.
        # Only for toggles this caller is allowed to flip (installing/removing an app is a
        # privileged action — an unlabeled toggle defaults to core_admin).
        toggle_prev = {}
        for field_name, field in self._fields.items():
            if field.installs_app and _may_write(field):
                toggle_prev[field_name] = (field.installs_app, await self._module_installed(field.installs_app))

        # Elevate permissions for saving config values
        # The same settings built with nothing submitted: precisely what the form displayed.
        # Both storage backends below compare against it and persist only real changes — the
        # form posts every field it rendered across every installed app's tab, so "submitted"
        # is not "chosen", and writing everything submitted would materialize each untouched
        # field's Python `default=` into storage. That erases the difference between "never
        # configured" and "deliberately set to the default", which is what lets a blank
        # setting keep meaning "resolve this at the point of use".
        pristine = await self.__class__.new({})

        with elevate():
            # Save global fields to Params
            for field_name, field in self._fields.items():
                if field_name in self._non_config_fields:
                    continue

                # Install-on-toggle fields are derived from module state, not stored.
                if field.installs_app:
                    continue

                # company_scoped fields are saved via save_company_scoped_fields
                if field.company_scoped:
                    continue

                # Skip relation fields that aren't M2O
                if isinstance(field, (OneToMany, ManyToMany)):
                    continue

                # Not authorized to change this setting → leave the stored value untouched.
                # (Silently skip rather than raise: the form submits the whole instance, so
                # a manager saving their own tab also re-submits fields they can't write.)
                if not _may_write(field):
                    continue

                # Untouched → leave storage alone (see `pristine` above).
                if not self._config_field_provided(field_name) or not self._value_changed(field_name, pristine):
                    continue

                value = getattr(self, field_name, None)

                # Handle ManyToOne fields - store just the ID
                if isinstance(field, ManyToOne):
                    id_value = getattr(self, f"{field_name}_id", None)
                    if id_value is not None:
                        value = id_value
                    elif hasattr(value, "id"):
                        value = value.id
                    elif isinstance(value, int):
                        pass
                    else:
                        value = None

                # Save to Params (global)
                serialized = self._serialize_param(value, field)
                param = await Params.filter(name=field_name).first()
                if param:
                    param.value = serialized
                    await param.save()
                else:
                    await Params.create(name=field_name, value=serialized)

            # `only_fields` means "the fields this caller supplied" — the contract every other
            # call site in the engine already honors by passing `list(vals.keys())`. This one
            # used to pass a PERMISSION list instead, which is not the same set: every module
            # __inherit__s into this single transient, so `self._fields` is the union of every
            # settings tab and an admin may write all of them. Saving that union persisted each
            # unsubmitted field from its Python `default=`, so the first Save of any tab turned
            # "never configured" into "explicitly set to the default" for every installed app —
            # pinning values that were supposed to stay overrides resolved at consumption.
            submitted_scoped = [
                name
                for name, field in self._fields.items()
                if field.company_scoped
                and name not in self._non_config_fields
                and self._config_field_provided(name)
            ]
            # Then drop the ones this caller isn't allowed to change (the form re-submits
            # fields a manager can't write, so this is silently skipped rather than refused).
            writable_scoped = [name for name in submitted_scoped if _may_write(self._fields[name])]

            # Finally, keep only what the user actually CHANGED. The settings form posts every
            # field it rendered — all tabs, ~40 company_scoped settings — so "submitted" is not
            # "chosen": without this, saving one tab persists every other tab's displayed value,
            # materializing each unset field's Python `default=` into storage and destroying the
            # distinction between "never configured" and "deliberately set to the default". That
            # distinction is what lets a blank setting stay an override resolved at consumption.
            #
            allowed_scoped = [name for name in writable_scoped if self._value_changed(name, pristine)]
            await self.save_company_scoped_fields(company_id, only_fields=allowed_scoped)

            # Whether saving these settings ended up installing or removing an app. That is
            # not an ordinary setting change: it rewrites the model registry, the menus and
            # the views, so the client has to boot again rather than refetch this form.
            apps_changed = False

            # Handle portal module install/uninstall based on use_portal change (only if
            # the caller is allowed to change the portal toggle AND actually submitted it).
            if may_change_portal and self._config_field_provided("use_portal"):
                apps_changed |= await self._handle_portal_module_change(
                    prev_use_portal, new_use_portal, company_id
                )

            # Install-on-toggle: install/uninstall the mapped app when its switch changed.
            # A toggle the caller didn't submit keeps its current install state (desired =
            # was_installed) — never treat an unsubmitted field's default as "uninstall".
            for field_name, (app_identifier, was_installed) in toggle_prev.items():
                desired = getattr(self, field_name, False) if self._config_field_provided(field_name) else was_installed
                apps_changed |= await self._apply_module_toggle(app_identifier, was_installed, desired)

        # A saved setting must take effect without a server restart. Global settings live in
        # the cross-worker `params_cache`; bump it so every worker reloads params on its next
        # request. Menus can be gated on a setting (`visible_setting`), so clear the menu cache
        # too. company_scoped values are read per request from CompanyConfig, so they need no
        # cross-worker bump — a subsequent view compose already sees them. (Composed VIEW
        # gating is re-evaluated per request in `process_views`, so no view-cache bump either.)
        from fullfinity.engine.ormcache import params_cache, menu_cache

        params_cache.invalidate(env.db_name)
        menu_cache.invalidate(env.db_name)

        if apps_changed:
            return app_reload(t("Your apps have changed. Reloading."))

        return None

    async def _handle_portal_module_change(self, prev_value, new_value, company_id):
        """Handle portal module install/uninstall when use_portal setting changes.

        Returns True when the module's install state actually changed, so the caller can
        tell the client to boot again."""
        if prev_value == new_value:
            return False

        env = env_ctx.get()
        Module = get_model("Module")
        CompanyConfig = get_model("CompanyConfig")

        portal_module = await Module.filter(identifier="portal").first()
        if not portal_module:
            return False

        if new_value and not prev_value:
            # Enabling portal - install module if not already installed
            if portal_module.state != "Installed":
                await portal_module.immediate_install()
                return True

        elif prev_value and not new_value:
            # Disabling portal. The module is a DATABASE-wide resource but `use_portal` is
            # per-company, so it may only be uninstalled once NO company wants it.
            if not await self._other_company_uses_portal(company_id):
                if portal_module.state == "Installed":
                    await portal_module.immediate_uninstall()
                    return True

        return False

    async def _other_company_uses_portal(self, company_id):
        """True when some company OTHER than `company_id` still has the portal enabled.

        Guards a destructive step: uninstalling drops the module's tables, so a wrong
        answer here silently destroys another company's portal data. It reads each
        company's own `use_portal` value, which is exactly the read that used to be
        filtered away — every other company looked disabled, so disabling the portal for
        one company uninstalled it for all of them. `CompanyConfig.get_value` now narrows
        to the company being asked about, so this reads true values; the enclosing
        `action_save` elevate() is what lets the Company list itself span companies.
        """
        Company = get_model("Company")
        CompanyConfig = get_model("CompanyConfig")
        for company in await Company.filter(active=True).all():
            if company.id == company_id:
                continue  # the caller just disabled this one
            if await CompanyConfig.get_value("use_portal", company.id):
                return True
        return False

    async def _module_installed(cls, module_identifier):
        """True when the given module is currently installed. Install state is the
        source of truth for an install-on-toggle: parent configs mirror it on load
        (so a module installed/removed via the Apps screen still shows correctly) and
        diff against it on save."""
        Module = get_model("Module")
        with elevate():
            module = await Module.filter(identifier=module_identifier).with_fields("identifier", "state").first()
        return bool(module and module.state == "Installed")

    async def _apply_module_toggle(self, module_identifier, prev_value, new_value):
        """Install/uninstall a standalone feature module when its install-on-toggle changes.

        The toggle lives on the always-present parent app's Configuration (e.g. Inventory,
        Manufacturing); flipping it on installs the module, off uninstalls it. This is the same
        pattern as ``enable_shipping_methods`` / ``use_portal``. The module install path already
        enforces the Enterprise license gate (raises LicenseError -> UpgradeDialog when an
        enterprise module is enabled without a valid license), so no extra check is needed here.

        Returns True when the module's install state actually changed, so the caller can
        tell the client to boot again.
        """
        if bool(prev_value) == bool(new_value):
            return False

        Module = get_model("Module")
        module = await Module.filter(identifier=module_identifier).first()
        if not module:
            return False

        with elevate():
            if new_value and module.state != "Installed":
                await module.immediate_install()
                return True
            elif not new_value and module.state == "Installed":
                await module.immediate_uninstall()
                return True

        return False

    def _serialize_param(cls, value, field=None) -> str:
        """Serialize a value for Params storage."""
        if value is None:
            return None
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, list):
            return json.dumps(value)
        return str(value)

    def _deserialize_param(cls, value: str, field):
        """Deserialize a Params value based on field type."""
        if value is None:
            return None
        if isinstance(field, Boolean):
            return value.lower() == "true"
        if isinstance(field, Integer) or isinstance(field, ManyToOne):
            try:
                return int(value)
            except (ValueError, TypeError):
                return None
        if isinstance(field, Float):
            try:
                return float(value)
            except (ValueError, TypeError):
                return None
        return value

    async def get_config(cls, field_name: str, company_id: int = None):
        """
        Get a configuration value by field name.

        Automatically handles both storage backends:
        - company_scoped fields → CompanyConfig (with fallback to global)
        - global fields → Params

        Args:
            field_name: The configuration field name (e.g., "exchange_gain_account")
            company_id: Company ID for company-scoped fields. If None, uses current user's company.

        Returns:
            The configuration value; when nothing is stored, the field's own declared
            `default` (and only None if it has none).
            For ManyToOne fields, returns the ID (not the hydrated record).

        A setting is an OVERRIDE, so "not stored" is the normal state, not an error state:
        `action_save` deliberately persists only what the user actually CHANGED, which means
        a setting left at its declared default is never written at all. Returning a bare None
        there hands every consumer a value its field never had — a `Boolean(default=True)`
        reads as false, and a feature that ships ON silently behaves as OFF until someone
        toggles it twice. Resolving to the declared default keeps the stored value and the
        unstored value meaning the same thing.

        For a RELATIONAL setting the declared default is a callable RESOLVER, and it is
        invoked here. It has to be: a resolver is never written to storage (that is what
        keeps the picker blank and a deliberate clear meaningful), so this read is the only
        place it can be evaluated. Skipping it — which this method used to do — meant the
        settings form could display an account that every consumer read back as None, which
        is why relational settings were barred from declaring a default at all and each
        consumption site hand-wrote its own `x or resolve_role(...)` fallback instead.

        Usage:
            # A relational setting answers with an ID — stored or resolved, indistinguishable.
            variant_id = await Configuration.get_config("helpdesk_service_product", company_id)
            if variant_id:
                variant = await ProductVariant.filter(id=variant_id).first()

        NOT the way to reach an account or a journal. Those never appear on the settings form
        as pickers: an account resolves through the per-company Key Accounts mapping
        (`Account.resolve_role("currency_exchange_gain", company_id=…)`) and a journal through
        `Journal.resolve_default(company_id, "Sale", config_key=…)`. Same principle — blank
        resolves, nothing is required-but-empty — reached from Setup as a role mapping instead.
        (This example named `exchange_gain_account` for a long time. No such setting has ever
        existed; the role is `currency_exchange_gain`.)
        """
        field = cls._fields.get(field_name)
        if not field:
            return None

        # An install-on-toggle switch IS whether its app is installed — however it got
        # installed (this form or the Apps screen) — never a stored copy of that fact.
        if field.installs_app:
            return await cls._module_installed(field.installs_app)

        env = env_ctx.get()

        # The field's declared default stands in for "never written". A callable on a
        # non-relational field is still skipped: it expects a record to resolve against,
        # which this classmethod has none of (and no setting declares one).
        declared_default = field.default
        if callable(declared_default):
            declared_default = None

        if field.company_scoped:
            # Company-scoped field → CompanyConfig
            if company_id is None:
                company_id = cls._config_company_id()
            value = await get_model("CompanyConfig").get_value(field_name, company_id)
            if value is not None:
                # Stored as JSON, a date is its ISO text; read back as the field's own type, so
                # a company-scoped lock date compares with an entry's date like a global one.
                if isinstance(field, (Date, Datetime)):
                    return field.from_db_value(value)
                return value
            if _is_resolver_setting(field):
                return await cls._resolve_setting(field_name, company_id)
            return declared_default
        else:
            # Global field → Params (via in-process cache)
            from fullfinity.engine.ormcache import get_all_params

            all_params = await get_all_params(env.db_name)

            raw_value = all_params.get(field_name)
            if raw_value is not None:
                return cls._deserialize_param(raw_value, field)
            if _is_resolver_setting(field):
                return await cls._resolve_setting(field_name, company_id)
            return declared_default

    async def template_settings(cls) -> dict:
        """Every scalar setting as `get_config` answers it — the `config.*` a report
        template reads (`{% if config.inventory_use_lots %}`).

        Through `get_config`, so a template sees exactly what the code consuming the same
        setting sees: the stored value, else the declared default. Relational settings are
        not exposed — a template has no use for an id, and resolving them would read
        models the person printing may have no access to.
        """
        values = {}
        for name, field in cls._fields.items():
            if name in cls._non_config_fields:
                continue
            if isinstance(field, (ManyToOne, OneToOne, OneToMany, ManyToMany)):
                continue
            value = await cls.get_config(name)
            if value is None or isinstance(value, (bool, int, float, str)):
                values[name] = value
        return values

    async def _resolve_setting(cls, field_name: str, company_id: int = None):
        """Evaluate a relational setting's resolver, memoized for this request.

        Returns the same shape storage would have held — an id for M2O/O2O, a list of ids
        for M2M — so a resolved setting and a stored one are indistinguishable to callers.

        A resolver runs real queries (an account role lookup, a seeded record fetched by
        identifier) and the same setting is read repeatedly while posting a document, hence
        the per-request memo. Re-entry resolves to None rather than recursing: a resolver
        that reads its own key — directly, or through a helper that ends up back here —
        would otherwise loop forever, and None is the honest answer ("nothing resolves"),
        which lets the caller's own handling run.
        """
        env = env_ctx.get()
        key = (field_name, company_id)
        if key in env._setting_resolver_cache:
            return env._setting_resolver_cache[key]
        if key in env._setting_resolver_inflight:
            return None

        field = cls._fields[field_name]
        env._setting_resolver_inflight.add(key)
        try:
            # Resolve AS the company being asked about. Callers routinely ask for a company
            # that is not the reader's own — `get_config(key, document.company.id)` while
            # posting — and a resolver reaches the company through the env, so without this
            # it would quietly resolve the reader's accounts for someone else's document.
            #
            # And with system rights. A stored setting is returned without asking whether the
            # reader may read the record it names, and a resolved one must answer the same —
            # "which journal does this company use" is configuration, not the reader's data.
            # Resolving as the reader made the settings form fail for every role that lacks
            # some OTHER app (an inventory manager's Setup computing Invoicing's default
            # journal), and any action that consults the setting fail the same way.
            with as_company(company_id), elevate():
                # The resolver is written as `lambda self: ...` like any other default, so
                # it needs a record to bind to. Build a bare transient with no defaults
                # applied: it carries the env (all a resolver needs to reach the company and
                # the ORM) and cannot recurse back here through `_default_get`.
                holder = await cls.new({}, _skip_defaults=True)
                resolved = await field.get_default(holder)
        finally:
            env._setting_resolver_inflight.discard(key)

        value = cls._setting_value_as_stored(field, resolved)
        env._setting_resolver_cache[key] = value
        return value

    def _is_resolver_field(cls, field):
        """Public-to-the-engine form of `_is_resolver_setting`, so the view layer can ask
        whether a settings field resolves without reaching into this module's helpers."""
        return _is_resolver_setting(field)

    async def resolved_setting_display(cls, field_name: str, company_id: int = None):
        """What a blank relational setting currently resolves to, as display text — or None
        when something IS stored (the value speaks for itself) or nothing resolves.

        Used by the settings form to fill the picker's placeholder, so the user reads
        "Sales Revenue" instead of an empty box they reasonably take for a seeding bug.
        """
        field = cls._fields.get(field_name)
        if not _is_resolver_setting(field):
            return None
        if field.company_scoped and company_id is None:
            company_id = cls._config_company_id()

        # Something stored → not resolving; the form already shows the chosen record.
        if field.company_scoped:
            stored = await get_model("CompanyConfig").get_value(field_name, company_id)
        else:
            from fullfinity.engine.ormcache import get_all_params

            stored = (await get_all_params(env_ctx.get().db_name)).get(field_name)
        if stored is not None:
            return None

        value = await cls._resolve_setting(field_name, company_id)
        if not value:
            return None

        related_model = get_model(field.related_model)
        # The reader may have no business in the resolved model (a settings form spans every
        # installed app), and a placeholder is not worth an access error — stay silent.
        if not related_model.probe_access("read"):
            return None
        ids = value if isinstance(value, list) else [value]
        records = await related_model.filter(id__in=ids).include_archived().all()
        names = [r.display_name for r in records if r.display_name]
        if not names:
            return None
        return summarize_list(names)

    def _setting_value_as_stored(cls, field, resolved):
        """Reduce a resolver's return value to the shape storage holds: an id, or a list of
        ids. A resolver may hand back either a record or a bare id — both are natural to
        write — and callers must not have to care which.
        """
        if resolved is None:
            return None
        if isinstance(field, ManyToMany):
            items = resolved if isinstance(resolved, (list, RecordList)) else [resolved]
            return [item.id if isinstance(item, Model) else item for item in items] or None
        if isinstance(resolved, Model):
            return resolved.id
        return resolved if isinstance(resolved, int) else None
