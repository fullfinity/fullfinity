# SPDX-License-Identifier: Apache-2.0
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from fullfinity.engine.middleware import get_registry
from fullfinity.engine.action_builder import (
    resolve_inheritance,
    process_views,
    construct_chart_view,
    construct_form_view,
    construct_form_view_from_list,
    construct_list_view,
    model_own_view,
    construct_kanban_view,
    construct_pivot_view,
    get_action,
    build_model_meta,
    capability_gate,
    LOCKED_CAPABILITY,
)
from fullfinity.engine.settings_index import build_settings_index
from fullfinity.engine.translation import translate_view_for_user, get_translations_dict, translate_text
from fullfinity.engine.client_notice import client_notice
from fullfinity.engine.q_expression_utils import extract_config_keys_from_q_expression, evaluate_config_q_expression
import logging
from fullfinity.engine.base import *

logger = logging.getLogger(__name__)


async def _get_cached_params(db_name):
    """Get all params from in-process cache, loading from DB on first access."""
    from fullfinity.engine.ormcache import get_all_params

    return await get_all_params(db_name)


def _deserialize_param_value(value):
    """Deserialize a param string value to its Python type."""
    if value is None:
        return None
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    try:
        return int(value)
    except (ValueError, TypeError):
        try:
            return float(value)
        except (ValueError, TypeError):
            return value


async def _collect_icon_names(db_name):
    """Every icon name this database's modules name, from all three sources.

    Menus and app tiles carry one each; view arch carries the rest (tabs, buttons,
    accordions), nested at any depth, so it is walked generically rather than by
    element type — a new element that takes an `icon` is picked up for free.

    Uninstalled modules count: the Apps screen renders their tiles too.
    """
    from fullfinity.engine.ormcache import icon_cache

    cached = icon_cache.get(db_name, "__all__")
    if cached is not None:
        return cached

    names = set()

    for menu in await get_model("UiMenu").filter().all():
        if menu.icon:
            names.add(menu.icon)

    for module in await get_model("Module").filter().all():
        if module.icon:
            names.add(module.icon)

    def walk(node):
        if isinstance(node, dict):
            icon = node.get("icon")
            if isinstance(icon, str) and icon:
                names.add(icon)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    # Portal views are server-rendered from Jinja against a different icon set
    # (`bi-*`, Bootstrap Icons), so their names mean nothing to the client registry —
    # collecting them would trigger a warm on every install, for icons it can never
    # hold. Excluded by prefix so a new React view type is picked up by default.
    for view in await get_model("UiView").filter().all():
        if view.type and view.type.startswith("Portal"):
            continue
        walk(view.arch)

    result = sorted(names)
    icon_cache.set(db_name, "__all__", result)
    return result


##################
####GET MENU######
##################


# The one transient model a menu may open without a read grant: the settings form, gated per
# tab and by its Setup menus' own roles.
SETTINGS_MODEL = "Configuration"


async def menu_action_models(db_name, menu_items):
    """`{menu_id: model_name}` for every menu whose action opens a model.

    ONE query for the whole tree off the already-prefetched `action.model_id` (the same shape
    `build_hierarchy` uses), cached beside the menus themselves. Resolving this per menu would
    turn composing the navigation — which happens on every login — into a query per menu item.

    A menu whose action carries no model (a dashboard, a URL, a client action) is simply absent
    from the result; so is one whose action no longer exists.

    The settings form (`Configuration`) is absent too, deliberately: it is one form shared by
    every app, carries no grant, and is gated per tab — its Setup menus name their roles.

    Every OTHER transient model a menu opens is judged like any model. An overview, a report
    or a load board stores nothing, so its read grant exists for exactly this question: who is
    offered the screen. It used to be skipped with the settings form, which showed every
    app's Overview and every financial report to every staff user — and, because a visible
    Overview made its app visible, put whole apps in front of people with no access to them.
    The cache remembers every menu it has resolved, not the answer for one call's list. It
    used to store the map built from whatever menus the FIRST caller passed: a caller with a
    slice of the tree (a test composing three menus) left a map naming only those, and every
    later composition — the whole navigation — read the rest as "opens no model" and showed
    them to everyone. Each call now resolves only the menus not seen before, so any subset in
    any order gets the same answer.
    """
    from fullfinity.engine.ormcache import menu_cache

    cached = menu_cache.get(db_name, "__action_models__") or {"models": {}, "seen": set()}
    unseen = [item for item in menu_items if item.id not in cached["seen"]]
    if unseen:
        model_ids = {item.action.model_id for item in unseen if item.action and item.action.model_id}
        model_names = {}
        if model_ids:
            rows = (
                await get_model("ModelRegistry")
                .filter(id__in=list(model_ids))
                .values("id", "model", "is_transient")
                .all()
            )
            for row in rows:
                if row["model"] != SETTINGS_MODEL:
                    model_names[row["id"]] = row["model"]
        models = dict(cached["models"])
        for item in unseen:
            if item.action and item.action.model_id and item.action.model_id in model_names:
                models[item.id] = model_names[item.action.model_id]
        cached = {"models": models, "seen": cached["seen"] | {item.id for item in unseen}}
        menu_cache.set(db_name, "__action_models__", cached)
    wanted = {item.id for item in menu_items}
    return {menu_id: model for menu_id, model in cached["models"].items() if menu_id in wanted}


def readable_models_for(user_access: dict) -> set:
    """The model names the user may READ, from the access registry.

    The registry entry is the merged, implied-group-flattened access the engine itself
    enforces with (`Model._model_access_denial` reads this exact list), so a menu decided
    against it can never disagree with what happens when the menu is clicked.
    """
    return {ma["model"] for ma in user_access.get("model_access", []) if ma.get("read")}


async def filter_menus_by_access(
    menu_items,
    user_group_ids: set,
    config_values: dict,
    readable_models: set = None,
    menu_models: dict = None,
):
    """Which menus this user may see.

    A menu is visible when it is directly accessible AND it leads somewhere: it either opens
    something itself, or it is the ancestor of a menu that does. Directly accessible means:

    1. its module is licensed (enterprise modules only)
    2. group membership (if the menu has groups, the user must be in at least one)
    3. its `visible_setting` Q-expression holds against the current config values
    4. when its action opens a model, the user has READ access to that model

    (4) is what keeps the menu honest: without it a menu renders, the click issues a query,
    and the engine answers "you are not allowed to perform read operations on model X". It is
    presentation only — the data behind a menu is gated by the engine either way.

    Args:
        menu_items: List of UiMenu records
        user_group_ids: Set of group IDs the user belongs to
        config_values: Dict of {config_key: value} for evaluating visible_setting expressions
        readable_models: Model names the user may read (`readable_models_for`). None skips
            the access check entirely — for callers that only want the group/config gates.
        menu_models: `{menu_id: model_name}` from `menu_action_models`.

    Returns set of accessible menu IDs.
    """
    # Build a lookup of menu_id -> menu item and parent relationships
    menu_by_id = {item.id: item for item in menu_items}
    menu_models = menu_models or {}

    # Enterprise menus are hidden when the license is invalid (resolved once; cached per-DB).
    # Presentation only — the data behind a hidden menu is gated in the engine regardless.
    _licensed = True
    try:
        from fullfinity.engine.base import enterprise_licensed

        _licensed = await enterprise_licensed()
    except Exception:
        _licensed = True
    from fullfinity.engine.licensing import is_enterprise_module

    # First pass: determine which menus are directly accessible
    # (ignoring parent inheritance for now)
    directly_accessible = set()
    # The menus that actually OPEN something — the ones the visible set is built up from.
    # A menu with no action (or whose action has been deleted) is a container: it is worth
    # showing only as the ancestor of something the user can open.
    opens_something = set()
    for item in menu_items:
        # Hide menus owned by an enterprise module when unlicensed.
        if not _licensed and getattr(item, "module", None) and is_enterprise_module(item.module):
            continue

        # Check groups - if menu has groups, user must be in at least one
        if item.groups:
            menu_group_ids = {g.id for g in item.groups}
            if not menu_group_ids.intersection(user_group_ids):
                continue  # User not in any required group

        # Check visible_setting - evaluate Q-expression against config values
        if item.visible_setting:
            if not evaluate_config_q_expression(item.visible_setting, config_values):
                continue  # Condition not met

        # Check model read access - a menu that leads to a model the user cannot read
        # would render, then fail on click. Menus whose action carries no model (dashboards,
        # URL and client actions) are absent from `menu_models` and pass on groups alone.
        if readable_models is not None:
            model = menu_models.get(item.id)
            if model is not None and model not in readable_models:
                continue

        directly_accessible.add(item.id)
        if item.action:
            opens_something.add(item.id)

    # Second pass: build the visible set UPWARD from the menus that open something, marking
    # each one's ancestors on the way. A parent is therefore visible because of what it
    # contains, never on its own — an app whose every screen is inaccessible disappears
    # from the launcher instead of opening onto nothing. Walking up (rather than pruning
    # empty parents until stable) is one pass, and collapses a deep tree for free.
    accessible = set()
    for menu_id in sorted(opens_something):
        chain = []
        current = menu_by_id[menu_id]
        walked = set()
        chain_accessible = True
        while True:
            if current.id in accessible:
                # This ancestor was already reached through a chain that validated whole,
                # and so were all of ITS ancestors. Nothing above is left to check.
                break
            if current.id in walked:
                break  # parent cycle — stop rather than loop forever
            walked.add(current.id)
            chain.append(current.id)
            if not current.parent:
                break
            parent_id = current.parent.id
            # A menu is still hidden when an ancestor is: a group on a parent gates its
            # whole subtree.
            if parent_id not in directly_accessible:
                chain_accessible = False
                break
            parent = menu_by_id.get(parent_id)
            if parent is None:
                break
            current = parent

        if chain_accessible:
            accessible.update(chain)

    return accessible


async def build_hierarchy(items, translations=None):
    # Sort items by 'sequence', handling None values
    sorted_items = sorted(items, key=lambda item: item.sequence if item.sequence is not None else 100)

    # Model name per menu, resolved in ONE query off the already-prefetched action's FK id
    # (`action.model` itself is not prefetched — touching it would lazy-load per menu item).
    model_ids = {item.action.model_id for item in sorted_items if item.action and item.action.model_id}
    model_names = {}
    if model_ids:
        for row in await get_model("ModelRegistry").filter(id__in=list(model_ids)).values("id", "model").all():
            model_names[row["id"]] = row["model"]

    # Convert UiMenu objects to dictionaries
    menu_dict = {
        item.id: {
            "id": item.id,
            "identifier": item.identifier,
            "label": translate_text(item.name, translations) if translations else item.name,
            "icon": item.icon,
            "action": item.action.id if item.action else None,
            "action_identifier": item.action.identifier if item.action else None,
            # The model this menu opens. Lets the client answer "which app shows a HelpdeskTicket?"
            # for records reached from outside any app (the Messages inbox, a push deep link)
            # without a second round trip. A model can appear under SEVERAL apps — Product under
            # both Sales and Inventory — so this is one entry in a list, not a lookup key; the
            # client picks, because only it knows which app the user is currently in.
            "model": model_names.get(item.action.model_id) if item.action else None,
            "parent_id": item.parent.id if item.parent else None,
            "color": item.menu_color,
            "category": item.category,
            "developer": item.developer,
            "links": [],
            "sequence": item.sequence,
        }
        for item in sorted_items
    }

    # Establish the hierarchy
    for item in menu_dict.values():
        parent_id = item["parent_id"]
        if parent_id and parent_id in menu_dict:
            menu_dict[parent_id]["links"].append(item)

    # Now sort the 'links' arrays for each item
    for item in menu_dict.values():
        item["links"] = sorted(
            item["links"],
            key=lambda x: x["sequence"] if x["sequence"] is not None else 100,
        )

    # Filter root items
    root_items = [item for item in menu_dict.values() if item["parent_id"] is None]

    # Cleanup unnecessary fields
    for item in menu_dict.values():
        item.pop("parent_id", None)
        item.pop("sequence", None)
        item["action"] = item.get("action", False)

    return root_items


class MainController(Controller):
    _name = "main"

    @route("/web/logout", methods=["GET"], auth="public")
    async def web_logout(self, request: Request):
        """Core-owned logout for any server-rendered public page.

        Session teardown is a core/auth concern, not a portal one — the base
        template's user menu links here so logout works on every public page
        regardless of which optional modules (portal, website, …) are installed.
        Ends the session on the server (`end_session`, the one sign-out) and returns to the
        site root.
        """
        from fullfinity.engine.api.auth import end_session

        response = RedirectResponse(url="/", status_code=303)
        end_session(request, response)
        return response

    @route("/api/load_navmenu", methods=["GET"], auth="internal")
    async def load_navmenu(self, request: Request):
        env = env_ctx.get()
        user = env.user

        # Fetch all menu items with groups prefetched (from in-process cache)
        from fullfinity.engine.ormcache import menu_cache

        menu_items = menu_cache.get(env.db_name, "__all__")
        if menu_items is None:
            menu_items = await get_model("UiMenu").filter().prefetch_related("parent", "action", "groups").all()
            menu_cache.set(env.db_name, "__all__", menu_items)

        # Get user's group IDs and readable models from the access registry — the same
        # merged, implied-group-flattened access the engine enforces reads with.
        user_registry = env.user_registry.get(user.id, {})
        user_group_ids = set(user_registry.get("group_ids", []))
        readable_models = readable_models_for(user_registry)
        menu_models = await menu_action_models(env.db_name, menu_items)

        # Collect all unique config keys from visible_setting Q-expressions
        config_keys = set()
        for item in menu_items:
            if item.visible_setting:
                config_keys.update(extract_config_keys_from_q_expression(item.visible_setting))

        # Fetch all required param values (from in-process cache)
        config_values = {}
        if config_keys:
            all_params = await _get_cached_params(env.db_name)
            for key in config_keys:
                raw = all_params.get(key)
                if raw is not None:
                    config_values[key] = _deserialize_param_value(raw)

        # Filter menus by access (groups + config-based visibility + model read access)
        accessible_ids = await filter_menus_by_access(
            menu_items, user_group_ids, config_values, readable_models, menu_models
        )

        # Filter to only accessible menus
        accessible_menus = [item for item in menu_items if item.id in accessible_ids]

        # Get user's language for translation
        translations = None

        await user.fetch_related("language")
        if user.language and user.language.code != "en":
            translations = await get_translations_dict(env, user.language.code)

        menu_hierarchy = await build_hierarchy(accessible_menus, translations)
        return menu_hierarchy

    @route("/api/icon_names", methods=["GET"], auth="internal")
    async def icon_names(self, request: Request):
        """Every icon name the installed modules reference.

        The client ships a static registry of the icon names built into this repo;
        anything else — every icon a third-party app names — resolves from a full
        registry it has to fetch, which costs a visible beat the first time one
        renders. Handing it this set lets it warm that registry ahead of time, and
        only when the database actually contains a name it doesn't already have.
        """
        return await _collect_icon_names(env_ctx.get().db_name)

    @route("/api/settings_index", methods=["GET"], auth="internal")
    async def settings_index(self, request: Request):
        """The Setup screen's links, flattened for search.

        Config models live as `settingsLink`s on the Configuration form rather than as
        menus, so the command palette (which searches menus and records) needs this third
        source to be able to find them. Gated exactly as the rendered form gates them.
        """
        return await build_settings_index()

    @route("/api/load_action", methods=["POST"], auth="internal")
    async def load_action(self, request: Request):
        # Extract JSON from request body
        body = await request.json()
        action = body.get("action")
        model = body.get("model")
        record_id = body.get("record_id")
        global_filter = body.get("global_filter")
        if not action and not model:
            raise ValueError("Missing 'action' or 'model' in request body")

        if action:
            # Support both numeric ID and string identifier
            if isinstance(action, str) and not action.isdigit():
                action_data = await get_action(identifier=action, global_filter=global_filter, record_id=record_id)
            else:
                action_data = await get_action(int(action), global_filter=global_filter, record_id=record_id)
        else:
            action_data = await get_action(model=model, global_filter=global_filter, record_id=record_id)
        return action_data

    #########################
    ####LOAD FORM############
    #########################

    @route("/api/load_view", methods=["POST"], auth="internal")
    async def load_view(self, request: Request):
        body = await request.json()  # Extract JSON body
        view_ref = body.get("view_ref")  # Get the form_identifier field
        model = body.get("model")

        type = body.get("type")

        # An analytical view can be asked for by SPEC — {row_fields, column_fields,
        # measures} — rather than taken from its saved definition. That is how a caller
        # gets "sales by region by quarter" without a `UiView` existing for it. Every
        # token in the spec is validated against the model's fields by the constructor
        # before anything is built from it.
        spec = body.get("spec")

        # A row dialog's Form for a line model that has none is built from the list the row
        # is edited in (`construct_form_view_from_list`), minus the row's link back to the
        # record it is open from. Only consulted when no Form view exists.
        columns_of = body.get("columns_of")
        backref = body.get("backref")

        if not view_ref and not model:
            raise ValueError("Missing 'view_ref' or 'model' in request body")

        from fullfinity.engine.ormcache import view_cache

        env = env_ctx.get()

        # Cache key: view_ref OR "model:X:type:Y", made license-aware so the resolved arch
        # (which excludes enterprise inherited-view sections when unlicensed) isn't shared
        # across license states.
        from fullfinity.engine.base import enterprise_licensed

        _lic = "lic" if await enterprise_licensed(env) else "unlic"
        base_cache_key = view_ref if view_ref else f"model:{model}:type:{type}"
        if spec:
            # The spec IS the view when one is given — without it in the key, the first
            # spec's pivot would be served for every later one, which looks like the
            # grouping silently ignoring what was asked for.
            import hashlib
            import json as _json

            digest = hashlib.sha256(
                _json.dumps(spec, sort_keys=True, default=str).encode()
            ).hexdigest()[:16]
            base_cache_key = f"{base_cache_key}:spec:{digest}"
        cache_key = f"{base_cache_key}::{_lic}"
        cached = view_cache.get(env.db_name, cache_key)

        if cached is not None:
            # Cache hit — use pre-resolved view, arch, fields, model_registry.
            # Translation still runs per-request (user-language specific).
            instance_id = cached["instance_id"]
            instance_model = cached["model"]
            instance_type = cached["type"]
            instance_identifier = cached["identifier"]
            arch = cached["arch"]
            fields = cached["fields"]
            model_registry = cached["model_registry"]
            inheritance_warnings = []
        else:
            if view_ref:
                UiView = get_model("UiView")
                instance = await UiView.filter(identifier=view_ref).first()
                if not instance:
                    raise ValueError("Unable to load requested view")

            elif model and type:
                # The model's OWN view — lowest priority wins, as everywhere else that finds
                # "the model's form" by itself (an unordered `.first()` here could open a
                # model's quick-create form in place of its real one).
                instance = await model_own_view(model, type.capitalize())
                # If no view found for model+type, fall through to dynamic construction (do not cache).
            else:
                raise ValueError(status_code=401, detail="Missing 'type' in request body")

            if instance:
                resolved_view = await resolve_inheritance(instance)
                arch, fields = await process_views(
                    resolved_view.arch, view_model=instance.model, view_type=resolved_view.type
                )
                model_registry = get_registry(instance.model)
                inheritance_warnings = getattr(resolved_view, "_inheritance_warnings", [])

                instance_id = instance.id
                instance_model = instance.model
                instance_type = instance.type
                instance_identifier = instance.identifier

                view_cache.set(
                    env.db_name,
                    cache_key,
                    {
                        "instance_id": instance_id,
                        "model": instance_model,
                        "type": instance_type,
                        "identifier": instance_identifier,
                        "arch": arch,
                        "fields": fields,
                        "model_registry": model_registry,
                    },
                )
            else:
                # No persisted view — will fall through to dynamic construction below.
                instance_id = None
                instance_model = None
                instance_type = None
                instance_identifier = None
                arch = None
                fields = None
                model_registry = None
                inheritance_warnings = []

        if instance_id:
            # Licensed-capability gate. `process_views` above already refuses to hydrate a gated
            # view's arch, but this route reports the TYPE back and the client dispatches on it —
            # so without this the shell would mount an enterprise renderer over an empty arch
            # instead of saying what happened. Applied after the cache on both paths (the cache
            # stores the declared type; the swap is the request's own answer).
            capability_allows = await capability_gate()
            if capability_allows is not None and not capability_allows(instance_type):
                instance_type = LOCKED_CAPABILITY
                arch, fields = [], []

            # Translate arch based on user's language
            arch = await translate_view_for_user(env, arch)

            # Inheritance operations that failed to apply are told to whoever loaded the view,
            # on this response — a fact about the screen they are opening, not about them, so
            # it is not pushed to their other tabs.
            if inheritance_warnings:
                failed_count = len(inheritance_warnings)
                warning_details = ", ".join(f"{w['child_view']}: {w['target']}" for w in inheritance_warnings[:3])
                if failed_count > 3:
                    warning_details += f" (+{failed_count - 3} more)"
                client_notice(
                    f"{failed_count} operation(s) failed: {warning_details}",  # i18n: diagnostic
                    title="View Inheritance Warning",  # i18n: diagnostic
                    color="orange",
                )

            view = {
                "model": instance_model,
                "views": [
                    {
                        "id": instance_id,
                        "type": instance_type,
                        "identifier": instance_identifier,
                        "arch": arch,
                        "fields": fields,
                    }
                ],
                "model_registry": model_registry,
                # Canonical model metadata (same builder as action composition), so an
                # on-demand view carries the same `model_meta` — notably `transient`,
                # which lets a transient wizard's grid be inline-edited without a grant.
                "model_meta": await build_model_meta(instance_model),
            }
            # A Search view asked for on its own is a search being hosted outside a page
            # (a line grid's catalog): it needs the user's saved searches for the model,
            # which a page gets from its action payload — the same query, one helper.
            if instance_type == "Search":
                from fullfinity.engine.action_builder import user_filters_for_model

                view["user_filters"] = await user_filters_for_model(Q(model__name__eq=instance_model))
                # Saving a view records which model it searches — a page has this from its
                # action (`model_id`); a hosted search has only this.
                registry_row = await get_model("ModelRegistry").filter(name=instance_model).first()
                view["model_id"] = registry_row.id if registry_row else None

            return view

        else:
            # DYNAMICALLY CONSTRUCT THE VIEW
            registry = get_registry(model)

            from_list = (
                await construct_form_view_from_list(model, columns_of, drop_field=backref)
                if type == "Form" and columns_of
                else None
            )
            if from_list:
                constructed_view, fields = from_list
            elif type == "Form":
                constructed_view, fields = await construct_form_view(model, registry)
            elif type == "List":
                constructed_view, fields = await construct_list_view(model, registry)
            elif type == "Kanban":
                constructed_view, fields = await construct_kanban_view(model, registry)
            elif type == "Pivot":
                constructed_view, fields = await construct_pivot_view(model, registry, spec)
            elif type == "Chart":
                constructed_view, fields = await construct_chart_view(model, registry, spec)
            else:
                raise ValueError("Unable to load or construct requested view")

            # Translate arch based on user's language
            env = env_ctx.get()
            translated_arch = await translate_view_for_user(env, constructed_view.get("arch"))

            view = {
                "model": model,
                "views": [
                    {
                        "id": 999,
                        "type": type,
                        "identifier": f"{model}_{type}_view",
                        "arch": translated_arch,
                        "fields": fields,
                    }
                ],
                "model_registry": registry,
                "model_meta": await build_model_meta(model),
            }
            return view

    @route("/api/model/{model_name}/fields", methods=["GET"], auth="internal")
    async def get_model_fields(self, request: Request, model_name: str):
        """
        Get field definitions for a model.

        Generic model introspection used by core features (e.g. the export
        field picker drilling into a relational field's target model). Kept in
        core — not the optional builder module — so it is always available.
        """
        registry = get_registry(model_name)

        if not registry:
            raise HTTPException(status_code=404, detail=f"Model '{model_name}' not found")

        fields = []
        for field_name, field_info in registry.items():
            # Skip internal fields
            if field_name in ["id", "created_date", "updated_date"]:
                continue

            readonly = field_info.get("readonly", False)
            calculate = field_info.get("calculate")
            setter = field_info.get("setter")
            # Settable = a value can be written to it (by an import, an automation, a form).
            # A readonly field, or a computed field WITHOUT a setter, is not settable.
            settable = not readonly and not (calculate and not setter)
            fields.append(
                {
                    "name": field_name,
                    "type": field_info.get("type"),
                    "description": field_info.get("description", field_name),
                    "required": field_info.get("required", False),
                    "readonly": readonly,
                    "settable": settable,
                    "calculate": bool(calculate),
                    # A STORED calculated field is a real column — filterable like any other.
                    "store": bool(field_info.get("store", True)),
                    "related_model": field_info.get("related_model"),
                    "choices": field_info.get("choices"),
                    # A deprecated custom field is still resolvable (kept for existing
                    # references) but should not be offered for NEW use — the Builder palette
                    # filters on this.
                    "deprecated": field_info.get("deprecated", False),
                }
            )

        return {"model": model_name, "fields": fields}

    @route("/api/model/{model_name}/automation-methods", methods=["GET"], auth="internal")
    async def get_automation_methods(self, request: Request, model_name: str):
        """The instance methods a model surfaces to the "Call Method" automation action:
        [{name, label, doc}]. Kept in core (not the enterprise Builder) so the free
        automation form's method picker works too."""
        from fullfinity.engine.automation_registry import automation_methods

        surfaced = automation_methods(model_name)
        return {
            "model": model_name,
            "methods": [
                {"name": name, "label": info["label"], "doc": info["doc"]}
                for name, info in sorted(surfaced.items())
            ],
        }

    ########################
    ####GET PERMISSIONS#####
    ########################

    @route("/api/load_profile", methods=["GET"], auth="internal")
    async def load_profile(self, request: Request):
        env = env_ctx.get()
        user_id = env.user.id if env.user else env.user_id

        cached_user_data = env.user_registry
        if cached_user_data is None:
            raise HTTPException(status_code=401, detail="Unauthorized")
        user_permission = cached_user_data.get(user_id)
        if user_permission is None:
            raise HTTPException(status_code=401, detail="Unauthorized")

        # Follow the device's time zone while the user lets it. The app reports it in the same
        # `ff_tz` cookie public pages use, so there is one signal for both. A change refreshes
        # the registry (and pushes a re-fetch to the user's other tabs); this response is
        # corrected in place so the tab that reported it is right immediately.
        from fullfinity.engine.locale_format import TZ_COOKIE

        device_zone = request.cookies.get(TZ_COOKIE)
        if device_zone:
            me = await get_model("User").filter(id=user_id).first()
            if me and await me.adopt_device_timezone(device_zone):
                user_permission["timezone"] = me.timezone

        # Add configuration state
        from fullfinity.engine.licensing import (
            _get_config_state,
            get_identity_blob,
            get_saas_portal_url,
            is_enterprise_module,
        )

        config_state = await _get_config_state(env)

        # Seat status for the over-limit banner (enterprise only; _maxUsers 0 => no cap). The
        # AUTHORITATIVE enforcement is the engine login gate — this is only what the UI reads to
        # show an admin an "X of Y seats used" warning (esp. during the signed grace window).
        _seat_cap = config_state.get("_maxUsers") or 0
        if _seat_cap:
            from fullfinity.engine.licensing.seats import billable_user_q

            # The SAME predicate the authoritative login gate enforces, imported rather than
            # restated — the number an admin reads and the number that blocks a login have to
            # answer one question, and a second copy is how they drift apart.
            _seat_used = await get_model("User").filter(billable_user_q()).count()
            config_state["_seatUsed"] = _seat_used
            config_state["_seatOver"] = _seat_used > _seat_cap

        # Does this install carry ANY enterprise module? Everything the licence UI does hangs off
        # this: the countdown banner, the tier footer, and — once grace lapses — whether the
        # install enters the blocked state at all. A false answer here is silent.
        #
        # The INSTALLED-MODULE list is the authority, not the model registry. Roughly half our
        # enterprise modules own no model of their own — they extend free ones via `__inherit__`
        # (einvoice, the shipping carriers, integration_amazon, the l10n report packs, …). Those
        # never appear as a distinct `_module` on any registry entry, so a registry scan reported
        # `false` for an install running nothing but them: no banner, no countdown, no blocker,
        # ever. Keyed on the module identifier, which is what `_ENTERPRISE_MODULES` keys on too.
        #
        # The registry scan is kept as a second signal rather than replaced. `get_installed_modules`
        # answers `{"core"}` for a database whose cache it has not built, and reading that as "no
        # enterprise modules" would be a fail-OPEN. Two signals, OR'd: this can only ever detect
        # more than the old code did, never less.
        from fullfinity.engine.module_registry import get_installed_modules

        _mods = {m for m in (get_installed_modules(env.db_name) or set()) if m}
        for model_info in (env.model_registry or {}).values():
            owner = model_info.get("_module")
            if owner:
                _mods.add(owner)
        config_state["_x"] = any(is_enterprise_module(mid) for mid in _mods)
        config_state["_portal"] = get_saas_portal_url(env.db_name)

        # Engine version (shown in the sidebar tier footer, e.g. "Fullfinity Enterprise v1.0").
        from fullfinity.engine import __version__ as _engine_version

        config_state["_ver"] = _engine_version
        # Whether this database may reach the outside world (engine.environment): None when it
        # is live, "copy" for a copy nobody has adopted, "environment" when the server is
        # configured as test/staging. The shell shows every user a notice when it is not None,
        # so nobody mistakes a copy for production; an administrator can adopt a copy from it.
        from fullfinity.engine.environment import not_live_reason

        config_state["_notLive"] = await not_live_reason()
        # What fullfinity.com announces (a release, an event) that this person has not closed —
        # drawn under the header, below any notice about the installation itself.
        config_state["_announcement"] = await get_model("Announcement").shown_to(user_id)
        user_permission["_config"] = config_state

        # Signed shell identity (product name + logo geometry). The client renders its brand
        # chrome only from this verified blob, falling back to a neutral mark if it fails to
        # verify — so rebranding requires forging a signature (impossible without the offline
        # key) or patching the compiled bundle, not editing frontend source. Overriding this
        # route to inject a different identity gains nothing: an unsigned blob is rejected.
        user_permission["_identity"] = get_identity_blob()

        # How many companies this DATABASE holds — not how many this user is allowed into.
        # The client hides every Company-bound widget while there is only one company (there
        # is nothing to pick); it must stop hiding them the moment a second one exists, or
        # the only fields that can GRANT a company (User.allowed_companies / default_company)
        # vanish exactly when they are needed and nobody can be let into the new company.
        # Elevated because this is a property of the database: the Company record rule would
        # otherwise narrow the count to the reader's own company selection.
        with elevate():
            user_permission["company_count"] = await get_model("Company").filter().count()

        # The acting company's country (ISO 3166 alpha-2, lowercase) — what a phone number
        # typed without its country code is read in, so the phone widget opens on the same
        # country the server will assume. None when the company has no country.
        user_permission["company_country"] = None
        acting = await get_model("Company").filter(id=env_ctx.get().company_id).first() if env_ctx.get().company_id else None
        if acting is not None and acting.country_id:
            await acting.fetch_related("country")
            code = (acting.country.code or "").strip().lower()
            user_permission["company_country"] = code if len(code) == 2 else None

        # The time zones of this user's companies, from the server's own table, and the company
        # being acted for: a form rule's D('today') is judged on the record's company's day in
        # the browser exactly as the server judges it (app/src/utils/companyDay.js).
        zones = env.company_zones() or {}
        company_ids = {company["id"] for company in env.allowed_companies} | {env.company_id}
        user_permission["company_zones"] = {str(cid): zones.get(cid) for cid in company_ids if cid}
        user_permission["acting_company_id"] = env.company_id

        # Per-user onboarding state (dismissed cards/steps, seen tours, dismissed action
        # help) — fetched fresh so the client reads dismissals synchronously from the
        # profile it already loads once at startup, no per-view round-trip.
        user_rec = await get_model("User").filter(id=user_id).first()
        user_permission["onboarding_state"] = user_rec.onboarding_state if user_rec else {}

        # A new database opens on its first-run setup screen for an administrator, until one
        # finishes or skips it. Everyone else gets the ordinary shell meanwhile.
        from fullfinity.modules.core.first_run import setup_pending

        is_admin = "core_admin" in (env.user_data or {}).get("group_names", [])
        user_permission["setup_pending"] = is_admin and await setup_pending()

        return user_permission

    @route("/api/environment/adopt", methods=["POST"], auth="internal")
    async def adopt_live_database(self, request: Request):
        """This Is My Live Database: make a copy the live database, from the notice the shell shows.

        The same act as `fullfinity-server adopt`. Administrator-only — it lets the database
        email customers and charge cards — and refused while the server itself is configured as
        test/staging, which no database-level decision can override.
        """
        from fullfinity.engine.environment import REASON_ENVIRONMENT, adopt, not_live_reason

        env = env_ctx.get()
        if "core_admin" not in (env.user_data or {}).get("group_names", []):
            raise AccessError(t("Only an administrator can make this the live database."))
        reason = await not_live_reason()
        if reason == REASON_ENVIRONMENT:
            raise UserError(t(
                "This server is set up as a test environment, so no database on it can contact "
                "customers. That is changed in the server's configuration."))
        if reason is not None:
            await adopt(env.conn)
        return {"not_live": await not_live_reason()}

    @route("/api/announcements/{announcement_id}/dismiss", methods=["POST"], auth="internal")
    async def dismiss_announcement(self, request: Request, announcement_id: int):
        """The × on an announcement: the signed-in person does not see it again."""
        env = env_ctx.get()
        user_id = env.user.id if env.user else env.user_id
        await get_model("Announcement").dismiss_for(announcement_id, user_id)
        return {"dismissed": True}

    # The licence lifecycle endpoints (/api/config/activate, /deactivate,
    # /enterprise_modules, /downgrade_to_free) moved to the compiled engine at
    # fullfinity/engine/api/licensing.py. Paths are unchanged. They are enforcement
    # lifecycle, and enforcement does not belong in source the customer can edit — the
    # same reasoning that puts /auth/* in engine/api/auth.py rather than here.
