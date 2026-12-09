# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
# Engine-internal and deliberately not exported from `base` — the module runner is
# platform plumbing, not application code (see _system_operation below).
from fullfinity.engine.models import COMMAND_VERBS, RecordList, editable_computes, system_context, unfrozen_records
from contextlib import contextmanager, asynccontextmanager
import os
import importlib
import types
import base64
import json
import yaml
from fullfinity.modules.core.models._client_actions import app_reload
from fullfinity.modules.core.models.ui_menu import MENU_COLORS, get_deterministic_color
from fullfinity.modules.core.models.model import ModelRegistry
from fullfinity.engine.action_builder import clear_view_cache, LIST_COMMAND_PROPS
from fullfinity.engine.ormcache import invalidate_all_caches
from fullfinity.engine.yaml_data import load_data_yaml
from fullfinity.engine.shipped_revisions import SEED_SUBDIRS, resolve_file_references, revise_if_unedited
from fullfinity.engine.progress import StepProgress
from fullfinity.engine.model_registry_dump import dump_model_registry
from fullfinity.engine.version_gate import (
    engine_major, is_engine_compatible, manifest_requirement, meets_release,
)
from fullfinity.engine.integration_release_gate import is_withdrawn
from fullfinity.engine.license_gate import scope_license
from fullfinity.engine.db import quote_identifier
import random
import mimetypes


# Run-scoped registry of managed records (WindowAction/UiMenu/UiView/Group/
# ModelAccess/RecordRule) claimed — i.e. imported — during a single batch
# install/update, keyed by db_name → {(class_name, record_id): importing_module_name}.
# It lets each module's import cleanup hand off (instead of delete) a record that a
# DIFFERENT module re-imported in the same run. This is what makes relocating a
# managed record from one module to another safe on existing DBs: the new owner
# claims it, and the old owner — which no longer declares it — transfers ownership
# instead of deleting it. Populated/cleared by install_modules/update_modules.
_batch_claimed_managed = {}

# Record types a module's data files DECLARE, so the module owns them outright: each carries
# `module`, an update deletes the ones its owner stopped declaring (`_cleanup_managed_records`),
# and an uninstall deletes every one it owns (`_cleanup_module_records`). One list for both, in
# this order, because a type missing from either is a record that outlives its declaration with
# nothing raised. WebBlock was: a template extension patches someone ELSE's page, so a block a
# module stopped shipping — or a block of an uninstalled module — kept rendering into that page.
# CronJob is here so a removed cron stops firing next to its replacement.
_MANAGED_TYPES = ("WindowAction", "UiMenu", "UiView", "Group", "ModelAccess", "RecordRule", "CronJob",
                  "WebBlock")

# Fields the reset below must never touch: identity, ownership, audit stamps, and the
# archive flag. `active` is a USER's decision — these records archive from the UI — so
# switching a menu or a job back on because somebody deliberately switched it off would be
# the very class of bug this reset exists to fix. A module that wants to own it still can,
# by declaring `active:` in its YAML: a declared key always wins.
_MANAGED_RESET_EXEMPT = {
    "id", "identifier", "module", "active",
    "created_date", "updated_date", "created_by", "updated_by",
}

# CronJob is a managed record with a CLOCK: the scheduler writes `last_run`/`next_run` and
# no YAML ever mentions them, so resetting undeclared fields there would blank the
# bookkeeping of every shipped job on every module update. Everything else in the managed
# set is code-declared through and through — a view, menu, action, group, ACL or record
# rule has no state of its own — so the rule applies cleanly to those.
_FIELD_RESET_TYPES = {"UiView", "WindowAction", "UiMenu", "Group", "ModelAccess", "RecordRule"}


def _undeclared_field_resets(model, declared):
    """Fields to put back to their default because the module no longer declares them.

    For these record types the module's declaration IS the record. That was already true
    at the record level — `_cleanup_managed_records` deletes what a module stops declaring
    — and this carries the same rule down to the fields, which is where it used to stop: a
    value written by a line since deleted from the YAML, or by a DIFFERENT module patching
    this record, survived forever, because an import wrote only the keys it declared and
    nothing said "and clear the rest".

    That is what made a cross-module patch unremovable. Ecommerce narrows sales' Quotes
    list by writing `global_filter` onto sales' action; sales does not declare that key, so
    uninstalling ecommerce left behind a filter naming a column the uninstall had just
    dropped. Now sales' own re-import clears it, and any installed module that patches it
    re-applies straight after — updates expand to every dependent and run in dependency
    order, so the owner is always followed by its patchers within the same transaction.

    Only the OWNER's import resets (the caller checks `exists.module`): "undeclared" is a
    claim about a COMPLETE declaration, and a patcher writes a fragment of one. Reading a
    patcher's two-key stub as the whole record inverted the mechanism above — the same
    dependency order that lets a patcher re-apply after the owner also lets it wipe what
    the owner just wrote, and it writes last.

    Skipped: collections (their `link`/`set` command notation is a CONTRIBUTION mechanism,
    so "undeclared" cannot mean "clear"), derived and unstored values, a callable default
    (there is no record to evaluate it against), and a required field with no default
    (there is nothing safe to put back).
    """
    resets = {}
    for name, field in model._fields.items():
        if name in declared or name in _MANAGED_RESET_EXEMPT:
            continue
        if type(field).__name__ in ("ManyToMany", "OneToMany"):
            continue
        if field.calculate or field.related_field or getattr(field, "aggregate", None):
            continue
        if not field.store:
            continue
        default = field.default
        if callable(default) or (field.required and default is None):
            continue
        resets[name] = default
    return resets


def _reset_applies(class_name, existing, importing_module_name):
    """Whether THIS module's re-import of an existing record may reset undeclared fields.

    Only the record's owner may. "Undeclared" is a claim about a COMPLETE declaration, and
    a module patching another module's record writes a FRAGMENT of one — ecommerce adds a
    single `global_filter` key to sales' Quotes action, fleet a single one to maintenance's
    equipment action, accounting a `name` to invoicing's setup action and app menu.

    Un-gated, each of those stubs was read as the whole record and reset everything its
    owner declares. The same dependency order that lets a patcher re-apply after the owner
    (see `_undeclared_field_resets`) is what made it fatal: the patcher writes LAST, so the
    wipe outlived the owner's own re-import in the same transaction. `sale_quote_action`
    came out of `-u all` with `modes` empty and `search_view` NULL, and an
    action with no modes renders no view — the Quotes menu opened on a blank screen that
    never issued a data request.

    A record with no owner recorded (pre-dating ownership stamping) still resets, so the
    mechanism keeps working on older databases.
    """
    if class_name not in _FIELD_RESET_TYPES:
        return False
    owner = existing.module
    return not owner or owner == importing_module_name



async def _bump_cache_version(env, *, model_cache=False, user_registry=False):
    """Bump the DURABLE cross-worker cache version(s) INSIDE the current transaction, so the
    bump commits atomically with the install/uninstall/upgrade it signals.

    The version lives in the DB (params), not Valkey: a peer worker reads it on its own next
    transaction connection and rebuilds. Being atomic with the schema/module change, it can't
    be observed early (READ COMMITTED hides the uncommitted bump) and can't be lost to a Valkey
    restart (the failure that used to wedge workers into random "Model not found" 500s). This
    worker has already rebuilt its own caches in-line during the migration, so we just snap its
    LOCAL version up to the new value after commit to avoid a redundant rebuild on its next
    request. See engine/cache_version.py.
    """
    from fullfinity.engine.cache_version import bump_version, MODEL_CACHE_VERSION, USER_REGISTRY_VERSION

    new_model = await bump_version(env.conn, MODEL_CACHE_VERSION) if model_cache else None
    new_user = await bump_version(env.conn, USER_REGISTRY_VERSION) if user_registry else None
    db_name = env.db_name

    async def _sync_local():
        if new_model is not None:
            Env._model_cache_versions[db_name] = new_model
        if new_user is not None:
            Env._user_registry_versions[db_name] = new_user

    env.after_commit(_sync_local)


def _refuse_inside_a_test():
    """A test may not install or uninstall a module for real.

    It rebuilds the model caches and the user/access registry for the whole process, and the
    savepoint that rolls the test back restores rows, not those. What follows is silent and
    far away: tests in other modules see users, companies and permissions as the rolled-back
    install left them — a lead owned by nobody, a manager refused leave for their own report —
    in a long run only, with a different victim on every change. Patch the operation
    (`patch.object(Module, "install_modules", ...)`), as the module-system tests do, or reach
    the behaviour without the install (a country with no localization package)."""
    from fullfinity.engine.context import inside_test_ctx

    if inside_test_ctx.get():
        raise InternalError(  # i18n: diagnostic — aimed at the test's author
            "A test installed or uninstalled a module for real. That rebuilds process-wide "
            "caches a savepoint cannot undo, poisoning every later test. Patch the module "
            "operation, or reach the behaviour under test without an install."
        )


@contextmanager
def _system_operation():
    """Run a module install/update/uninstall as a SYSTEM operation.

    Installing a module is a database-wide administrative act, not a person browsing.
    It has no business inheriting whichever companies the admin happens to have ticked
    in the company switcher — yet an operation triggered from the UI arrives with that
    selection on the env, while the same operation from the CLI arrives with none.

    That divergence is a bug factory, and it shipped one: every install hook that loops
    companies ("does this company already have X? if not, create it") had its guard read
    filtered down to the selected companies, while the create it guards is an INSERT and
    is filtered by nothing. From the CLI the guard saw the row and skipped; from the UI it
    saw nothing and inserted a duplicate. Everything we test runs via the CLI, so the
    broken path was the one no suite ever exercised.

    Clearing the selection for the duration makes both paths identical — and identical to
    the path our tests cover. `system_context()` then keeps that empty selection meaning
    "no selection applies" rather than "this user is allowed no companies".
    """
    env = env_ctx.get()
    previous = env.active_company_ids
    env.active_company_ids = []
    try:
        with system_context():
            yield
    finally:
        env.active_company_ids = previous


@contextmanager
def _op_schema_window():
    """Open the schema-tolerance window for the whole module operation.

    A module operation runs against a database whose schema is, by definition, allowed to be
    behind the code — that is what it is there to fix. So its FIRST read already needs the
    tolerance, not just the reads after the manifest sync: `_acting_as_system_user` resolves
    the System user out of `sysuser` before anything else, and on a database that predates a
    newly-declared `User` field that SELECT names a column Postgres doesn't have. The failure
    aborts the whole transaction, so the error that surfaces is an unrelated statement's
    `InFailedSQLTransactionError` — the original is only visible in the Postgres log. See
    `Env.schema_window`; nested opens (update_module_list, perform_migration) are counted.

    It also opens the operation's BEFORE-THE-SYNC phase (`Env.before_schema_sync`): until
    `perform_migration` has synced the schema, the operation reads files and the `module`
    table and writes nothing — the engine refuses the write. Manifest-derived records are
    applied after the sync.

    A no-op with no env — a caller with no database has nothing to tolerate.
    """
    from fullfinity.engine.env import Env

    env = env_ctx.get()
    if env is None:
        yield
        return
    with Env.schema_window(env.db_name), Env.before_schema_sync(env.db_name):
        yield


@asynccontextmanager
async def _acting_as_system_user():
    """Run a module operation AS the seeded System user (``core_system_user``).

    From the CLI `env.user` is None, which crashes any install/data hook or computed field
    that reads it (created_by, approval visibility, …). A module op is the system acting, so
    it should carry the System user, present on every DB after the first core install. No-op
    if it can't be resolved yet — the narrow window during the very first core install, before
    the user row is seeded (genuinely user-dependent hooks must still tolerate None there)."""
    env = env_ctx.get()
    previous = env.user
    sys_user = None
    try:
        sys_user = await get_model("User").filter(identifier="core_system_user").first()
    except Exception as e:
        # The very first core install: the users table/model may not exist yet when this
        # runs. Proceed without a system user — the seed hasn't happened, so there's nothing
        # to act as, and genuinely user-dependent hooks tolerate None in that narrow window.
        #
        # LOG it: this read is the operation's first, so anything it swallows silently is
        # also the error that aborted the transaction, and every later statement then fails
        # with an `InFailedSQLTransactionError` naming an innocent bystander. Callers open
        # `Env.schema_window` around this so a column the DB lacks no longer lands here.
        logger.warning(f"No system user resolved for this module operation: {e}")
        sys_user = None
    if sys_user is not None:
        env.user = sys_user
    try:
        yield
    finally:
        env.user = previous


def _defer_module_op_release(db_name):
    """Release the module-operation gate (the exclusive advisory lock) once the
    transaction settles. Registered on BOTH commit and rollback so waiting
    workers/coroutines are always freed — but only after settle, so while the op is in
    flight peekers keep seeing it (and keep waiting) instead of proceeding against the
    uncommitted state.

    Commit ALSO tells every connected client to boot again. A module operation rewrites the
    application's definition — models, menus, views, access rules — and each running tab
    caches all of that for the lifetime of the page (the client memoizes its model registry
    on exactly this promise). Without the frame those tabs keep rendering the old
    application against the new database until somebody happens to press F5. Commit only:
    a rolled-back operation changed nothing, and it is sent AFTER the release above so a
    client that reloads immediately doesn't arrive back at a closed gate.

    Registered once per top-level operation — every call site is guarded by
    ``newly_acquired``, so a nested install/update contributes no second frame."""
    from fullfinity.engine import module_op_lock
    from fullfinity.engine.websocket import broadcast_app_reload

    env = env_ctx.get()

    async def _run():
        await module_op_lock.release(db_name)

    async def _notify_clients():
        try:
            await broadcast_app_reload(db_name)
        except Exception as e:
            # A dropped frame costs a stale tab until its next manual refresh. It must
            # never fail an operation that has already committed.
            logger.warning(f"Could not tell connected clients to reload: {e}")

    env.after_commit(_run)
    env.after_rollback(_run)
    env.after_commit(_notify_clients)


MODULE_CATEGORIES = [
    {
        "data_type": "ModuleCategory",
        "name": "Core",
        "identifier": "module_category_core",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Integrations",
        "identifier": "module_category_integrations",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Sales",
        "identifier": "module_category_sales",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Accounting",
        "identifier": "module_category_accounting",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Invoicing",
        "identifier": "module_category_invoicing",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Purchase",
        "identifier": "module_category_purchase",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Inventory",
        "identifier": "module_category_inventory",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Products",
        "identifier": "module_category_products",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Miscellaneous",
        "identifier": "module_category_misc",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Website",
        "identifier": "module_category_website",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Themes",
        "identifier": "module_category_themes",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Ecommerce",
        "identifier": "module_category_ecommerce",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Projects",
        "identifier": "module_category_projects",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Tools",
        "identifier": "module_category_tools",
    },
    {"data_type": "ModuleCategory", "name": "MRP", "identifier": "module_category_mrp"},
    {"data_type": "ModuleCategory", "name": "CRM", "identifier": "module_category_crm"},
    {
        "data_type": "ModuleCategory",
        "name": "Productivity",
        "identifier": "module_category_productivity",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Localization",
        "identifier": "module_category_localization",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Human Resources",
        "identifier": "module_category_hr",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Marketing",
        "identifier": "module_category_marketing",
    },
    {
        "data_type": "ModuleCategory",
        "name": "Bridges",
        "identifier": "module_category_bridges",
    },
]


def get_dependency_file_path(file_path: str, depends: str, extension: str = "") -> str:
    """
    Generate the dependency file path based on the given file path and dependency name.

    Args:
        file_path (str): The base file path.
        depends (str): The dependency name or file.
        extension (str): The file extension to use if not already present in `depends`.

    Returns:
        str: The normalized dependency file path.
    """
    base_dir = os.path.dirname(file_path)
    if extension != "" and not depends.endswith(f".{extension}"):
        depends = f"{depends}.{extension}"
    dependency_file_path = os.path.normpath(os.path.join(base_dir, depends))
    return dependency_file_path


# identifier -> defining file, per module directory. Built once per process: a module's
# YAML set is fixed for the lifetime of the process, and the index is consulted for every
# imported file.
_MODULE_IDENTIFIER_INDEX: dict[str, dict[str, str]] = {}

# Subdirectories a module's seed records are read from, in import order.
IMPORT_SUBDIRS = list(SEED_SUBDIRS)  # one list, shared with engine/shipped_revisions.py

# The Apps tile of a module that declares no icon (only modules we ship must declare one).
DEFAULT_MODULE_ICON = "Package"


def _module_identifier_index(module_path: str) -> dict[str, str]:
    """
    Map every `identifier:` a module declares to the file that defines it.

    Cross-file references inside one module used to resolve only because the defining
    file happened to be imported first, and the import order was `os.listdir` order —
    filesystem-dependent, so the same tree installed on one machine and failed on
    another. The index lets an unresolved reference pull in its defining file the same
    way an explicit `depends:` does.
    """
    cached = _MODULE_IDENTIFIER_INDEX.get(module_path)
    if cached is not None:
        return cached

    index: dict[str, str] = {}
    for subdir in IMPORT_SUBDIRS:
        fs_path = os.path.join(module_path, subdir)
        if not os.path.isdir(fs_path):
            continue
        for file_name in sorted(os.listdir(fs_path)):
            if file_name.startswith("_") or not file_name.endswith((".json", ".yaml", ".yml")):
                continue
            file_path = os.path.join(fs_path, file_name)
            try:
                with open(file_path, "r") as fh:
                    entries = yaml.safe_load(fh) if file_name.endswith((".yaml", ".yml")) else json.load(fh)
            except Exception:
                # A malformed file raises with its own message when it is actually
                # imported; indexing must not be the thing that reports it.
                continue
            if isinstance(entries, dict):
                entries = [entries]
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                identifier = entry.get("identifier")
                # First file wins — a duplicate identifier is a separate error, and the
                # import itself reports it.
                if isinstance(identifier, str) and identifier and identifier not in index:
                    index[identifier] = file_path

    _MODULE_IDENTIFIER_INDEX[module_path] = index
    return index


def _validate_uimenu_definition(data, file_path):
    """Validate UiMenu definition, especially visible_setting Q-expression."""
    from fullfinity.engine.q_expression_utils import validate_config_q_expression

    identifier = data.get("identifier")
    visible_setting = data.get("visible_setting")

    if visible_setting:
        is_valid, error_message = validate_config_q_expression(visible_setting)
        if not is_valid:
            raise ValueError(f"{file_path} : UiMenu {identifier} has invalid visible_setting: {error_message}")


# Arch-node properties that hold a COLLECTION another module may also contribute to. These are JSON
# keys inside the arch blob, not ORM fields, so the importer's relational-command check never sees
# them — yet they carry exactly the same hazard, and their own notation (`add`/`remove`).
#
# Taken from the composer rather than retyped: this was a sixth hand-written copy of the same six
# names, and a property added there but missed here would silently lose its bare-list guard.
_ARCH_COLLECTION_PROPS = tuple(sorted(LIST_COMMAND_PROPS))


def _validate_modify_collection_commands(data, file_path):
    """A `modify` operation may not assign a collection property as a bare list.

    `modify` ASSIGNS. On a node another module owns, `groups: [my_group]` replaces the whole list
    rather than adding to it — silently discarding whatever anyone else contributed, last writer
    wins, no error. The result is a role that quietly cannot see a tab, months later, with nothing
    pointing at the cause.

    This is the same rule the importer already enforces for real M2M fields ("a bare list of
    identifiers is not valid — wrap it"), applied to the arch layer where the same notation means
    the same thing. Declarations are untouched: a node you are DEFINING has no existing list to
    clobber, so `groups: [my_group]` there is correct and stays readable.
    """
    arch = data.get("arch")
    operations = arch.get("operations") if isinstance(arch, dict) else None
    if not operations:
        return

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if (key in _ARCH_COLLECTION_PROPS and isinstance(value, list) and value
                        and not all(isinstance(item, (list, tuple)) for item in value)):
                    raise ValueError(
                        f"{file_path} : UiView {data.get('identifier')} modifies '{key}' with a bare "
                        f"list {value!r}. `modify` assigns, so this REPLACES the node's {key} and "
                        f"drops anything another module contributed. Use command notation to "
                        f"contribute: {key}: [['add', {value!r}]] to add, [['remove', [...]]] to remove."
                    )
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for operation in operations:
        if isinstance(operation, dict) and operation.get("action") == "modify":
            walk(operation.get("value"))


async def _validate_uiview_cross_references(data, file_path, current_env, local_uiviews):
    """
    Validate cross-references between views during batch module loading.

    This validates that embedded view references (via 'view' or 'form_identifier' properties)
    exist either in the current batch (local_uiviews) or in the database.

    Type 2 validation (field existence, Q-expressions, etc.) is done in UiView.save().
    """
    identifier = data.get("identifier")
    model_name = data.get("model")
    arch = data.get("arch")

    if not model_name or not arch:
        return  # Basic validation happens in UiView.save()

    registry_entry = current_env.model_registry.get(model_name)
    if not registry_entry:
        return  # Model validation happens in UiView.save()

    model_fields = registry_entry.get("fields", {})
    view_model_cache = {}

    async def resolve_view_model(view_ref):
        """Resolve a view reference to its model name."""
        if view_ref in view_model_cache:
            return view_model_cache[view_ref]
        if view_ref in local_uiviews:
            view_model_cache[view_ref] = local_uiviews[view_ref]
            return view_model_cache[view_ref]

        view_record = await current_env("UiView").filter(identifier=view_ref).first()
        if not view_record:
            raise ValueError(f"{file_path} : UiView {identifier} references missing view {view_ref}")
        view_model_cache[view_ref] = view_record.model
        return view_record.model

    async def validate_view_ref(view_ref, parent_field_name):
        """Validate that an embedded view's model matches the field's related model."""
        if not view_ref:
            return
        embedded_model = await resolve_view_model(view_ref)
        if parent_field_name:
            field_info = model_fields.get(parent_field_name)
            related_model = field_info.get("related_model") if field_info else None
            if related_model and embedded_model and related_model != embedded_model:
                raise ValueError(
                    f"{file_path} : UiView {identifier} embeds {view_ref} "
                    f"with model {embedded_model} on {parent_field_name} "
                    f"({related_model} expected)"
                )

    async def walk(node, parent_field_name=None):
        """Walk the arch tree looking for view references."""
        if isinstance(node, dict):
            current_field_name = parent_field_name

            # Track current field for context
            if node.get("type") == "field":
                field_name = node.get("name")
                if field_name and field_name in model_fields:
                    current_field_name = field_name

            # Check for view references in properties
            properties = node.get("properties")
            if isinstance(properties, dict):
                await validate_view_ref(properties.get("view"), current_field_name)
                prop_ctx = properties.get("ctx")
                if isinstance(prop_ctx, dict):
                    await validate_view_ref(prop_ctx.get("form_identifier"), current_field_name)

            # Check for view references in node ctx
            node_ctx = node.get("ctx")
            if isinstance(node_ctx, dict):
                await validate_view_ref(node_ctx.get("form_identifier"), current_field_name)

            # Recurse into children
            for key, value in node.items():
                await walk(value, current_field_name)

        elif isinstance(node, list):
            for item in node:
                await walk(item, parent_field_name)

    await walk(arch)


def _load_manifest(module_path):
    """Locate and parse a module's manifest. Returns the parsed dict, or None when the
    folder holds no manifest (not a module, or the folder is gone)."""
    for ext in (".yaml", ".yml", ".json"):
        candidate = os.path.join(module_path, f"manifest{ext}")
        if os.path.isfile(candidate):
            with open(candidate, "r") as fh:
                return json.load(fh) if ext == ".json" else yaml.safe_load(fh)
    return None


def _discover_module_catalog(module_paths=None):
    """DISCOVER: every module on disk, from its manifest — files only, no database.

    The first phase of every module operation, and the only one that runs before the schema
    sync. It answers what the sync needs (which modules exist, where, and what they depend
    on) without touching a table: the database may not have this release's tables and
    columns yet, so anything written now could name one that does not exist. The rows derived
    from it are written by `Module._apply_module_rows` once the schema matches the code.

    Returns {identifier: entry}; a later root's module of the same identifier replaces an
    earlier one, as the stored list always did.
    """
    from fullfinity.engine.config import get_config

    if module_paths is None:
        module_paths = get_config("MODULE_PATHS", ["modules"])
    if isinstance(module_paths, str):
        module_paths = [module_paths]

    catalog = {}
    for base_path in module_paths:
        if not os.path.isdir(base_path):
            logger.warning(f"Module path does not exist: {base_path}")
            continue
        # Sorted so modules are discovered in the same order on every machine — raw listdir
        # order is filesystem-dependent.
        for folder_name in sorted(os.listdir(base_path)):
            path = os.path.join(base_path, folder_name)
            if not os.path.isdir(path):
                continue
            manifest_data = _load_manifest(path)
            if manifest_data is None:
                continue

            module_name = manifest_data.get("name", folder_name)
            identifier = manifest_data.get("identifier", "")
            if identifier == "":
                raise ValueError(f"Identifier key for module {module_name} is missing")
            category = manifest_data.get("category", None)
            if category == "":
                raise ValueError(f"Manifest file for {folder_name} does not contain a category identifier")
            # An unreadable `requires` is the manifest gate's to report; here it falls back to the
            # running engine, as a manifest with no declaration does.
            requirement = manifest_requirement(manifest_data)
            catalog[identifier] = {
                "identifier": identifier,
                "name": module_name,
                "path": path,
                "category": category,
                # A module of somebody's own may leave the icon out (the manifest gate requires
                # it only of ours); Apps then shows a plain one instead of a blank tile.
                "icon": manifest_data.get("icon") or DEFAULT_MODULE_ICON,
                "description": manifest_data.get("description", ""),
                "publisher": manifest_data.get("publisher", ""),
                "license": manifest_data.get("license") or scope_license(path) or "",
                "dependencies": manifest_data.get("dependencies", []) or [],
                "implicit": manifest_data.get("implicit", False),
                "application": manifest_data.get("application", False),
                "fiscal_localization": manifest_data.get("fiscal_localization", False),
                # Engine major this app targets (defaults to the running engine's major when
                # a manifest predates the field — keeps old installs compatible; the manifest
                # gate requires it on shipped modules).
                "requires_engine": requirement[0] or engine_major(),
                "requires_release": requirement[1] or "",
                "manifest": manifest_data,
            }
    return catalog


def _composition_entry(entry):
    """A catalog entry in the shape the composition reads (`Env.fetch_installed_apps`)."""
    return {"name": entry["path"], "identifier": entry["identifier"], "dependencies": entry["dependencies"]}


def _graph_node(identifier, dependencies):
    """What the dependency walks (`build_dependency_graph`, `expand_uninstall_chain`) read."""
    return types.SimpleNamespace(identifier=identifier, dependencies=list(dependencies or []))


def _verify_module_python_requirements(module):
    """Fail loudly at install if a module declares external PyPI deps (`python_requirements` in its
    manifest) that aren't importable. The engine never auto-installs them, so the operator must
    provide them (or the app must vendor the code) — a clear error beats a runtime ImportError.
    Read straight from the manifest (no stored field needed); a no-op for modules that declare none."""
    import importlib.metadata
    import re

    manifest_path = os.path.join(module.path or "", "manifest.yaml")
    if not os.path.isfile(manifest_path):
        return
    try:
        with open(manifest_path) as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError):
        return
    reqs = data.get("python_requirements")
    if not isinstance(reqs, list):
        return
    missing = []
    for req in reqs:
        if not isinstance(req, str) or not req.strip():
            continue
        name = re.split(r"[<>=!~;\[ (]", req.strip(), maxsplit=1)[0].strip()
        if not name:
            continue
        try:
            importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(name)
    if missing:
        raise ConfigurationError(t(  # i18n: diagnostic
            "Module '{module}' needs Python package(s) that are not installed: {packages}. "
            "Install them in this environment (the engine will not auto-install them), or the "
            "app must vendor the code, before installing this module.",
            module=module.identifier, packages=", ".join(missing)))


async def _has_translations_column(conn, table) -> bool:
    """Does this table carry the per-record translation overlay at all?

    Only models declaring a `translate=True` field do, and a field may have been
    translatable at one name and not at the other — so every rewrite below asks first
    instead of assuming.
    """
    row = await conn.fetchrow(
        "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
        table,
        TRANSLATIONS_FIELD,
    )
    return row is not None


async def _carry_translation_key(conn, table, old_field, new_field):
    """Move a renamed field's per-record translations to its new name.

    Translations are keyed by the field's NAME inside the row's blob, so a rename that
    carried only the column would leave every translation of that field stranded under a key
    nothing reads — silently, and only on the first rename after the feature shipped. An
    entry already present under the new name wins: the code has been running at the new name,
    so what is stored there is current and the old key is the leftover.
    """
    if not await _has_translations_column(conn, table):
        return
    column = quote_identifier(TRANSLATIONS_FIELD)
    # Every parameter is cast explicitly. `jsonb_build_object` declares its arguments as
    # "any" and `->` is overloaded for text and integer keys, so Postgres cannot infer a
    # bare parameter's type here and refuses to prepare the statement at all
    # ("could not determine data type of parameter $2"). The failure is invisible until a
    # rename replays against a table that HAS a translations column — the guard above
    # returns early otherwise — so this stayed dormant until the first translatable field
    # was added to a table a ledger entry renames, and then broke uninstall outright.
    await conn.execute(
        f"UPDATE {quote_identifier(table)} SET {column} = ({column} - $1::text) || "
        f"jsonb_build_object($2::text, ({column} -> $1::text) || "
        f"COALESCE({column} -> $2::text, '{{}}'::jsonb)) "
        f"WHERE jsonb_typeof({column}) = 'object' AND {column} ? $1::text",
        old_field,
        new_field,
    )


async def _drop_translation_key(conn, table, field):
    """Drop a deleted field's per-record translations along with its column.

    Left behind, the blob accumulates keys nothing can read — and a later field reusing the
    name would silently inherit the dead one's translations.
    """
    if not await _has_translations_column(conn, table):
        return
    column = quote_identifier(TRANSLATIONS_FIELD)
    await conn.execute(
        # Cast for the same reason as `_carry_translation_key`: `-` and `?` are overloaded.
        f"UPDATE {quote_identifier(table)} SET {column} = {column} - $1::text "
        f"WHERE jsonb_typeof({column}) = 'object' AND {column} ? $1::text",
        field,
    )


def _ledger_max_id(module_path) -> int:
    """The highest change id in a module's schema ledger (0 when it has none) — where a fresh
    install's replay mark starts."""
    from fullfinity.engine.schema_changes import max_id

    return max_id(os.path.abspath(module_path)) if module_path else 0


async def _run_module_hook(identifier, path, op=None, **kwargs):
    """Run the hook `op` of the module at `path`, if it defines one (see Module.execute_hooks)."""
    if not path or not op:
        return

    # Get the base path and module folder name
    # path is stored as "base_path/module_name" (e.g., "modules/crm" or "custom_modules/crm")
    import sys

    base_path = os.path.dirname(path)
    module_folder = os.path.basename(path)

    # Get the absolute path to the base directory
    abs_base_path = os.path.abspath(base_path)

    # A first-party module is imported by its PACKAGE-QUALIFIED name
    # (`fullfinity.modules.barcode`), never as a bare top-level one.
    #
    # The bare form put `fullfinity/modules` on sys.path and imported `barcode` — and
    # any module of ours whose folder name matches an installed package then SHADOWS
    # that package for the rest of the process. Removing the path entry afterwards
    # does not undo it: the import is cached in `sys.modules` under the bare name, so
    # every later `import barcode` anywhere in the process gets our app module. That
    # is what silently stripped the barcode off POS receipts on any install carrying
    # the Barcode app — `barcode.writer` no longer existed.
    #
    # The same name boot and `Env._ensure_module_imported` import it under
    # (`module_import_name`) — a second rule here loaded every `custom/` module's
    # `__init__.py` again under its bare folder name.
    from fullfinity.engine.module_registry import module_import_name

    dotted, path_entry = module_import_name(os.path.join(abs_base_path, module_folder))
    path_added = False
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)
        path_added = True

    # The PACKAGE, not `<pkg>.__init__`. A package object already IS its `__init__.py`
    # namespace, so asking for the submodule builds a SECOND module object from the
    # same file — and importing it drags in the parent package first. When the hook
    # import is the first to touch a module, that ran its model files with no module
    # context and left them in `sys.modules` under their canonical names, so the real
    # loader's later import was a no-op and the models never registered at all. The
    # symptom was every base model reported "not found" at cache-build time.
    #
    # The context is set for the same reason `Env._ensure_module_imported` sets it:
    # whichever import happens to be first must still attribute the models correctly.
    from fullfinity.engine.router import set_current_module

    try:
        set_current_module(identifier)
        try:
            module = importlib.import_module(dotted)
        except ModuleNotFoundError as e:
            # Only the module's OWN package being absent means "no hooks here". A hook
            # file whose own import fails (a missing dependency, a typo'd import) is a
            # broken hook, and is raised like any other failure below.
            if e.name and (dotted == e.name or dotted.startswith(e.name + ".")):
                return
            raise
        finally:
            set_current_module(None)
        if hasattr(module, op):
            op_func = getattr(module, op)
            if isinstance(op_func, types.ModuleType):
                # A FILE named after the hook (`post_install.py` beside `__init__.py`).
                # Importing it binds the submodule as an attribute of the package, which
                # SHADOWS the function of the same name in `__init__.py` — and a module
                # is not callable, so the hook was skipped in complete silence. That is
                # how core's `post_install` stopped running: an empty leftover
                # `post_install.py` meant the three `default_*_user*_id` params were never
                # written, so every new user resolved no default groups and creating a
                # database died on "User Type is required". Loud, because nothing else
                # about a hook that never runs is observable.
                raise ConfigurationError(  # i18n: diagnostic — names a module
                    # identifier, a hook and a file path, for whoever wrote the module.
                    f"'{identifier}' has a file named {op}.py, which shadows the "
                    f"{op}() hook in its __init__.py and stops it ever running. "
                    f"Rename or remove {os.path.join(path, op + '.py')}."
                )
            if callable(op_func):
                import inspect
                from fullfinity.engine.env import Env

                sig = inspect.signature(op_func)
                # A module's own hook writes under its own contract: `pre_install` and
                # `pre_uninstall` are documented to run before the schema sync, so the
                # engine's refusal of writes there (`Env._pre_sync_dbs`) is not theirs.
                with Env.module_hook(env_ctx.get().db_name):
                    if sig.parameters and kwargs:
                        await op_func(**kwargs)
                    else:
                        await op_func()
    except Exception:
        # Raised, not swallowed. A hook IS part of the operation: invoicing's post_install
        # creates every company's chart and journals, core's writes the default user
        # groups. A failing hook used to be logged and dropped, so the install or update
        # reported success without its work — invoicing "installed" with no journal to
        # post to, discovered later as an unrelated-looking error. Raising rolls the
        # whole module operation back, which is what makes it safe to simply run again.
        logger.exception(f"The {op} hook of '{identifier}' failed ({path})")
        raise
    finally:
        # Clean up: remove the path we added
        if path_added and path_entry in sys.path:
            sys.path.remove(path_entry)


class Module(Model):
    _verbose_name = "Module"
    # `state` is the installer's own bookkeeping (To Install/Installed/...), written by the
    # module runner on every install, update and uninstall. Nothing locks: a freeze here
    # would stand between the installer and the records it maintains.
    _controlled_edits = []
    # The engine's own `identifier` field, redeclared only to make it searchable: the Apps
    # browser is searched by technical name as often as by title ("mrp_aps"). Everything else
    # matches the base declaration in engine/models.py.
    identifier = Char(max_length=255, clone=False, unique=True, index=True, track=False, searchable=True)
    name = Char(max_length=50, required=True)
    # Publisher shown to users. Declared in the manifest; for a first-party module this
    # is "Fullfinity, Inc." For a store app it is a display string only — the App Store's
    # verified `Publisher` record (bound to the identifier's owner) is the authoritative
    # identity, so intake never trusts a self-declared manifest value over it.
    publisher = Char(
        max_length=128,
        default="",
        description="Publisher",
        hint="The organization that publishes this app.",
    )
    # The module's licence, as an SPDX identifier: its own `license:` when the manifest declares
    # one (an App Store app must), else what Fullfinity's scope table gives the directory it is
    # in (Apache-2.0 for the open-source modules, the Enterprise licence for the licensed ones).
    license = Char(
        max_length=64,
        default="",
        description="License",
        hint="The terms this app's code is licensed under.",
    )
    state = Selection(
        choices=["To Install", "Installed", "Not Installed", "To Uninstall"],
        default="Not Installed",
        max_length=100,
        required=True,
    )
    dependencies = JSON()
    description = Text(required=True)
    path = Char(max_length=100)
    category = ManyToOne(
        "ModuleCategory",
        related_name="modules",
        required=True,
        on_delete="CASCADE",
    )
    icon = Char(max_length=100, required=True, description="App Icon")
    # Whether we ship it. To the people using a server every tile in Apps is the product, so one
    # somebody else built says so: "by <publisher>" and a Custom badge (fullfinity/fullfinity#327).
    first_party = Boolean(store=False, calculate="_compute_made_by", description="Made by Fullfinity")
    made_by = Char(max_length=160, store=False, calculate="_compute_made_by", description="Made By")
    custom_label = Char(max_length=20, store=False, calculate="_compute_made_by", description="Custom")
    color = Char(
        max_length=100,
        store=False,
        calculate="_compute_color",
        description="App Icon Color",
    )
    implicit = Boolean(
        default=False,
        description="Auto-install when all dependencies are installed",
    )
    auto_install_declined = Boolean(
        default=False,
        description="Auto-Install Declined",
        hint="Set when this module was uninstalled on purpose. `Not Installed` on its own "
        "cannot tell 'never installed' from 'removed deliberately', so without this an "
        "implicit module would come back at the next upgrade. Installing it explicitly "
        "clears the flag; it only ever describes a module that is not installed.",
    )
    application = Boolean(
        default=False,
        description="Application",
        hint="A standalone, user-facing application (shown in the curated Apps list). Off for "
        "bridges, localization, themes, gateways, infra layers and optional feature add-ons.",
    )
    fiscal_localization = Boolean(
        default=False,
        description="Fiscal Localization",
        hint="A country pack that brings a chart of accounts and taxes, offered by the Fiscal "
        "Localization setting. Declared by the manifest.",
    )
    requires_release = Char(
        max_length=20,
        description="Needs Release",
        hint="The lowest Fullfinity release this app runs on (its manifest's `requires`). Install "
        "refuses it on an older one. Blank: any release of its engine.",
    )
    requires_engine = Integer(
        default=1,
        required=True,
        description="Requires Engine Version",
        hint="The major engine version this app was built for. Compatibility holds within a "
        "major version and breaks across one, so install and upgrade refuse an app built for a "
        "different major version than the engine that is running.",
    )
    schema_applied_id = Integer(
        default=0,
        description="Schema Changes Applied",
        hint="Highest schema-change ledger id applied to this module's tables. An upgrade "
        "applies later entries only; a fresh install starts at the current maximum so "
        "historical changes don't replay.",
    )
    # Display-only "Enterprise" label for the Apps browser badge. Blank for free modules
    # so the Badge widget (which renders nothing for an empty value) hides itself — no
    # visible gate needed. Enterprise-ness is not stored; it is the compiled-in gate.
    enterprise_label = Char(
        max_length=20,
        store=False,
        calculate="_compute_enterprise_label",
        description="Enterprise",
    )

    @Model.calculate("name")
    async def _compute_color(self):
        """Compute module color deterministically based on module name."""
        for record in self:
            record.color = get_deterministic_color(record.name)

    @Model.calculate("path", "publisher")
    async def _compute_made_by(self):
        """Whether we ship the module, and for one somebody else built, "by <publisher>" — what
        the Apps screen shows so its users can tell (fullfinity/fullfinity#327)."""
        from fullfinity.engine.gate_scope import is_first_party

        for record in self:
            ours = bool(record.path) and is_first_party(record.path)
            record.first_party = ours
            record.made_by = (t("by {publisher}", publisher=record.publisher)
                              if not ours and record.publisher else "")
            # Blank for ours, so the badge shows only on a module somebody else built.
            record.custom_label = "" if ours else t("Custom")

    @Model.calculate("identifier")
    async def _compute_enterprise_label(self):
        """"Enterprise" for modules requiring a license (blank otherwise), so the Apps
        browser can badge them. Keyed on the compiled-in gate, not a stored flag."""
        from fullfinity.engine.licensing import is_enterprise_module

        for record in self:
            record.enterprise_label = (
                "Enterprise" if is_enterprise_module(record.identifier) else None
            )

    @staticmethod
    def _select_implicit_installable(implicit_modules, installed_ids, enterprise_licensed):
        """Which not-yet-installed implicit modules are eligible to auto-install right now.

        A candidate qualifies when all its dependencies are already installed, AND — for an
        enterprise addon — the install holds a valid enterprise license (`enterprise_licensed`,
        the once-resolved decision). Unlike the explicit-install path (which raises LicenseError),
        an unlicensed enterprise candidate is quietly dropped: a free customer just doesn't get
        the addon, and it auto-installs later on license activation (which re-runs this pass).

        A module the admin removed on purpose (`auto_install_declined`) is never a candidate.
        This pass runs on every install and every upgrade, so without that check "implicit"
        would mean *reinstalled forever* rather than *installed by default*: a deliberate
        uninstall would survive only until the next `-u all`, which on a hosted install is the
        next deploy. An explicit install clears the flag and hands the module back to this pass.

        Pure/synchronous so the selection rule is unit-testable without a real install.
        """
        from fullfinity.engine.licensing import is_enterprise_module

        selected = []
        for module in implicit_modules:
            if module.auto_install_declined:
                continue
            deps = module.dependencies or []
            if not all(dep in installed_ids for dep in deps):
                continue
            if is_enterprise_module(module.identifier) and not enterprise_licensed:
                continue
            selected.append(module)
        return selected

    async def install_implicit_modules(cls):
        """
        Auto-install modules marked as implicit if all their dependencies are installed.
        Called after update_module_list, immediate_install, and immediate_update.

        Enterprise addons marked implicit only auto-install when the enterprise license is
        active (see `_select_implicit_installable`); on an unlicensed install they are skipped
        and picked up later when a license is activated.
        """
        try:
            with elevate():
                # Get all installed module identifiers
                installed_modules = (
                    await cls.filter(state="Installed")
                    .with_fields("id", "identifier", "name", "state", "dependencies", "path", "implicit")
                    .all()
                )
                installed_ids = {m.identifier for m in installed_modules}

                # Get all implicit modules that are not yet installed
                # This query requires the 'implicit' column to exist
                implicit_modules = await cls.filter(implicit=True, state="Not Installed").all()

                # An enterprise addon may be marked implicit so a licensed customer gets it
                # automatically the moment its base app is present (they shouldn't have to hunt
                # the Apps menu). But implicit install must NOT drag an enterprise module onto an
                # unlicensed install — resolve the license once (only if an enterprise candidate is
                # actually present, to avoid the check on every module-list update).
                from fullfinity.engine.licensing import is_enterprise_module, _enterprise_licensed

                enterprise_licensed = True
                if any(is_enterprise_module(m.identifier) for m in implicit_modules):
                    enterprise_licensed = await _enterprise_licensed(env_ctx.get())

                # Sort by dependencies to install in correct order
                modules_to_install = cls._select_implicit_installable(
                    implicit_modules, installed_ids, enterprise_licensed
                )

                # Install each module (this may trigger recursive implicit installs)
                for module in modules_to_install:
                    # Re-check module state - a nested immediate_install() may have already installed it
                    current = await cls.filter(id=module.id).first()
                    if current and current.state == "Installed":
                        continue
                    logger.info(f"Auto-installing implicit module: {module.identifier}")
                    await module.immediate_install()
        except Exception as e:
            # If the 'implicit' column doesn't exist yet (migration hasn't run),
            # silently skip - implicit module installation will work after migration
            if "implicit" in str(e):
                logger.debug("Skipping implicit module check - column not yet migrated")
            else:
                raise

    async def _license_instance_id(cls):
        """A random id for THIS installation, reported with each licence check-in.

        Deliberately kept in Valkey and NEVER in the database. A licence binds to `_sys_node_ref`,
        which is a `params` row, so every install restored from one database dump reports the same
        node ref, the same token and the same seed — nothing in what was copied can distinguish
        them. Valkey is not in a database dump, so a clone finds no id and mints its own, and the
        licence server sees two installations instead of one.

        Writing this to `params` would therefore defeat its only purpose. `valstore` namespaces
        keys per database as well as per module, so two databases on one server — including a copy
        restored alongside its original — get different ids rather than sharing the box's.

        Losing it is harmless and expected: Valkey is a cache, and a redeploy mints a new id. The
        server treats an id CHANGING as nothing at all; only two ids alive at once mean anything.
        """
        import secrets

        from fullfinity.engine.context import env_ctx

        env = env_ctx.get()
        if env is None:
            return None

        store = env.valstore("core")
        # Locked so concurrent workers cannot mint two ids for one install, which would look
        # exactly like the duplicate this is meant to detect.
        async with store.lock("license_instance_id"):
            existing = await store.get("license_instance_id")
            if existing:
                return existing
            minted = secrets.token_urlsafe(16)
            await store.set("license_instance_id", minted)
            return minted

    async def refresh_license(cls):
        """Cron (daily): re-fetch the current license token from the server so entitlement changes
        — a seat downgrade / grace window (`u`/`gu`), or a revocation / cancellation — propagate
        without a manual re-activation. No-op on an unlicensed install; a transient server outage is
        left alone (the engine's grace covers it). Stores whatever token the server reports as
        current for this installation (a re-mint carries the new cap / grace)."""
        from datetime import datetime

        import httpx

        from fullfinity.engine.environment import is_live

        # A copy carries the live installation's token and node ref. Checking in with them would
        # report a second installation against the customer's real one — and a revocation reply
        # would delete a token the live database still needs. The copy keeps the token it has.
        if not await is_live():
            return

        Params = get_model("Params")
        token_param = await Params.filter(name="_sys_config_token").first()
        node_param = await Params.filter(name="_sys_node_ref").first()
        if not token_param or not token_param.value:
            return  # not activated -> nothing to refresh

        # A partner key lives in the same param as a customer token — activated the same way, on
        # the same screen — so which check-in to make is decided by what the token IS, not by where
        # it came from. A partner key binds to no installation, so it has no node ref to send.
        from fullfinity.engine.licensing.check import _verify_partner_token

        if _verify_partner_token(token_param.value, check_expiry=False):
            await cls._refresh_partner_key(token_param)
            return

        if not node_param or not node_param.value:
            return  # not activated -> nothing to refresh

        from fullfinity.engine.licensing.check import LICENSE_SERVER, _derive_seed, _invalidate_config_cache

        # Same node-ref-derived seed the engine verifier uses (see activate_config).
        config_seed = _derive_seed(node_param.value)
        # Which installation is reporting. Telemetry only — the server records it to tell two
        # installs of one licence apart; nothing here depends on the answer, so a failure to mint
        # it must not stop the refresh (an install that reports none is simply unattributed).
        try:
            instance_id = await cls._license_instance_id()
        except Exception:
            instance_id = None
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{LICENSE_SERVER}/api/licensing/validate",
                    json={
                        "_configToken": token_param.value,
                        "_nodeRef": node_param.value,
                        "_configSeed": config_seed,
                        "_instanceId": instance_id,
                    },
                )
                result = response.json()
        except Exception:
            return  # unreachable / bad response -> keep the current token (offline grace covers it)

        if not result.get("valid"):
            if result.get("reason") == "duplicate":
                # This licence is running on more than one installation and the grace window has
                # passed. KEEP THE TOKEN. Deleting it here would be unrecoverable: activation
                # refuses a second node ref, so a customer who then shuts down the other install —
                # exactly what we are asking them to do — would have nothing left to validate with
                # and no way to re-activate. Enterprise stops via the no-contact window below,
                # which is reversible the moment the duplicate is resolved.
                await cls._set_license_param("_sys_license_duplicate_blocked", "1")
                await _invalidate_config_cache()
                return
            # Only an explicit revocation drops the token (revoked, released, or cancelled —
            # enterprise then locks after the engine's grace). Anything else — an expiry, a
            # refusal this version does not recognise — KEEPS it: the engine already runs out a
            # lapsed token's grace on its own, and a customer who renews needs the binding to
            # receive the new key. Deleting on every refusal turned "the old key expired" into
            # "licence gone" on the first daily check, even for a licence already renewed.
            if result.get("reason") == "revoked":
                await token_param.delete()
                await _invalidate_config_cache()
            return

        # A successful check-in. This stamp is what the no-contact window measures from, so it is
        # written ONLY here — reaching the licence server is the whole point of it.
        await cls._set_license_param("_sys_license_validated_at", str(epoch_seconds(utc_now())))
        await cls._set_license_param("_sys_license_duplicate_blocked", None)
        # The duplicate deadline, if the server reported one. Display only, and refreshed from the
        # server every day — it is never computed locally, because a date in a customer database
        # is inherited by the next clone and reset by re-copying.
        await cls._set_license_param("_sys_license_duplicate_until", str(result.get("_duplicateUntil") or "") or None)

        # Store whatever the server reports as the current token — after a re-mint it carries the
        # new cap / grace; unchanged otherwise.
        new_token = result.get("_configToken") or token_param.value
        if new_token != token_param.value:
            await token_param.update(value=new_token)
        await _invalidate_config_cache()

    async def _refresh_partner_key(cls, token_param):
        """Daily check-in for a partner key — what makes it revocable, and what renews it.

        A partner key covers a partner's own development and demo databases and is bound to no
        installation, which is what makes it usable for someone creating and destroying databases
        all day. The check-in is what stops it also being permanent: the licence server resolves it
        every day, so revoking the licence stops every installation using it, and running more
        installations than it covers becomes visible rather than free.

        It also RENEWS. The server hands back a re-minted key as expiry approaches and it is stored
        right here, so a partner never pastes a key twice and a short expiry costs nobody anything.
        That is only possible because the key lives in `params`: a key in a config file could be
        replaced only by hand, by every partner, forever.

        Every failure leaves the install alone. The engine's rolling window is what eventually
        acts, and it is measured in weeks — an outage here must never disable a partner mid-build.
        """
        from datetime import datetime

        import httpx

        from fullfinity.engine.licensing.check import LICENSE_SERVER, _invalidate_config_cache

        try:
            instance_id = await cls._license_instance_id()
        except Exception:
            instance_id = None

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{LICENSE_SERVER}/api/licensing/validate_partner",
                    json={"_configToken": token_param.value, "_instanceId": instance_id},
                )
                result = response.json()
        except Exception:
            return  # unreachable -> unchanged; the rolling window covers it

        if not result.get("valid"):
            if result.get("reason") == "over_cap":
                # More installations than the licence covers. Recorded rather than acted on here,
                # so it clears the moment they shut one down and check in again.
                await cls._set_license_param("_sys_license_duplicate_blocked", "1")
                await _invalidate_config_cache()
            elif result.get("reason") in ("revoked", "expired"):
                # The entitlement is gone. Unlike a duplicate this is not something the customer
                # can resolve at their end, so the token goes.
                await token_param.delete()
                await _invalidate_config_cache()
            return

        renewed = result.get("_configToken")
        if renewed and renewed != token_param.value:
            await token_param.update(value=renewed)

        await cls._set_license_param("_sys_license_validated_at", str(epoch_seconds(utc_now())))
        await cls._set_license_param("_sys_license_duplicate_blocked", None)
        await _invalidate_config_cache()

    async def _set_license_param(cls, name, value):
        """Upsert (or clear) a licensing system param."""
        Params = get_model("Params")
        existing = await Params.filter(name=name).first()
        if value is None:
            if existing:
                await existing.delete()
            return
        if existing:
            await existing.update(value=value)
        else:
            await Params.create(name=name, value=value)

    async def update_module_list(cls, module_paths=None, skip_implicit_install=False):
        """
        Scan module paths for modules and write the module list (and everything derived from
        the manifests) to the database: DISCOVER, then APPLY, back to back.

        This is the STANDALONE refresh — the Apps screen's button, `--update-module-list`,
        database creation. It writes, so it needs a schema that matches the code. A module
        operation never calls it: an install, update or uninstall DISCOVERS at its top (files
        only), syncs the schema, and only then APPLIES (`_apply_module_rows` +
        `sync_integration_registry`), because a release that adds a column or table those
        records touch would otherwise abort every existing database's upgrade.

        Args:
            module_paths: List of paths to scan for modules. If None, uses MODULE_PATHS from config.
            skip_implicit_install: If True, skip auto-installing implicit modules at the end.
        """
        await cls._refuse_when_schema_is_behind()
        catalog = _discover_module_catalog(module_paths)
        with elevate():
            await cls._apply_module_rows(catalog)
            # Register the Integrations catalog from the manifests just applied.
            await cls.sync_integration_registry()
            # Auto-install implicit modules whose dependencies are now satisfied
            if not skip_implicit_install:
                await cls.install_implicit_modules()

    async def _schema_lag(cls):
        """What this database still lacks of the code it is running — the models and stored
        fields the code composes that the database's own registry (its last schema sync) does
        not have, and the schema-change ledger entries not yet replayed. Empty on a database
        that is up to date.

        The same comparison an upgrade makes (`get_registry_from_db` against the composed
        registry), asked without changing anything. It reads with raw SQL over columns that
        have always existed, so it is safe on a database whose schema is behind."""
        from fullfinity.engine.schema_changes import entries_after

        env = env_ctx.get()
        synced = await cls.get_registry_from_db()
        lag = []
        for name, model in env.model_registry.items():
            if model.get("_transient"):
                continue
            stored = synced.get(name)
            if stored is None:
                lag.append(name)
                continue
            have = set((stored.get("fields") or {}).keys())
            for field_name, info in (model.get("fields") or {}).items():
                if field_name in have or info.get("type") == "OneToMany" or info.get("store") is False:
                    continue
                lag.append(f"{name}.{field_name}")
        rows = await env.conn.fetch(
            "SELECT identifier, path, schema_applied_id FROM module WHERE state = 'Installed'"
        )
        for row in rows:
            if row["path"] and entries_after(os.path.abspath(row["path"]), row["schema_applied_id"] or 0):
                lag.append(row["identifier"])
        # A module whose code now lives under another identifier is carried only by a module
        # operation (`_carry_module_renames`) — until then the refresh would list its successor
        # as a second, uninstalled module.
        from fullfinity.engine.schema_changes import module_renames

        renamed = module_renames({mid: e["path"] for mid, e in _discover_module_catalog().items()})
        lag.extend(row["identifier"] for row in rows if row["identifier"] in renamed)
        return lag

    async def _refuse_when_schema_is_behind(cls):
        """The standalone module-list refresh writes records derived from the manifests, so it
        needs a schema that matches the code. On a database whose code was updated but which
        was not upgraded yet, it would write to tables and columns that do not exist — or, run
        as a partial upgrade, skip the renames and data steps only a full upgrade replays. So it
        stops and says what to do. An install, update or uninstall never comes here: it syncs
        the schema first (discover, sync, apply)."""
        lag = await cls._schema_lag()
        if lag:
            raise UserError(t(
                "This database has not been upgraded to the code it is running ({missing}). Run "
                "the upgrade first; the module list is refreshed as part of it.",
                missing=summarize_list(lag),
            ))

    async def _apply_module_rows(cls, catalog):
        """APPLY the discovered catalog: categories, one `Module` row per manifest, theme
        records, and the removal of modules whose code is gone.

        Runs only once the schema matches the code — after the sync of a module operation,
        or standalone on a synced database (`update_module_list`). Every field a manifest
        carries is written here, so a field new in this release is simply written; nothing
        before the sync needs to know it exists.
        """
        with elevate():
            for module_category in MODULE_CATEGORIES:
                category = (
                    await get_model("ModuleCategory").filter(identifier=module_category.get("identifier")).first()
                )
                if category is None:
                    cat_data = {k: v for k, v in module_category.items() if k != "data_type"}
                    (await get_model("ModuleCategory").create(**cat_data))

            categories = {}
            for identifier, entry in catalog.items():
                module_category_name = entry["category"]
                if module_category_name not in categories:
                    categories[module_category_name] = (
                        await get_model("ModuleCategory").filter(identifier=module_category_name).first()
                    )
                module_category = categories[module_category_name]
                if module_category is None:
                    raise ValueError(
                        f"Manifest file for {os.path.basename(entry['path'])} contains an invalid category identifier"
                    )

                # Integrations-category modules also get an Integration catalog row, but
                # that is a SEPARATE pass — see sync_integration_registry() for why.
                vals = {
                    "name": entry["name"],
                    "identifier": identifier,
                    "category": module_category,
                    "description": entry["description"],
                    "publisher": entry["publisher"],
                    "license": entry["license"],
                    "dependencies": entry["dependencies"],
                    "path": entry["path"],
                    "icon": entry["icon"],
                    "implicit": entry["implicit"],
                    "application": entry["application"],
                    "fiscal_localization": entry["fiscal_localization"],
                    "requires_engine": entry["requires_engine"],
                    "requires_release": entry["requires_release"],
                }
                module = await get_model("Module").filter(identifier=identifier).first()
                if module:
                    for key, value in vals.items():
                        setattr(module, key, value)
                    await module.save()
                else:
                    module = await get_model("Module").create(**vals)

                # Theme module auto-discovery: a Themes-category module gets a WebsiteTheme
                # record (a core model, always available).
                if module_category.name == "Themes":
                    await cls._apply_theme_record(module, entry)

            # Clean up modules whose code no longer exists. Gone means no manifest, not no
            # folder: a module removed by `git pull` leaves its folder behind whenever anything
            # untracked was in it (`__pycache__` always is), and a folder-only check kept every
            # such module — and its Integration catalog row — listed forever. A folder without
            # a manifest is not a module anywhere else either (`schema_baseline`).
            integrations_installed = await cls._integrations_module_installed()
            all_modules = await get_model("Module").filter().all()
            for module in all_modules:
                if module.path and not os.path.isfile(os.path.join(module.path, "manifest.yaml")):
                    # Module code was deleted - remove from database
                    # Only remove if not installed (state != "Installed")
                    if module.state != "Installed":
                        logger.info(f"Removing module '{module.identifier}' - its code no longer exists: {module.path}")

                        # Also remove associated WebsiteTheme if this was a theme module
                        # (skip calculated-field hydration — see _apply_theme_record).
                        theme = await (
                            get_model("WebsiteTheme")
                            .filter(theme_module__eq=module.id)
                            .skip_calculated_fields()
                            .first()
                        )
                        if theme:
                            logger.info(f"Removing theme '{theme.identifier}' - associated module removed")
                            await theme.delete()

                        # Same for its Integration catalog row. Integration.module is
                        # SET NULL, and a module-less Integration reads as a built-in
                        # with nothing to install (see Integration.get_state) — so
                        # leaving it behind would advertise a provider whose code is
                        # gone. Keyed on the module FK, so hand-made/demo providers
                        # (which have no module) are untouched.
                        if integrations_installed:
                            orphan = (
                                await get_model("Integration")
                                .filter(module__eq=module.id)
                                .skip_calculated_fields()
                                .first()
                            )
                            if orphan:
                                logger.info(
                                    f"Removing integration '{orphan.identifier}' - associated module removed"
                                )
                                await orphan.delete()

                        await module.delete()
                    else:
                        logger.warning(
                            f"Module '{module.identifier}' code no longer exists ({module.path}) "
                            "but module is installed. Uninstall it first to remove."
                        )

    async def _apply_theme_record(cls, module, entry):
        """Create/refresh the WebsiteTheme record of a Themes-category module."""
        identifier = entry["identifier"]
        path = entry["path"]
        with elevate():
            # Existence check + identity upsert only — skip calculated-field hydration.
            # WebsiteTheme is a core model, but the website module adds a store=False
            # `is_current_theme` that queries the `website` table, which a database without
            # the website app does not have; module-registry maintenance never needs that UI
            # field.
            theme = await (
                get_model("WebsiteTheme")
                .filter(identifier=identifier)
                .skip_calculated_fields()
                .first()
            )

            # Read theme thumbnail from manifest
            theme_image_path = entry["manifest"].get("image", "")
            base64_str = None
            if theme_image_path:
                binary_full_path = os.path.join(path.rstrip("/"), theme_image_path.lstrip("/"))
                if os.path.isfile(binary_full_path):
                    with open(binary_full_path, "rb") as binary_file:
                        mime_type, _ = mimetypes.guess_type(binary_full_path)
                        binary_data = base64.b64encode(binary_file.read()).decode("utf-8")
                        base64_str = f"{os.path.basename(binary_full_path)};data:{mime_type};base64,{binary_data}"

            theme_vals = {
                "name": entry["name"],
                "identifier": identifier,
                "description": entry["description"],
                "theme_module": module.id,
            }
            if base64_str:
                theme_vals["thumbnail"] = base64_str

            if theme is None:
                await get_model("WebsiteTheme").create(**theme_vals)
            else:
                await theme.update(**theme_vals)
                await theme.save()

    async def _integrations_module_installed(cls):
        """True when the `integrations` module — which owns the Integration model — is installed.

        Probed via the Module record, never by throwing `get_model("Integration")` at the
        registry: the composed class can linger from a previous build, so a successful
        lookup is not proof the table exists in THIS database.
        """
        integrations = (
            await cls.filter(identifier="integrations").with_fields("id", "identifier", "state").first()
        )
        return bool(integrations and integrations.state == "Installed")

    async def sync_integration_registry(cls):
        """Upsert one Integration catalog row per Integrations-category module, from its manifest.

        The Integrations app lists records that are GENERATED from manifests — nothing seeds
        them from YAML — so this pass is what puts Stripe, PayPal, Google Calendar, the bank
        feeds, … in front of the user, each showing whether its module is installed/enabled.

        It has to be its own pass rather than part of the module scan because the Integration
        model belongs to the `integrations` module, so registration is impossible until that
        module is installed. An install batch applies the module rows right after its schema
        sync, while the data of `integrations` itself is still to be imported — so the install
        runs this pass again once its batch's data is in (Phase 4), and the run that installs
        the app is the run that fills it.

        Writes: runs only once the schema matches the code (see `_apply_module_rows`). It reads
        and links tables a release may introduce (`IntegrationKind`), so before the sync it
        would abort the upgrade; the engine refuses any write there.

        Idempotent: an existing row is updated in place, so re-running only refreshes name /
        description / image / cron method from the manifest.
        """
        if not await cls._integrations_module_installed():
            return

        category = (
            await get_model("ModuleCategory").filter(identifier="module_category_integrations").first()
        )
        if category is None:
            return

        Integration = get_model("Integration")
        category_choices = set(
            env_ctx.get().model_registry["Integration"]["fields"]["integration_category"]["choices"] or []
        )
        modules = (
            await cls.filter(category__eq=category.id)
            .with_fields("id", "identifier", "name", "description", "path", "state")
            .all()
        )
        kind_ids = {
            kind.code: kind.id
            for kind in await get_model("IntegrationKind").filter().with_fields("id", "code").all()
        }

        for module in modules:
            manifest_data = _load_manifest(module.path or "")
            if manifest_data is None:
                # Folder vanished between the scan and here; the cleanup pass above
                # already handles a permanently-removed module.
                continue

            # A module that declares itself Withdrawn (`integration_release.status`, enforced
            # by `check --only integrations`) is not offered: it is not production-ready, and
            # being listed beside the finished providers is a promise it cannot keep. Its code
            # stays, so bringing it back is one manifest line. A database that already
            # INSTALLED it keeps (and refreshes) its row — the admin needs it to see and
            # uninstall what they have — but nobody new is invited to install it.
            if is_withdrawn(manifest_data) and module.state != "Installed":
                stale = (
                    await Integration.filter(identifier=module.identifier)
                    .skip_calculated_fields()
                    .first()
                )
                if stale:
                    await stale.delete()
                continue

            image_path = manifest_data.get("image", "")
            if image_path == "":
                raise ValueError(
                    f"Manifest file for integration module {module.identifier} does not contain "
                    "an image path. e.g image: '/path_to_image'"
                )
            binary_full_path = os.path.join((module.path or "").rstrip("/"), image_path.lstrip("/"))
            if not os.path.isfile(binary_full_path):
                raise FileNotFoundError(f"Invalid filepath for file field image : {binary_full_path}")

            with open(binary_full_path, "rb") as binary_file:
                mime_type, _ = mimetypes.guess_type(binary_full_path)
                binary_data = base64.b64encode(binary_file.read()).decode("utf-8")
                base64_str = f"{os.path.basename(binary_full_path)};data:{mime_type};base64,{binary_data}"

            # The categories are one fixed list on `Integration`, and every first-party
            # manifest picks from it (`check --only integrations`). A THIRD-PARTY module may
            # still contribute its own with `_selection_add` — and this registry covers every
            # integration module DISCOVERED, installed or not, so its manifest can name a
            # category that is no choice yet. Recording it blank keeps it browsable and
            # installable; its own install adds the choice and the next pass files it.
            # (Stamping it regardless aborted every partial install with a validation error
            # on a category nobody had asked for.)
            category_name = manifest_data.get("integration_category", None)
            if category_name and category_name not in category_choices:
                logger.info(
                    "Integration %s declares category %r, which only its own module provides — "
                    "leaving it uncategorized until then.",
                    module.identifier, category_name,
                )
                category_name = None

            # `provides` — the kinds of provider this is, which the code choosing between
            # interchangeable providers looks up. Set (not merged) from the manifest every
            # pass, so dropping a kind from a manifest drops it here. A kind no installed
            # module seeds yet (a third party's own, before its install) is skipped the same
            # way an unknown category is; a first-party one is refused at build time.
            declared = manifest_data.get("provides") or []
            provided_ids = []
            for code in declared:
                if code in kind_ids:
                    provided_ids.append(kind_ids[code])
                else:
                    logger.info(
                        "Integration %s declares it provides %r, which no installed module "
                        "defines yet — leaving it out until then.",
                        module.identifier, code,
                    )

            vals = {
                "name": module.name,
                "identifier": module.identifier,
                "description": module.description,
                "image": base64_str,
                "cron_sync_method": manifest_data.get("cron_sync_method", None),
                "integration_category": category_name,
                "module": module.id,
                "provides": [["set", provided_ids]],
            }

            integration = await Integration.filter(identifier=module.identifier).with_fields("id").first()
            if integration is None:
                await Integration.create(**vals)
            else:
                await integration.update(**vals)

    def serialize_registry(cls, rows):
        import json

        serialized_registry = {}
        for row in rows:
            model_id = row["model_id"]
            model_name = row["model_name"]
            table_name = row["model_table_name"]
            is_transient = row.get("model_is_transient", False)
            unique_together_json = row.get("model_unique_together")

            # Initialize the model entry if not already present
            if model_id not in serialized_registry:
                # Parse unique_together JSON if present
                unique_together = []
                if unique_together_json:
                    try:
                        unique_together = json.loads(unique_together_json)
                    except (json.JSONDecodeError, TypeError):
                        pass

                serialized_registry[model_id] = {
                    "id": model_id,
                    "name": model_name,
                    "table_name": table_name,
                    "_transient": is_transient,
                    "_collaborate": bool(row.get("model_collaborate", False)),
                    "_track": bool(row.get("model_track", False)),
                    "_unique_together": unique_together,
                    "fields": [],
                }

            # Append field data if it exists
            if row["field_id"] is not None:
                serialized_registry[model_id]["fields"].append(
                    {
                        "id": row["field_id"],
                        "name": row["field_name"],
                        "description": row["field_description"],
                        "hint": row["field_hint"],
                        "required": row["field_required"],
                        "read_only": row["field_read_only"],
                        "clone": row["field_clone"],
                        "type": row["field_type"],
                        "store": row["store"],
                        "related_model": row["field_related_model"],
                        "related_field": row["field_related_field"],
                        "max_length": row.get("field_max_length"),
                        "on_delete": row.get("field_on_delete"),
                        "unique": row.get("field_unique", False),
                        "index": row.get("field_index", False),
                        "company_scoped": row.get("field_company_scoped", False),
                    }
                )

        # Convert the dictionary into a list of models
        serialized_registry = list(serialized_registry.values())
        return serialized_registry

    def _is_migration_needed(self, source_registry: dict, target_registry: dict) -> bool:
        """
        Compare source (DB) and target (code) registries to determine if migration is needed.
        Returns True if any schema changes are detected, False if schemas match.
        """
        # Filter out transient models - they don't have database tables
        source = {k: v for k, v in source_registry.items() if not v.get("_transient", False)}
        target = {k: v for k, v in target_registry.items() if not v.get("_transient", False)}

        # Check for new or removed models
        source_models = set(source.keys())
        target_models = set(target.keys())

        if source_models != target_models:
            return True

        # Check each model for field changes
        for model_name in target_models:
            source_model = source.get(model_name, {})
            target_model = target.get(model_name, {})

            source_fields = source_model.get("fields", {})
            target_fields = target_model.get("fields", {})

            # Compare stored fields only (non-stored fields don't affect DB schema)
            source_stored = {
                k: v for k, v in source_fields.items() if v.get("store", True) and v.get("type") not in ("OneToMany",)
            }
            target_stored = {
                k: v for k, v in target_fields.items() if v.get("store", True) and v.get("type") not in ("OneToMany",)
            }

            # Check for new or removed fields
            if set(source_stored.keys()) != set(target_stored.keys()):
                return True

            # Check field properties that affect schema
            schema_properties = [
                "type",
                "required",
                "max_length",
                "is_unique",
                "is_indexed",
                "on_delete",
                "related_model",
            ]
            for field_name in target_stored:
                source_field = source_stored.get(field_name, {})
                target_field = target_stored.get(field_name, {})

                for prop in schema_properties:
                    if source_field.get(prop) != target_field.get(prop):
                        return True

            # Check _unique_together changes
            source_unique = set(tuple(ut) for ut in source_model.get("_unique_together", []))
            target_unique = set(tuple(ut) for ut in target_model.get("_unique_together", []))
            if source_unique != target_unique:
                return True

        return False

    async def get_registry_from_db(cls):
        conn = env_ctx.get().conn

        # Check if company_scoped column exists (may not exist on older DBs before migration)
        has_cs = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'field' AND column_name = 'company_scoped'"
        )
        cs_col = ", field.company_scoped AS field_company_scoped" if has_cs else ""

        # Check if collaborate/track columns exist (may not exist on older DBs before migration)
        has_collab = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'modelregistry' AND column_name = 'collaborate'"
        )
        collab_cols = (
            ", modelregistry.collaborate AS model_collaborate, modelregistry.track AS model_track" if has_collab else ""
        )

        # Query model and field data from registry - ModelRegistry is the source of truth
        query = f"""SELECT
                modelregistry.id AS model_id,
                modelregistry.name AS model_name,
                modelregistry.identifier AS model_identifier,
                modelregistry.model AS model_code,
                modelregistry.module AS model_module,
                modelregistry.table_name AS model_table_name,
                modelregistry.is_transient AS model_is_transient,
                modelregistry.unique_together AS model_unique_together
                {collab_cols},
                field.id AS field_id,
                field.name AS field_name,
                field.store AS store,
                field.description AS field_description,
                field.hint AS field_hint,
                field.required AS field_required,
                field.read_only AS field_read_only,
                field.clone AS field_clone,
                field.type AS field_type,
                field.related_model AS field_related_model,
                field.related_field AS field_related_field,
                field.is_unique AS field_unique,
                field.is_indexed AS field_index,
                field.max_length AS field_max_length,
                field.on_delete AS field_on_delete
                {cs_col}
            FROM
                modelregistry
            LEFT JOIN
                field ON modelregistry.id = field.model_id
            ORDER BY
                modelregistry.name,
                field.name;"""

        rows = await conn.fetch(query)
        serialized_registry = cls.serialize_registry(rows)

        # Build registry from stored metadata (no DB introspection)
        registry = {}
        for model_entry in serialized_registry:
            model_name = model_entry["name"]
            table_name = model_entry.get("table_name") or model_entry["name"].lower()
            is_transient = model_entry.get("_transient", False)
            is_collaborate = model_entry.get("_collaborate", False)
            is_track = model_entry.get("_track", False)
            unique_together = model_entry.get("_unique_together", [])
            fields_data = model_entry.get("fields", [])

            # Initialize registry structure for the model
            registry[model_name] = {
                "_table_name": table_name,
                "_transient": is_transient,
                "_collaborate": is_collaborate,
                "_track": is_track,
                "fields": {},
            }

            # Add _unique_together if present
            if unique_together:
                registry[model_name]["_unique_together"] = unique_together

            for field in fields_data:
                # Transform field attributes into the desired format
                field_name = field["name"]
                field_type = field["type"]

                registry[model_name]["fields"][field_name] = {
                    "type": field_type,
                    "required": field.get("required", False),
                    "default": field.get("default", None),
                    "description": field.get("description", None),
                    "readonly": field.get("read_only", False),
                    "related_model": field.get("related_model"),
                    "through": (field.get("related_field") if field_type in ["ManyToMany", "OneToMany"] else None),
                    "store": field.get("store"),
                    "hint": field.get("hint", None),
                    "choices": field.get("choices"),
                    "_compute": field.get("_compute"),
                    "index": field.get("index", False),
                    "unique": field.get("unique", False),
                    "on_delete": field.get("on_delete") or "SET NULL",
                    "max_length": field.get("max_length"),
                    "company_scoped": field.get("company_scoped", False),
                }

        return registry

    async def _cleanup_collaborate_track_transitions(self, source_registry, target_registry, conn, progress=None):
        """
        When a model transitions:
        - _collaborate: True → False: delete non-audit messages (Message/Note), attachments, activities
        - _track: True → False: delete audit trail messages (Tracking)
        Uses raw SQL since we're in the middle of migration and ORM may not be fully ready.
        """
        for model_name in target_registry:
            if model_name not in source_registry:
                continue

            source = source_registry[model_name]
            target = target_registry[model_name]

            old_collaborate = source.get("_collaborate", False)
            new_collaborate = target.get("_collaborate", False)
            old_track = source.get("_track", False)
            new_track = target.get("_track", False)

            # _collaborate: True → False — delete non-audit messages, attachments, activities
            if old_collaborate and not new_collaborate:
                if progress:
                    progress.log_detail(f"Cleaning up collaboration data for {model_name} (_collaborate removed)")

                # Delete non-tracking messages (Message, Note) for this model
                # First collect message IDs for attachment cleanup
                msg_ids = await conn.fetch(
                    "SELECT id FROM message WHERE model = $1 AND message_type != 'Tracking'",
                    model_name,
                )
                msg_id_list = [r["id"] for r in msg_ids]

                if msg_id_list:
                    # Delete message-attachment junction records and orphaned attachments
                    await conn.execute(
                        "DELETE FROM fkmessageattachment WHERE message_id = ANY($1::int[])",
                        msg_id_list,
                    )
                    # Delete message-contact junction records
                    await conn.execute(
                        "DELETE FROM fkmessagecontact WHERE message_id = ANY($1::int[])",
                        msg_id_list,
                    )
                    await conn.execute(
                        "DELETE FROM fkmessagenotifiedcontact WHERE message_id = ANY($1::int[])",
                        msg_id_list,
                    )
                    await conn.execute(
                        "DELETE FROM fkmessageuser WHERE message_id = ANY($1::int[])",
                        msg_id_list,
                    )
                    # Delete the messages themselves
                    await conn.execute(
                        "DELETE FROM message WHERE id = ANY($1::int[])",
                        msg_id_list,
                    )

                # Delete attachments linked to this model
                await conn.execute(
                    "DELETE FROM attachment WHERE model = $1",
                    model_name,
                )

                # Delete activities linked to this model
                await conn.execute(
                    "DELETE FROM activity WHERE model = $1",
                    model_name,
                )

                logger.info(
                    f"Cleaned up collaboration data for {model_name}: "
                    f"{len(msg_id_list)} messages, attachments, activities removed"
                )

            # _track: True → False — delete audit trail messages (Tracking type)
            if old_track and not new_track:
                if progress:
                    progress.log_detail(f"Cleaning up audit trail for {model_name} (_track removed)")

                result = await conn.execute(
                    "DELETE FROM message WHERE model = $1 AND message_type = 'Tracking'",
                    model_name,
                )
                logger.info(f"Cleaned up audit trail for {model_name}: {result}")

    async def perform_migration(self, module=None, progress=None, catalog=None, module_states=None):
        """The schema sync: compose the code's model registry and bring the database to it.

        It is also the line every module operation is ordered around. Before it, the database
        may lack this release's tables and columns, so the operation reads files and the
        `module` table only (the engine refuses any write — `Env._pre_sync_dbs`). After it,
        everything derived from manifests is written. Hence the two arguments:

        - `module_states` — {identifier: {field: value}}: the install state an operation is
          moving modules to (`state` plus its bookkeeping). The composition reads it as if
          already stored (`Env.composing`), and it is written right after the sync.
        - `catalog` — a DISCOVER result (`_discover_module_catalog`): its module rows are
          applied right after the sync, before `module_states` (a module new on disk has no
          row to set a state on until then).
        """
        from fullfinity.engine.env import Env

        env = env_ctx.get()
        installing = []
        leaving = set()
        for identifier, vals in (module_states or {}).items():
            if vals.get("state") == "Installed":
                entry = (catalog or {}).get(identifier)
                if entry is None:
                    raise InternalError(  # i18n: diagnostic
                        f"Installing {identifier} needs its catalog entry (pass `catalog`)."
                    )
                installing.append(_composition_entry(entry))
            elif vals.get("state") == "Not Installed":
                leaving.add(identifier)
        with Env.composing(env.db_name, install=installing, uninstall=leaving):
            return await self._perform_migration(
                module=module, progress=progress, catalog=catalog, module_states=module_states
            )

    async def _perform_migration(self, module=None, progress=None, catalog=None, module_states=None):
        import time
        from fullfinity.engine.env import Env

        env = env_ctx.get()
        db_name = env.db_name

        # Reads during the migration window must tolerate columns the DB lacks
        # (the code model can be ahead of the live schema until update_schema runs).
        # Nested inside the operation's own window (see `_op_schema_window`); the finally
        # below closes both, because by then the schema is synced.
        Env.open_schema_window(db_name)

        # Take the module-operation gate (exclusive advisory lock) to pause cron jobs
        # and requests for the duration. acquire() BLOCKS until any in-flight cron drains
        # (or raises if it can't within the timeout), so this is the race-free replacement
        # for the old "set a Valkey flag, then SELECT for a Running cron" pair — the cron
        # holds a shared lock for its whole run, so it can't slip in between set and check.
        from fullfinity.engine import module_op_lock

        # Reentrant: an outer op (e.g. immediate_uninstall) may already hold the lock, in
        # which case we neither re-acquire nor release it in our finally.
        newly_acquired = await module_op_lock.acquire(db_name)

        try:
            db_manager = DatabaseManager()

            t0 = time.perf_counter()
            if progress:
                progress.log_detail("Building model caches")
            await env.build_caches(clear_cache=True)
            t1 = time.perf_counter()
            current_env = Env(db_manager=db_manager, db_name=db_name)

            if progress:
                progress.log_detail("Loading current schema from database")
            source_registry = await self.get_registry_from_db()
            t2 = time.perf_counter()

            current_env = Env(db_manager=db_manager, db_name=db_name)
            target_registry = current_env.model_registry

            # Check if migration is needed by comparing source and target registries
            migration_needed = self._is_migration_needed(source_registry, target_registry)

            # From here on the sync writes (DDL, backfills), and once it is done the schema
            # matches the code: writes are allowed again.
            Env.schema_synced(db_name)

            if migration_needed:
                if progress:
                    progress.log_detail("Applying schema migrations")
                updated_env = await db_manager.update_schema(
                    env, source_registry, target_registry, module_name=module, progress=progress
                )
            else:
                # Even when no column/table change is detected, ensure M2M junction FK
                # columns are on the current snake_case naming. Renames are idempotent
                # no-ops once applied, so this is safe to run on every update — and it's
                # what lets the convention reach every junction regardless of which module
                # triggered the migration.
                await db_manager.reconcile_m2m_junctions(env.conn, target_registry, source_registry)
                # Same reasoning, and the same "runs every time because it is idempotent"
                # property: a required File column cannot be NOT NULL, because a file value
                # is written one statement AFTER the row it hangs off exists. Releasing it
                # is not a schema DIFF — the field's declaration never changed — so it has
                # to happen here too, or a database with nothing else to migrate keeps a
                # constraint its own write path violates and additional product images
                # stay unsavable.
                await db_manager._release_file_not_null(env, target_registry, progress=progress)
                if progress:
                    progress.log_detail("No schema changes detected, skipping migration")
                updated_env = env

            # APPLY what the operation discovered and the states it is moving modules to —
            # now, because only now can every column and table they name be relied on.
            # Before the registry dump below, which reads the installed set back.
            Module = get_model("Module")
            if catalog is not None:
                await Module._apply_module_rows(catalog)
            for identifier, vals in (module_states or {}).items():
                await Module.filter(identifier=identifier).update(**vals)

            await env.build_caches(only_user_registry=True)

            # Clean up collaboration/tracking data when models transition flags
            await self._cleanup_collaborate_track_transitions(source_registry, target_registry, env.conn, progress)

            # Identify models in source but not in target
            source_models = set(source_registry.keys())
            target_models = set(target_registry.keys())
            removed_models = source_models - target_models
            for removed_model in removed_models:
                await ModelRegistry.filter(model=removed_model).delete()

            await dump_model_registry(updated_env, progress=progress)
            try:
                # Bump the durable cross-worker model-cache version IN this transaction, so it
                # commits atomically with the schema/module change; peers read it from the DB.
                await _bump_cache_version(env, model_cache=True)
                # Clear controller and installed modules cache on THIS worker too
                # Other workers will clear when they see version change in middleware
                from fullfinity.engine.controller import clear_db_controller_cache
                from fullfinity.engine.module_registry import clear_installed_modules_cache
                from fullfinity.engine.middleware import initialized_orms

                clear_db_controller_cache(db_name)
                clear_installed_modules_cache(db_name)
                # Clear initialized_orms so init_db will be called on next request
                initialized_orms.pop(db_name, None)
            except Exception as e:
                logger.warning(f"Failed to schedule model cache version bump: {e}")
        finally:
            # Schema is now in sync with the code model (or rolled back); subsequent
            # reads — including post-install hooks — can use the strict fast path, and
            # their writes must dispatch automations again. `final` closes the operation's
            # window too, which is what keeps that timing exactly as it was before the
            # window started being opened at the operation's entry.
            Env.close_schema_window(db_name, final=True)
            # Only release the lock if we were the ones who took it (an outer op holds
            # and releases its own). Release runs after the txn settles.
            if newly_acquired:
                _defer_module_op_release(db_name)

    async def execute_hooks(self, op=None, **kwargs):
        return await _run_module_hook(self.identifier, self.path, op, **kwargs)

    async def update_dependents(self):
        """
        Update all modules that depend on this module.
        Uses batch update_modules for efficiency.
        """
        dependents = (
            await get_model("Module").filter(state__eq="Installed")
            .with_fields("id", "identifier", "name", "state", "dependencies", "path", "implicit")
            .all()
        )

        modules_to_update = []
        for dep in dependents:
            if self.identifier in (dep.dependencies or []):
                modules_to_update.append(dep)

        if modules_to_update:
            # Use batch update for efficiency (single migration, single build_caches)
            await Module.update_modules(modules_to_update, skip_implicit_install=True)

    async def uninstall_dependents(self, skip_dep_update_for=None):
        """
        Uninstall all modules that depend on this module.
        Uses batch uninstall_modules for efficiency.

        Args:
            skip_dep_update_for: Set of module identifiers that are being uninstalled.
                                  Used to prevent unnecessary dependency updates.
        """
        dependents = (
            await get_model("Module").filter(state__eq="Installed")
            .with_fields("id", "identifier", "name", "state", "dependencies", "path", "implicit")
            .all()
        )

        modules_to_uninstall = []
        for dep in dependents:
            if self.identifier in (dep.dependencies or []):
                modules_to_uninstall.append(dep)

        if modules_to_uninstall:
            # Use batch uninstall for efficiency (single migration, single build_caches)
            # These come down because what they depend on is going, so the removal is a
            # consequence, not a decision about them — don't mark them declined.
            await Module.uninstall_modules(modules_to_uninstall, decline_auto_install=False)

    async def immediate_install(self, progress=None):
        """
        Install this module and its dependencies.
        Delegates to install_modules for optimized batch processing.
        """
        from fullfinity.engine.base import elevate

        with elevate():
            if self.state == "Installed":
                raise ValueError(
                    f"Module {self.name} is already installed. Installed modules can only be uninstalled or updated."
                )

            name = self.name

            # Delegate to batch install which handles dependencies efficiently
            # (single migration, single build_caches instead of per-module)
            await Module.install_modules([self], cli_mode=False)

        return app_reload(t("{name} has been installed.", name=name))

    # --- Apps screen selection actions -------------------------------------------------
    # Both are declared over the RECORDSET, so the endpoint hands them the whole tick-box
    # selection in one call (see `is_recordset_method`). That is not a convenience: a
    # module operation is one migration and one cache rebuild over the batch, so looping a
    # per-record action across five apps would pay that cost five times and could leave the
    # database half-migrated if the third one failed. A one-record selection — the Kanban
    # card button, the form button — arrives here as a one-record set and takes the same path.

    async def action_install_selected(cls, records):
        """Install every selected app, together, in one batch."""
        modules = list(records)
        pending = [module for module in modules if module.state != "Installed"]
        if not pending:
            raise UserError(t("Every selected app is already installed."))

        already_installed = len(modules) - len(pending)
        names = [module.name for module in pending]
        requested = {module.identifier for module in pending}

        installed_before = await cls._installed_identifiers()
        await cls.install_modules(pending, cli_mode=False)
        installed_after = await cls._installed_identifiers()

        # Apps that came in because something selected needed them, rather than because
        # they were picked — worth reporting, since the user never chose them.
        pulled_in = installed_after - installed_before - requested

        message = t("Installed {apps}.", apps=summarize_list(names))
        if pulled_in:
            message += " " + t_plural(
                "{count} app they depend on was installed as well.",
                "{count} apps they depend on were installed as well.",
                count=len(pulled_in),
            )
        if already_installed == 1:
            message += " " + t("One was already installed and was left alone.")
        elif already_installed:
            message += " " + t(
                "{count} were already installed and were left alone.", count=already_installed
            )
        return app_reload(message)

    async def action_uninstall(cls, records):
        """Open the removal preview rather than tearing anything down.

        Removing an app takes every installed app that depends on it with it, and each
        removal drops that module's tables — a consequence the button cannot express and
        the user cannot see. So the button no longer performs the removal: it opens
        `ModuleUninstallWizard`, which lists the full chain and does the work only once
        confirmed. `immediate_install`/`immediate_uninstall` stay the direct, unprompted
        path for the CLI and for internal callers that have already decided.
        """
        modules = list(records)
        not_installed = [module.name for module in modules if module.state != "Installed"]
        if not_installed:
            raise UserError(t("Not installed: {apps}.", apps=summarize_list(not_installed)))

        return {
            "type": "wizard",
            "model": "ModuleUninstallWizard",
            "title": t("Remove Apps"),
            "ctx": {"active_ids": [module.id for module in modules], "active_model": "Module"},
        }

    async def _installed_identifiers(cls):
        """Identifiers of every currently-installed module."""
        installed = await cls.filter(state="Installed").with_fields("id", "identifier").all()
        return {module.identifier for module in installed}

    def _collect_fk_identifiers(self, data, model_registry, current_env):
        """
        Collect all FK identifiers referenced in a single record.
        Returns dict: {related_model_name: set of identifiers}
        """
        from collections import defaultdict

        fk_refs = defaultdict(set)

        class_name = data.get("data_type")
        if not class_name or class_name not in current_env.model_registry:
            return fk_refs

        fields_registry = current_env.model_registry[class_name]["fields"]

        for field_name, field_info in fields_registry.items():
            if field_name not in data:
                continue

            field_type = field_info["type"]
            field_value = data[field_name]

            if not field_value:
                continue

            related_model = field_info.get("related_model")
            if not related_model:
                continue

            if field_type in ["ManyToOne", "OneToOne"]:
                # Single identifier string
                if isinstance(field_value, str):
                    fk_refs[related_model].add(field_value)

            elif field_type in ["ManyToMany", "OneToMany"]:
                # Command array format: [["link", "id"], ["set", ["id1", "id2"]]]
                if isinstance(field_value, list):
                    for cmd in field_value:
                        if not isinstance(cmd, list) or len(cmd) < 2:
                            continue
                        cmd_type = cmd[0]
                        if cmd_type in ("link", "unlink"):
                            # ["link", "identifier"] or ["link", ["id1", "id2"]]
                            if isinstance(cmd[1], list):
                                for ident in cmd[1]:
                                    if isinstance(ident, str):
                                        fk_refs[related_model].add(ident)
                            elif isinstance(cmd[1], str):
                                fk_refs[related_model].add(cmd[1])
                        elif cmd_type == "set":
                            # ["set", ["id1", "id2"]]
                            if isinstance(cmd[1], list):
                                for ident in cmd[1]:
                                    if isinstance(ident, str):
                                        fk_refs[related_model].add(ident)

        return fk_refs

    async def _batch_fetch_fk_records(self, fk_identifiers, current_env):
        """
        Batch fetch all FK records and return a lookup cache.
        Returns dict: {(model_name, identifier): record}
        """
        fk_cache = {}

        for model_name, identifiers in fk_identifiers.items():
            if not identifiers:
                continue

            model_class = current_env(model_name)
            identifier_list = list(identifiers)

            # ModelRegistry uses 'name' instead of 'identifier'
            # Use include_archived() to find records even if archived (unique constraint still applies)
            # Resolving a reference only needs the record's id/identifier (both stored) — never
            # its computed fields. Skip calculated-field hydration: it's wasted work here, and
            # importing shouldn't depend on every referenced model's computes succeeding in a
            # system/partial-record context.
            if model_class.__name__ == "ModelRegistry":
                records = await model_class.filter(name__in=identifier_list).include_archived().skip_calculated_fields().all()
                for r in records:
                    fk_cache[(model_name, r.name)] = r
            else:
                records = await model_class.filter(identifier__in=identifier_list).include_archived().skip_calculated_fields().all()
                for r in records:
                    fk_cache[(model_name, r.identifier)] = r

        return fk_cache

    async def import_view(self, file_path, processed_files=None, stack=None):
        from collections import defaultdict

        current_env = env_ctx.get()
        if file_path in processed_files:
            return []  # Skip processing if the file has already been processed

        if processed_files is None:
            processed_files = set()
        if stack is None:
            stack = []
        imported_views = []

        # Check for circular dependency
        if file_path in stack:
            raise ValueError(f"Circular dependency detected: {' -> '.join(stack + [file_path])}")
        stack.append(file_path)

        if file_path not in processed_files:
            processed_files.add(file_path)

            with open(file_path, "r") as file:
                if file_path.endswith((".yaml", ".yml")):
                    datas = load_data_yaml(file)
                else:
                    datas = json.load(file)

            # Handle empty files (YAML returns None for empty files)
            if datas is None:
                datas = []

            if isinstance(datas, dict):
                datas = [datas]

            local_uiviews = {
                entry.get("identifier"): entry.get("model")
                for entry in datas
                if entry.get("data_type") == "UiView" and entry.get("identifier")
            }

            # Phase 1: Collect all FK identifiers needed across all records
            all_fk_identifiers = defaultdict(set)
            for data in datas:
                record_fks = self._collect_fk_identifiers(data, current_env.model_registry, current_env)
                for model_name, identifiers in record_fks.items():
                    all_fk_identifiers[model_name].update(identifiers)

            # Phase 2: Batch fetch all FK records
            fk_cache = await self._batch_fetch_fk_records(all_fk_identifiers, current_env)

            # Phase 2b: an identifier this file references may be defined in a SIBLING file
            # of the same module that has not been imported yet. Import the defining file
            # first — exactly what an explicit `depends:` does, only discovered rather than
            # declared. Without this, resolution depends on the order the filesystem happens
            # to list the directory in, which is why `menus.yaml` resolved its actions on one
            # machine and failed on another with an identical tree.
            missing_identifiers = [
                identifier
                for model_name, identifiers in all_fk_identifiers.items()
                for identifier in sorted(identifiers)
                if (model_name, identifier) not in fk_cache
            ]
            if missing_identifiers:
                identifier_index = _module_identifier_index(self.path)
                in_demo = os.path.basename(os.path.dirname(file_path)) == "demo"
                pending_files = []
                for identifier in missing_identifiers:
                    provider = identifier_index.get(identifier)
                    # demo/ is imported only on a demo database, so it must never be pulled
                    # in on behalf of a file outside it — that would install demo records on
                    # a production install. Demo referencing demo is fine.
                    if provider and not in_demo and os.path.basename(os.path.dirname(provider)) == "demo":
                        continue
                    # `stack` holds the files currently being imported: a mutual reference
                    # between two files must not recurse — the record it needs either already
                    # exists or the normal "not found" error reports it.
                    if (
                        provider
                        and provider != file_path
                        and provider not in processed_files
                        and provider not in stack
                        and provider not in pending_files
                    ):
                        pending_files.append(provider)
                for provider in pending_files:
                    imported_views += await self.import_view(provider, processed_files, stack.copy())
                if pending_files:
                    fk_cache.update(await self._batch_fetch_fk_records(all_fk_identifiers, current_env))

            # Phase 3: Batch fetch existing records to avoid per-record existence queries
            identifiers_by_type = defaultdict(set)
            for data in datas:
                dt = data.get("data_type")
                ident = data.get("identifier")
                if dt and ident:
                    identifiers_by_type[dt].add(ident)

            exists_cache = {}  # (class_name, identifier) -> record
            for type_name, idents in identifiers_by_type.items():
                try:
                    model_cls = current_env(type_name)
                except Exception:
                    continue
                if type_name == "WebsiteSectionTemplate":
                    records = (
                        await model_cls.filter(identifier__in=list(idents), source_module__id__eq=self.id)
                        .include_archived()
                        .skip_calculated_fields()
                        .all()
                    )
                else:
                    records = (
                        await model_cls.filter(identifier__in=list(idents))
                        .include_archived()
                        .skip_calculated_fields()
                        .all()
                    )
                for record in records:
                    exists_cache[(type_name, record.identifier)] = record

            for data in datas:
                if "identifier" not in data or not data["identifier"]:
                    raise ValueError(f"Missing identifer found in file {file_path} {data}")

                # A string value naming a template file (`content: ../templates/x.jinja`) is
                # replaced by the file's contents. One resolver, shared with the shipped-revision
                # scan, so a fingerprint is taken of exactly what is stored.
                resolve_file_references(data, file_path)

                class_name = data["data_type"]

                # Look up existing record from batch-fetched cache
                exists = exists_cache.get((class_name, data["identifier"]))
                if class_name == "WebsiteSectionTemplate":
                    data["source_module"] = self

                # Check apply_once flag to determine if record should be skipped
                # apply_once: true = only create if not exists (for user-customizable seed data)
                # apply_once: false (default) = always create/overwrite (for code-driven records)
                apply_once = data.pop("apply_once", False)
                if apply_once and exists:
                    # Unless nobody edited it: a record still holding a version some release
                    # shipped follows the current one (its `_shipped_text_fields` only). Without
                    # this a reworded template reached fresh installs alone, silently.
                    if current_env(class_name)._shipped_text_fields:
                        await revise_if_unedited(exists, data, file_path)
                    # Left as the user made it, but still DECLARED: a managed record skipped here
                    # without being counted would read as dropped and be deleted below.
                    if class_name in _MANAGED_TYPES:
                        imported_views.append((class_name, exists.id))
                    continue

                # Handle dependency
                depends = data.get("depends")
                if depends:
                    if not isinstance(depends, list):
                        depends = [depends]

                    for dep in depends:
                        # If dep already has an extension, use it directly
                        if dep.endswith((".yaml", ".yml", ".json")):
                            dependency_file_path = get_dependency_file_path(file_path, dep)
                        else:
                            # Try yaml first, then yml, then json
                            base_dir = os.path.dirname(file_path)
                            dependency_file_path = None
                            for ext in ("yaml", "yml", "json"):
                                candidate = os.path.normpath(os.path.join(base_dir, f"{dep}.{ext}"))
                                if os.path.isfile(candidate):
                                    dependency_file_path = candidate
                                    break
                            if not dependency_file_path:
                                # Fall back to yaml extension for error message
                                dependency_file_path = get_dependency_file_path(file_path, dep, "yaml")

                        imported_views += await self.import_view(dependency_file_path, processed_files, stack.copy())

                    # Refresh FK cache after processing dependencies
                    # Records created in dependency files are now in the DB and need to be in the cache
                    # Re-fetch ALL FK identifiers (not just current record) since other records
                    # in this file may reference records from the dependency files
                    new_fk_records = await self._batch_fetch_fk_records(all_fk_identifiers, current_env)
                    fk_cache.update(new_fk_records)

                # Process the current file

                if not data["data_type"]:
                    raise ValueError(f"Missing data_type found in file {file_path}")

                model_registry = current_env.model_registry[class_name]["fields"]

                for field_name, field_info in model_registry.items():
                    field_type = field_info["type"]
                    # Resolve seed relative-date tokens (e.g. "@today-90d") on date fields so
                    # demo/seed data is anchored to the install date and never goes stale.
                    if (
                        field_type in ("Date", "Datetime")
                        and isinstance(data.get(field_name), str)
                        and data[field_name].startswith("@")
                    ):
                        from fullfinity.engine.utils import resolve_seed_date

                        data[field_name] = resolve_seed_date(
                            data[field_name], as_datetime=field_type == "Datetime"
                        )
                    # A generic record reference — an Integer id beside a model name (an
                    # approval request's record, an activity's record) — names its record
                    # as "@ref:<Model>:<identifier>", since a seed file cannot know an id.
                    if (
                        field_type == "Integer"
                        and isinstance(data.get(field_name), str)
                        and data[field_name].startswith("@ref:")
                    ):
                        _ref_model, _, _ref_ident = data[field_name][5:].partition(":")
                        _ref = await get_model(_ref_model).filter(
                            identifier=_ref_ident).include_archived().first()
                        if _ref is None:
                            raise ValueError(  # i18n: diagnostic
                                f"{file_path}: {field_name}: no {_ref_model} record "
                                f"has identifier {_ref_ident!r}"
                            )
                        data[field_name] = _ref.id
                    if field_type in ["File"] and field_name in data:
                        binary_path = data[field_name]
                        if binary_path:
                            # Resolve path relative to the JSON file's directory
                            json_dir = os.path.dirname(file_path)
                            binary_full_path = os.path.normpath(os.path.join(json_dir, binary_path))

                            if os.path.isfile(binary_full_path):
                                with open(binary_full_path, "rb") as binary_file:
                                    mime_type, _ = mimetypes.guess_type(binary_full_path)
                                    binary_data = base64.b64encode(binary_file.read()).decode("utf-8")
                                    base64_str = (
                                        f"{os.path.basename(binary_full_path)};data:{mime_type};base64,{binary_data}"
                                    )
                                    data[field_name] = base64_str

                            else:
                                raise FileNotFoundError(
                                    f"Invalid filepath for binary field {field_name} : {binary_full_path}"
                                )

                    # Check if the field is a relational field
                    if field_type in ["ManyToMany", "ManyToOne", "OneToOne", "OneToMany"]:
                        # Check if the field is present in data
                        if field_name in data:
                            related_model_name = field_info["related_model"]
                            model_class = current_env(related_model_name)

                            # Helper to resolve identifier using cache (with fallback to query)
                            def resolve_from_cache(identifier):
                                record = fk_cache.get((related_model_name, identifier))
                                if record:
                                    return record.id
                                else:
                                    raise ValueError(
                                        f"{file_path} : Record with identifier {identifier} not found in {field_name}"
                                    )

                            # Handle list of identifiers for m2m and o2m relationships
                            if field_type in ["ManyToMany", "OneToMany"] and isinstance(data[field_name], list):
                                # Process command array format: [["link", "id"], ["set", ["id1", "id2"]]]
                                field_value = data[field_name]
                                processed_commands = []
                                for cmd in field_value:
                                    # A relational value must be a command tuple ["set"/"link"/... , ...].
                                    # A bare list of identifiers (e.g. groups: [a, b, c]) is a common
                                    # mistake: cmd would be a string, cmd[0] its first character, and
                                    # every branch below would miss — silently emptying the relation.
                                    # Fail loudly at import instead of surfacing as a runtime 500.
                                    # Additive vs. authoritative intent must be explicit — `link` to add
                                    # a group without clobbering another module's grant, `set` to replace
                                    # the whole set — so there is no bare-list shorthand to hide the choice.
                                    if not isinstance(cmd, (list, tuple)) or not cmd or cmd[0] not in COMMAND_VERBS:
                                        raise ValueError(
                                            f"{file_path} : field '{field_name}' expects relational commands "
                                            f"like [['set', [id1, id2]]], got {cmd!r}. A bare list of "
                                            f"identifiers is not valid — name the intent: 'set' to make the "
                                            f"collection exactly these, 'link' to add without replacing."
                                        )
                                    cmd_type = cmd[0]
                                    if cmd_type == "link":
                                        # Link: ["link", "identifier"] or ["link", ["id1", "id2"]]
                                        if isinstance(cmd[1], list):
                                            for ident in cmd[1]:
                                                rec_id = resolve_from_cache(ident)
                                                processed_commands.append(["link", rec_id])
                                        else:
                                            rec_id = resolve_from_cache(cmd[1])
                                            processed_commands.append(["link", rec_id])
                                    elif cmd_type == "unlink":
                                        # Unlink: ["unlink", "identifier"] or ["unlink", ["id1", "id2"]]
                                        if isinstance(cmd[1], list):
                                            for ident in cmd[1]:
                                                rec_id = resolve_from_cache(ident)
                                                processed_commands.append(["unlink", rec_id])
                                        else:
                                            rec_id = resolve_from_cache(cmd[1])
                                            processed_commands.append(["unlink", rec_id])
                                    elif cmd_type == "set":
                                        # Replace: ["set", ["id1", "id2"]]
                                        ids = []
                                        for ident in cmd[1]:
                                            rec_id = resolve_from_cache(ident)
                                            ids.append(rec_id)
                                        processed_commands.append(["set", ids])
                                    elif cmd_type in ("clear", "delete", "create", "edit"):
                                        # Pass through other commands as-is
                                        processed_commands.append(cmd)
                                data[field_name] = processed_commands
                            # Handle single identifier for m2o and o2o relationships
                            elif field_type in ["ManyToOne", "OneToOne"]:
                                if data[field_name]:
                                    # Skip if already resolved to a record (e.g., source_module set to self)
                                    if not isinstance(data[field_name], str):
                                        continue
                                    identifier = data[field_name]
                                    record = fk_cache.get((related_model_name, identifier))

                                    if record:
                                        data[field_name] = record
                                    else:
                                        raise ValueError(
                                            f"{file_path} : Record with identifier {identifier} not found in {field_name}"
                                        )
                # Pop context before passing into create or write

                # Types that are managed by the module system (tracked for cleanup): see
                # `_MANAGED_TYPES`.
                is_managed = class_name in _MANAGED_TYPES

                if class_name == "UiView":
                    # Validate cross-references between views (uses local_uiviews for batch context)
                    # Type 2 validation (fields, Q-expressions) happens in UiView.save()
                    _validate_modify_collection_commands(data, file_path)
                    await _validate_uiview_cross_references(data, file_path, current_env, local_uiviews)

                if class_name == "UiMenu":
                    _validate_uimenu_definition(data, file_path)

                # Remove non-model metadata fields before create/update
                metadata_fields = {"data_type", "depends"}
                create_data = {k: v for k, v in data.items() if k not in metadata_fields}

                if exists is None:
                    # Set module on managed types (needed for cleanup and enterprise gating)
                    if is_managed:
                        create_data["module"] = self.name

                    model = current_env(class_name)

                    # Auto-set module field if the model has one and it wasn't explicitly provided
                    if "module" not in create_data and hasattr(model, "_fields") and "module" in model._fields:
                        create_data["module"] = self.name

                    if not isinstance(model, type) or not issubclass(model, Model):
                        raise TypeError(f"Expected a model class for {class_name}, got {model}")

                    # `from_data_file` tells a model's own `create` that this record is
                    # being declared by a data file rather than created by a person. The two
                    # need different behaviour wherever create() provisions companion
                    # records: a data file states everything it wants and provisioning
                    # alongside it produces duplicates — or, where the companion is unique
                    # (a site's home page owns the empty slug), a hard validation failure
                    # during install.
                    # Passed as a one-record LIST rather than as **kwargs, because the
                    # context argument is itself called `ctx`: spreading a row that carries
                    # that key would collide with it. The list form also makes such a key
                    # reach the model as an ordinary field, so a data file writing `ctx:`
                    # where it meant `action_ctx:` now gets an error naming the real field
                    # instead of having the key silently absorbed and discarded — which is
                    # how one shipped action's default grouping had never once applied.
                    record = await model.create([create_data], ctx={"from_data_file": True})

                    # Add newly created record to FK cache so subsequent records in the same file can reference it.
                    # Store record[0] (the model instance), not the RecordList, to match what
                    # _batch_fetch_fk_records stores. This prevents FK fields being set to a RecordList.
                    if record and record[0].identifier:
                        fk_cache[(class_name, record[0].identifier)] = record[0]

                    if is_managed:
                        imported_views.append((class_name, record.id))
                        _batch_claimed_managed.setdefault(current_env.db_name, {})[(class_name, record.id)] = self.name
                else:
                    # For updates, exclude identifier and module (preserve original ownership)
                    update_data = {k: v for k, v in create_data.items() if k not in ("identifier", "module")}

                    # A managed record is defined by what its OWNING module declares, so a
                    # field that module's files no longer mention goes back to the field's
                    # default. Added BEFORE the change comparison below, so a reset that
                    # changes nothing still writes nothing. See `_undeclared_field_resets`.
                    #
                    # Gated on ownership, because the reset is a statement about a whole
                    # declaration and a patching module only ever writes a FRAGMENT of one.
                    # Ecommerce re-declares sales' Quotes action to add one key
                    # (`global_filter`); un-gated, that stub also reset every key sales
                    # declares — `modes` to '', `search_view` to NULL,
                    # `action_ctx` to nothing — and since updates run in dependency order
                    # the patcher writes last, so the wipe survived the owner's own
                    # re-import in the same transaction. An action with no modes renders no
                    # view at all: the Quotes menu opened on a blank screen that never even
                    # issued a data request. Same shape hit fleet→equipment_action,
                    # accounting→configuration_invoicing_setup_action and invoicing_menu,
                    # project_advanced→project_task_action, and the `name`/`category` of
                    # every Group re-declared to imply another.
                    #
                    # Removal still works, because the OWNER's re-import clears the whole
                    # record first and every installed patcher re-applies right after it.
                    if _reset_applies(class_name, exists, self.name):
                        # `current_env(class_name)`, not `model` — that name is only bound
                        # on the create path, so reading it here would either be undefined
                        # or, quietly worse, the class left over from a previous record.
                        for _name, _default in _undeclared_field_resets(
                            current_env(class_name), set(update_data)
                        ).items():
                            update_data.setdefault(_name, _default)

                    # A seeded record's `active` is applied when it is CREATED, and after that it
                    # is the administrator's: switching off a shipped scheduled job, or archiving
                    # a shipped record, is a decision an update must not undo. Rewriting it here
                    # switched every shipped job back on at each update, with nothing said (one
                    # was switched off because it was creating cloud servers, and two updates in
                    # one day started it again). Dropped after the undeclared-field resets, so
                    # those cannot put it back to its default either. (fullfinity/fullfinity#372)
                    update_data.pop("active", None)

                    # WebsiteSectionTemplate uses composite key - don't update source_module
                    if class_name == "WebsiteSectionTemplate":
                        update_data.pop("source_module", None)

                    # For CronJob, ensure module is set if missing (backfill for existing records)
                    if class_name == "CronJob" and not getattr(exists, "module", None):
                        update_data["module"] = self.name

                    # Skip update if no values actually changed (common on module update)
                    has_changes = False
                    for key, new_val in update_data.items():
                        field_info = model_registry.get(key)
                        if not field_info:
                            has_changes = True
                            break
                        field_type = field_info["type"]
                        # M2M/O2M commands must always be processed
                        if field_type in ("ManyToMany", "OneToMany"):
                            has_changes = True
                            break
                        # For FK fields, compare by ID.
                        #
                        # `_data` rather than a public accessor: `key` is a field name
                        # read out of the data file, so it cannot be written as an
                        # attribute, and this is a comparison against what the YAML
                        # declares — it must read the STORED value without fetching
                        # anything. `getattr` here would return a proxy for an unfetched
                        # relation, and testing it with `hasattr(..., "id")` raises
                        # instead of answering False.
                        if field_type in ("ManyToOne", "OneToOne"):
                            old_val = exists._data.get(key)
                            old_id = old_val.id if hasattr(old_val, "id") else old_val
                            new_id = new_val.id if hasattr(new_val, "id") else new_val
                            if old_id != new_id:
                                has_changes = True
                                break
                            continue
                        # For other fields, direct comparison
                        if exists._data.get(key) != new_val:
                            has_changes = True
                            break

                    if has_changes:
                        # The same mark `create` gets below, so a model's `update` can tell a
                        # data file re-writing its record from an edit made in the app.
                        await exists.with_ctx(from_data_file=True).update(**update_data)

                    if is_managed:
                        imported_views.append((class_name, exists.id))
                        _batch_claimed_managed.setdefault(current_env.db_name, {})[(class_name, exists.id)] = self.name
            stack.pop()
        return imported_views

    async def _demo_mail_floor(cls):
        """The last message id before a module operation loads data — or None when this is not
        a demo database (nothing is withheld there).

        Demo data is fiction addressed to real-looking parties at real domains, and loading it
        runs the real lifecycle: a demo helpdesk ticket queues its reply, a demo subscription its
        dunning email, the Sign seeder its signature requests. Whatever server with a mail key
        runs that database's jobs delivers it, and so does every copy of it (the public demo
        clones its golden for every visitor). Paired with `_withhold_demo_mail` around every
        install and update; pinned by `core/tests/test_demo_data_sends_no_mail.py`."""
        from fullfinity.engine.middleware import get_param

        try:
            if await get_param("demo") != "true":
                return None
        except Exception:
            return None  # Params table may not exist yet during initial core setup
        last = await get_model("Message").filter().order_by("id DESC").first()
        return last.id if last else 0

    async def _withhold_demo_mail(cls, floor):
        """Settle every outbound message queued since `floor` as Withheld — terminal, never
        retried, and visible on the record with its reason. The operation holds the
        module-operation lock, so nothing else queued mail in between."""
        if floor is None:
            return
        queued = await get_model("Message").filter(
            id__gt=floor, direction="Outbound", send_state="Queued",
        ).all()
        for message in queued:
            await message._withhold(t("Demo data: never sent."))

    async def import_views(self, progress=None):
        subdirs = [s for s in IMPORT_SUBDIRS if s != "demo"]

        # Load demo data if demo mode is enabled
        from fullfinity.engine.middleware import get_param

        try:
            demo_enabled = await get_param("demo")
            if demo_enabled == "true":
                subdirs.append("demo")
        except Exception:
            pass  # Params table may not exist yet during initial core setup
        processed_views = []
        processed_files = set()

        # Collect all files to process
        all_files = []
        for subdir in subdirs:
            fs_path = os.path.join(self.path, subdir)
            if os.path.isdir(fs_path):
                # Sorted, not raw listdir order: the sequence files are imported in must be
                # the same on every machine, or an install is reproducible only by luck.
                config_files = sorted(
                    f for f in os.listdir(fs_path) if f.endswith((".json", ".yaml", ".yml")) and not f.startswith("_")
                )
                for file_name in config_files:
                    file_path = os.path.join(fs_path, file_name)
                    all_files.append((subdir, file_name, file_path))

        for subdir, file_name, file_path in all_files:
            if file_path not in processed_files:
                if progress:
                    progress.log_detail(f"{subdir}/{file_name}")
                try:
                    imported_file_views = await self.import_view(file_path, processed_files, stack=[])
                except UserError as exc:
                    # A view's own validation raises UserError because the Builder lets a
                    # USER author a view, and there a precise toast is exactly right. On
                    # THIS path there is no user: a module is installing from YAML, and a
                    # bad anchor or a malformed arch is a misconfiguration in shipped code.
                    # Re-raised as what it is, so it renders with a traceback and reads as
                    # a build failure rather than something an end user did wrong.
                    raise ConfigurationError(
                        t("{module}: {file} could not be loaded.\n{detail}",
                          module=self.identifier, file=f"{subdir}/{file_name}", detail=str(exc))
                    ) from exc
                # Always add imported views to processed_views
                # This ensures views/security records imported via dependencies are tracked
                processed_views += imported_file_views

        current_env = env_ctx.get()
        id_buckets = {class_name: [] for class_name in _MANAGED_TYPES}
        for class_name, record_id in processed_views:
            bucket = id_buckets.get(class_name)
            if bucket is not None:
                bucket.append(record_id)

        # Clean up what this module no longer declares. Records another module re-imported
        # in the same run (i.e. relocated to a new owner) are handed off rather than deleted;
        # everything else this module owns and dropped is deleted. Composed models from the
        # env, so every extension's fields are there.
        for class_name in _MANAGED_TYPES:
            await self._cleanup_managed_records(current_env(class_name), class_name, id_buckets[class_name])

    async def _cleanup_managed_records(self, model_cls, class_name, imported_ids):
        """Delete managed records this module owns but no longer declares — except
        any that another module imported in the same batch run, which are handed
        off to that module (ownership transfer) instead of being deleted.

        The hand-off only applies to records this module *dropped* (not in its own
        imported set). A record the module still declares stays put even if another
        module also re-imported it (view override / extension by shared identifier).
        """
        imported_set = set(imported_ids)
        claims = _batch_claimed_managed.get(env_ctx.get().db_name, {})

        # Group dropped-but-claimed-by-another ids by their new owner.
        handoff = {}
        for (cn, rid), claimer in claims.items():
            if cn == class_name and claimer != self.name and rid not in imported_set:
                handoff.setdefault(claimer, []).append(rid)

        # Transfer ownership of relocated records (only those still owned by self).
        for claimer, ids in handoff.items():
            await model_cls.filter(module=self.name, id__in=ids).update(module=claimer)

        # Delete what remains: owned by self and not re-imported by anyone.
        await model_cls.filter(module=self.name, id__nin=imported_ids).delete()

    async def install_modules(cls, modules, skip_implicit_install=False, cli_mode=False):
        """Install multiple modules in a batch with optimized migration.

        Runs as a system operation (see `_system_operation`): a module operation
        does not inherit the caller's company selection, so a UI-triggered install
        behaves exactly like a CLI one. The schema window is opened here, around the
        operation's first read — see `Env.schema_window`.
        """
        _refuse_inside_a_test()
        with _op_schema_window():
            with _system_operation():
                return await cls._install_modules_impl(modules, skip_implicit_install=skip_implicit_install, cli_mode=cli_mode)

    async def _install_modules_impl(cls, modules, skip_implicit_install=False, cli_mode=False):
        """
        Install multiple modules in a batch with optimized migration.
        Runs migration once after all modules are marked as Installed.
        """
        import time
        from fullfinity.engine.base import elevate
        from fullfinity.engine.progress import StepProgress

        # Ensure modules is a list of RECORDS. `list()` is the whole job: a single record
        # iterates as itself and a recordset iterates as its records, so both arrive here
        # the same shape. The isinstance check this replaces asked the wrong question —
        # `filter().all()` returns a recordset, which is not a `list`, so it got wrapped
        # into a one-element list whose element was all 41 modules, and the first
        # `m.identifier` raised SingletonError before `-u all` updated anything.
        modules = list(modules)

        if not modules:
            logger.info("No modules to install")
            return

        with elevate():
            # DISCOVER — files only. Nothing is written before the schema sync below (see
            # `perform_migration`); the module rows, a dependency new on disk included, are
            # applied right after it.
            catalog = _discover_module_catalog()
            env = env_ctx.get()
            db_name = env.db_name

            # Fresh claim registry for this batch (managed-record relocation hand-off).
            _batch_claimed_managed[db_name] = {}

            # Take the module-operation gate for the entire batch (see perform_migration).
            from fullfinity.engine import module_op_lock

            newly_acquired = await module_op_lock.acquire(db_name)

            try:
                # Renamed modules carried, then nothing installed may be missing its code.
                await cls._carry_module_renames(catalog)
                await cls._refuse_orphaned_modules(catalog)

                # Install STATE is the row's; what a module is and needs is the disk's.
                rows = (
                    await cls.filter()
                    .with_fields("id", "identifier", "name", "state", "dependencies", "path",
                                 "implicit", "requires_engine")
                    .all()
                )
                rows_by_id = {m.identifier: m for m in rows}
                installed_ids = {m.identifier for m in rows if m.state == "Installed"}

                def deps_of(mid):
                    entry = catalog.get(mid)
                    if entry is not None:
                        return entry["dependencies"]
                    return list(rows_by_id[mid].dependencies or [])

                def known(mid):
                    return mid in catalog or mid in rows_by_id

                # Build set of module identifiers to install (including dependencies). A caller
                # names a module by its record or its identifier — a dependency new on disk has
                # no record until the rows are applied.
                modules_to_install = set()
                requested = [m if isinstance(m, str) else m.identifier for m in modules]
                to_process = [mid for mid in requested if mid not in installed_ids]

                while to_process:
                    mid = to_process.pop()
                    if mid in modules_to_install or mid in installed_ids:
                        continue
                    if not known(mid):
                        raise ValueError(f"Module {mid} not found")
                    modules_to_install.add(mid)
                    for dep in deps_of(mid):
                        if dep not in installed_ids and dep not in modules_to_install:
                            if not known(dep):
                                raise ValueError(f"Dependency module {dep} not found while installing {mid}")
                            to_process.append(dep)

                if not modules_to_install:
                    logger.info("All modules already installed")
                    return

                # A module the disk no longer has cannot be installed (its code is gone).
                vanished = sorted(mid for mid in modules_to_install if mid not in catalog)
                if vanished:
                    raise ValueError(f"Module code not found on disk: {', '.join(vanished)}")

                # Engine-compatibility gate: every app declares the engine MAJOR it was built for
                # (`requires_engine`) and runs on that major and later ones (fullfinity#335).
                # Refuse one built for a NEWER major than this engine. Covers dependencies pulled in.
                incompatible = [
                    f"{mid}: built for engine major {catalog[mid]['requires_engine']}"
                    for mid in sorted(modules_to_install)
                    if not is_engine_compatible(catalog[mid]["requires_engine"])
                ]
                # And the lowest release it needs (`requires`, fullfinity-core#261): an app built
                # on 0.11's features must not half-install on 0.10.
                too_old = [
                    f"{mid}: needs Fullfinity {catalog[mid].get('requires_release')}"
                    for mid in sorted(modules_to_install)
                    if not meets_release(catalog[mid].get("requires_release"))
                ]
                if too_old:
                    from fullfinity.engine import __version__ as _engine_version
                    raise ConfigurationError(
                        f"Refusing to install: this server runs Fullfinity {_engine_version}, older "
                        f"than these module(s) need. Update the server first:\n  - "
                        + "\n  - ".join(too_old)
                    )
                if incompatible:
                    from fullfinity.engine import __version__ as _engine_version
                    raise ConfigurationError(
                        f"Refusing to install: module(s) are built for a newer engine than this one "
                        f"(major {engine_major()}, version {_engine_version}). Update the server, or "
                        f"use a build that declares `requires_engine: {engine_major()}` or lower:\n  - "
                        + "\n  - ".join(incompatible)
                    )

                # Enterprise gate: installing an enterprise module (including any pulled in as a
                # dependency) requires a valid license. Surfaces LicenseError so the UI prompts to
                # activate first.
                from fullfinity.engine.licensing import is_enterprise_module, _validate_config

                enterprise_targets = sorted(mid for mid in modules_to_install if is_enterprise_module(mid))
                if enterprise_targets and not await _validate_config(env):
                    from fullfinity.engine.exceptions import LicenseError

                    # The apps by the names a customer knows them by — "Field Service", never
                    # `field_service` — and a few of them, not a list that grows with the bundle.
                    names = sorted(catalog[mid]["name"] or mid for mid in enterprise_targets) or enterprise_targets
                    raise LicenseError(
                        t("Installing {apps} requires an active Enterprise license.",
                          apps=summarize_list(names)),
                        context="install",
                    )

                # Sort by dependencies
                sorted_modules = cls.topological_sort(cls.build_dependency_graph(
                    [_graph_node(mid, deps_of(mid)) for mid in modules_to_install]
                ))
                sorted_modules.reverse()  # Install dependencies first

                # Initialize progress
                progress = StepProgress(
                    sorted_modules, title=f"Installing {len(sorted_modules)} module(s)", cli_mode=cli_mode
                )

                # Verify declared external Python requirements are present BEFORE any state change,
                # so a missing dep fails loudly here instead of ImportError-ing at runtime.
                for module_identifier in sorted_modules:
                    _verify_module_python_requirements(types.SimpleNamespace(
                        identifier=module_identifier, path=catalog[module_identifier]["path"]
                    ))

                try:
                    # Phase 1: Run pre-install hooks
                    for module_identifier in sorted_modules:
                        progress.start_step(f"Preparing {module_identifier}")
                        await _run_module_hook(
                            module_identifier, catalog[module_identifier]["path"], "pre_install"
                        )
                        progress.complete_step(f"{module_identifier} prepared")

                    # Phase 2: Run migration ONCE for all modules. The batch is composed as
                    # installed, and its rows are written once the schema is synced:
                    # - `schema_applied_id`: its tables are about to be built from the CURRENT
                    #   models, so every entry already in its schema-change ledger is history
                    #   this database never needs. Without the stamp the mark stayed 0 and the
                    #   first upgrade replayed all of it against tables that never had those
                    #   columns — a choice rename on a since-deleted field failed every fresh
                    #   install's first `-u`. Pinned by core/tests/test_install_stamps_schema_ledger.py.
                    # - `auto_install_declined`: being installed retracts any earlier decision
                    #   to keep it out — for a dependency pulled in here just as much as for a
                    #   module named by the caller. The flag only ever describes a module that
                    #   is NOT installed.
                    t0 = time.perf_counter()
                    progress.log("Running schema migration for all modules")
                    runner = rows_by_id.get("core") or rows[0]
                    await runner.perform_migration(
                        module=None,
                        progress=progress,
                        catalog=catalog,
                        module_states={
                            mid: {
                                "state": "Installed",
                                "schema_applied_id": _ledger_max_id(catalog[mid]["path"]),
                                "auto_install_declined": False,
                            }
                            for mid in sorted_modules
                        },
                    )

                    # The rows exist and are current now — the records the phases below act on.
                    modules_by_id = {
                        m.identifier: m
                        for m in await cls.filter(identifier__in=sorted_modules).all()
                    }

                    # Phase 3: Import views for each module
                    demo_mail_floor = await cls._demo_mail_floor()
                    for module_identifier in sorted_modules:
                        module = modules_by_id[module_identifier]
                        progress.start_step(f"Installing {module_identifier}")
                        # Immediately before THIS module's records land, so a hook can clear the
                        # way for them. `pre_install` cannot: every module's runs in Phase 1,
                        # before any data exists, so a module whose records collide with a
                        # dependency's — a site app claiming `/about` from the website demo's
                        # placeholder — had no point at which it could resolve the collision, and
                        # the install died on a uniqueness error mid-import.
                        await module.execute_hooks("pre_data")
                        await module.import_views(progress=progress)
                        progress.complete_step(f"{module_identifier} installed")

                    # Phase 4: Register the Integrations catalog — after the sync (like every
                    # manifest-derived record) and after Phase 3, so the run that installs
                    # `integrations` itself finds its data (the provider kinds) imported and
                    # the app does not open empty. Runs BEFORE post_install so hooks that
                    # read the catalog (POS provisioning its enabled providers, for one) see
                    # it populated.
                    await cls.sync_integration_registry()

                    # Phase 5: Run post-install hooks
                    for module_identifier in sorted_modules:
                        module = modules_by_id[module_identifier]
                        await module.execute_hooks("post_install")
                    await cls._withhold_demo_mail(demo_mail_floor)

                    # Phase 5b: Companies take up what was just installed. A country package
                    # installed from Apps used to sit unused by the company it was for:
                    # adoption ran only when its parent app was installed or a company's
                    # country changed. This is the one point every install route passes, so
                    # an app adopts here rather than in each package's own hook.
                    await get_model("Company").adopt_installed_modules(frozenset(sorted_modules))

                    # Phase 6: Enforce NOT NULL constraints that the migration deferred until
                    # after post_install (a newly-required field whose default needs records a
                    # post_install hook creates — e.g. SaleOrder.warehouse needing the
                    # per-company Warehouse created above). No-op when nothing was deferred.
                    await DatabaseManager().finalize_deferred_not_null(env, progress=progress)

                    # Phase 7: Add UNIQUE constraints the migration deferred. Installing into an
                    # existing database runs the additive pass over every model, so a constraint
                    # another module added since this database was last upgraded lands here —
                    # after the hooks, and with a message that names the conflicting rows.
                    await DatabaseManager().finalize_deferred_unique(env, progress=progress)

                    # Final cleanup (once for all modules)
                    await env.build_caches(only_user_registry=True)
                    await _bump_cache_version(env, user_registry=True)
                    clear_view_cache()
                    invalidate_all_caches()

                    from fullfinity.engine.module_registry import clear_installed_modules_cache
                    from fullfinity.engine.controller import clear_db_controller_cache

                    clear_installed_modules_cache(db_name)
                    clear_db_controller_cache(db_name)

                    # Auto-install implicit modules
                    if not skip_implicit_install:
                        await cls.install_implicit_modules()

                    progress.finish("All modules installed successfully")
                except Exception:
                    # Installation failed — the DB transaction will rollback automatically
                    # (module states revert, schema changes revert). But build_caches() already
                    # swapped the in-memory model registry to include the failed modules' models.
                    # We can't call build_caches() here because the PG transaction is aborted
                    # and no further queries are allowed. Instead, invalidate the in-memory caches
                    # so the next request triggers a full rebuild via the middleware's version check.
                    logger.warning("Module installation failed, invalidating environment caches")
                    from fullfinity.engine.middleware import initialized_orms
                    from fullfinity.engine.module_registry import clear_installed_modules_cache
                    from fullfinity.engine.controller import clear_db_controller_cache

                    Env.clear_cache(db_name)
                    Env._model_cache_versions[db_name] = 0
                    Env._user_registry_versions[db_name] = 0
                    initialized_orms.pop(db_name, None)
                    clear_installed_modules_cache(db_name)
                    clear_db_controller_cache(db_name)
                    clear_view_cache()
                    invalidate_all_caches()
                    raise

            finally:
                # The schema window is owned by the operation entry (`install_modules`),
                # which closes it after the post-install hooks below have run.
                _batch_claimed_managed.pop(db_name, None)
                # Release the module-op gate after the txn settles, so other workers
                # don't proceed against uncommitted state.
                if newly_acquired:
                    _defer_module_op_release(db_name)

    async def _apply_schema_change(cls, env, entry, delete_model_tables=frozenset()):
        """Apply one sanctioned ledger change to a model's table (in the upgrade txn).

        ``delete_model_tables`` is the set of every table dropped by a delete_model
        entry in this same replay batch — used so a parent dropped before its child can
        CASCADE past that child (which is dropped by its own entry), without cascading
        past a *surviving* referrer.

        Model-level (table doesn't need the model in the registry — it may be gone):
          rename_model -> ALTER TABLE old RENAME TO new (data + FK targets follow)
          delete_model -> DROP TABLE (sanctioned; snapshot + atomic txn are the net)
        Field-level (needs the model in the registry):
          rename           -> carry old column -> new column (and the field's key inside
                              the per-record `translations` blob), then drop the old column
          delete           -> drop the column, and the field's key inside `translations`
          rename_selection -> carry a renamed Selection value (UPDATE ... WHERE = old)
          clear_selection  -> NULL the rows on a removed Selection choice
          encrypt          -> encrypt the values a Char-turned-Encrypted field still holds
                              as plain text
          complex          -> call the registered transform hook ("module.path:fn")
        """
        from fullfinity.engine.db import quote_identifier

        action = entry["action"]
        conn = env.conn

        # Model-level changes operate on table names from the entry — the model is gone from
        # the ledger-owning module, so we can't look it up by name there.
        #
        # But "gone from THIS module" is not "gone". A model relocated to another module
        # (LandedCost, inventory -> landed_cost) records a delete_model in the module it
        # LEFT, while the table stays live under its new owner. Replaying that entry then
        # drops a table the product is actively using — which is why `-u all` died on
        # `cannot drop table landedcost because other objects depend on it` and left the
        # registry in pieces. Worse than the crash is the case where nothing referenced it:
        # the drop succeeds and takes the data with it.
        #
        # So a model-level entry stands down whenever the table it names is still mapped by
        # a model in this DB's registry. That is the honest reading of the entry: the module
        # that recorded it no longer owns the model, and it is not the module's business to
        # delete a table someone else now owns.
        live_tables = {
            d["_table_name"]
            for d in env.model_registry.values()
            if isinstance(d, dict) and d.get("_table_name")
        }

        if action == "rename_model":
            old_table, new_table = entry["from_table"], entry["to_table"]
            if old_table in live_tables:
                return  # a live model owns that name now — not ours to rename away
            old_exists = await conn.fetchrow(
                "SELECT 1 FROM information_schema.tables WHERE table_name = $1", old_table
            )
            new_exists = await conn.fetchrow(
                "SELECT 1 FROM information_schema.tables WHERE table_name = $1", new_table
            )
            # Rename only when the old table is present and the new one isn't (fresh installs
            # build the table directly at the new name — nothing to do).
            if old_exists and not new_exists:
                await conn.execute(
                    f"ALTER TABLE {quote_identifier(old_table)} RENAME TO {quote_identifier(new_table)}"
                )
            return
        elif action == "delete_model":
            # Sanctioned model removal. Try a plain DROP first (no CASCADE): if a
            # *surviving* table still references it, this surfaces the dangling
            # dependency instead of silently dropping a constraint something relies on.
            # But when several related models are deleted together (e.g. a parent and
            # its child line), the ledger may drop the parent before the child whose
            # FK points at it — a plain DROP then fails. Retry with CASCADE in that
            # case: on DROP TABLE, CASCADE only removes dependent objects (the other
            # table's FK *constraint*, views), never the dependent table's rows — and
            # that child table is itself dropped by its own ledger entry moments later.
            import asyncpg

            table = entry["table"]
            if table in live_tables:
                return  # relocated, not removed — the table has a live owner (see above)
            table_sql = quote_identifier(table)
            # Raw SAVEPOINT (not conn.transaction(), which asyncpg forbids inside the
            # manually-started upgrade transaction) so a dependency failure doesn't
            # poison the surrounding transaction — we roll back to here and decide.
            await conn.execute("SAVEPOINT delete_model_drop")
            try:
                await conn.execute(f"DROP TABLE IF EXISTS {table_sql}")
                await conn.execute("RELEASE SAVEPOINT delete_model_drop")
            except asyncpg.exceptions.DependentObjectsStillExistError:
                await conn.execute("ROLLBACK TO SAVEPOINT delete_model_drop")
                await conn.execute("RELEASE SAVEPOINT delete_model_drop")
                # Which tables still hold a foreign key to this one?
                rows = await conn.fetch(
                    "SELECT DISTINCT conrelid::regclass::text AS t FROM pg_constraint "
                    "WHERE contype = 'f' AND confrelid = to_regclass($1)",
                    table,
                )
                referrers = {(r["t"] or "").split(".")[-1].strip('"') for r in rows}
                referrers.discard("")
                # CASCADE only when every referrer is itself being dropped in this batch
                # (their FK constraints go with them). A *surviving* referrer means the
                # model graph is inconsistent — fail loud, as delete_model is meant to.
                if referrers and referrers.issubset(delete_model_tables):
                    await conn.execute(f"DROP TABLE IF EXISTS {table_sql} CASCADE")
                else:
                    raise
            return
        elif action == "data":
            # Pure data migration, not tied to a schema change (a backfill, a storage
            # reshape). Run its hook ("module.path:fn"); the hook is responsible for being a
            # no-op where it doesn't apply. Replaces the retired version-keyed upgrade hooks.
            from fullfinity.engine.module_registry import resolve_ledger_hook

            await resolve_ledger_hook(entry["hook"], entry.get("module"))(env)
            return
        elif action in ("rename_anchor", "remove_anchor"):
            # A base-VIEW anchor change: no schema/DDL at all. Its only effect is carrying
            # DB-stored Builder customizations, which happens in carry_ledger_entry after this
            # returns (same replay loop, same id-clock).
            return
        elif action in ("rename_module", "retire_module"):
            # What became of a whole module: a declaration, not DDL. A rename is carried before
            # the operation reads its modules (`_carry_module_renames`); a retirement only
            # sanctions the removal for the release gate.
            return

        model = entry["model"]
        definition = env.model_registry.get(model)
        if definition is None:
            return  # model not present in this DB (uninstalled/transient) — skip
        table = definition["_table_name"]

        if action == "rename":
            old, new = entry["from"], entry["to"]
            # Per-record translations are keyed by the field's NAME inside the row's
            # `translations` blob, so a rename that carried only the column would orphan
            # every translation of the renamed field — silently, on the first rename after
            # translatable values shipped. Move the key in the same statement-set that moves
            # the data. Unconditional on the blob column existing (IF the table has it),
            # because the field may have been translatable at the old name and not the new.
            await _carry_translation_key(conn, table, old, new)
            new_type = definition.get("fields", {}).get(new, {}).get("type")
            suffix = "_id" if new_type in ("ManyToOne", "OneToOne") else ""
            old_col, new_col = old + suffix, new + suffix
            # Carry-then-drop: the schema diff is additive (it added new_col, kept old_col),
            # so copy the data across, THEN drop the old column — in this transaction. If the
            # old column isn't there (fresh install built directly at the new name), there's
            # nothing to carry or drop.
            #
            # NB: we deliberately do NOT `RENAME COLUMN` (which would be O(1) at any size):
            # a rename changes the target column's identity, invalidating asyncpg's cached
            # prepared statements, and inside this transaction that InvalidCachedStatementError
            # cannot be retried — it would abort the whole upgrade. Carry-then-drop keeps the
            # new column's identity stable (cache-safe). For huge tables the scalable, still
            # cache-safe optimization is to BATCH this UPDATE, not to rename.
            exists = await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
                table,
                old_col,
            )
            if not exists:
                return
            await conn.execute(
                f"UPDATE {quote_identifier(table)} SET {quote_identifier(new_col)} = "
                f"{quote_identifier(old_col)} WHERE {quote_identifier(new_col)} IS NULL"
            )
            await conn.execute(
                f"ALTER TABLE {quote_identifier(table)} DROP COLUMN IF EXISTS {quote_identifier(old_col)}"
            )
        elif action == "delete":
            # Sanctioned removal: the diff left the column in place; drop it here (the
            # pre-upgrade snapshot + atomic transaction are the safety net). The field is
            # gone from the code, so its type isn't known — drop both the scalar and the
            # relational (_id) column name; IF EXISTS makes the wrong one a no-op.
            field = entry["field"]
            # The field is gone; so is any per-record translation of it. Left behind, the
            # blob accumulates keys for fields nothing can read, and a later field reusing
            # the name would silently inherit the dead one's translations.
            await _drop_translation_key(conn, table, field)
            for col in (field, f"{field}_id"):
                await conn.execute(
                    f"ALTER TABLE {quote_identifier(table)} DROP COLUMN IF EXISTS {quote_identifier(col)}"
                )
        elif action == "rename_selection":
            # A Selection stores its choice string verbatim in a scalar column; a renamed
            # choice leaves existing rows holding the old string (still a valid varchar, so
            # no column change — only the values move). Carry them to the new value. The
            # column always exists (the field survives; only its choices changed), so unlike
            # `rename` there's no legacy-column presence check.
            field, old_val, new_val = entry["field"], entry["from"], entry["to"]
            await conn.execute(
                f"UPDATE {quote_identifier(table)} SET {quote_identifier(field)} = $1 "
                f"WHERE {quote_identifier(field)} = $2",
                new_val,
                old_val,
            )
        elif action == "clear_selection":
            # A removed Selection choice whose orphaned rows should become NULL (rather than
            # fold into another choice). Deterministic, so no hook — like a field delete, but
            # the column survives (other choices still use it), so only these values clear.
            field, value = entry["field"], entry["value"]
            await conn.execute(
                f"UPDATE {quote_identifier(table)} SET {quote_identifier(field)} = NULL "
                f"WHERE {quote_identifier(field)} = $1",
                value,
            )
        elif action == "encrypt":
            # A Char became Encrypted. The column did not change, so the schema sync had
            # nothing to do — but every credential saved before the change is still plain
            # text, and Encrypted reads it back unchanged, so nothing would ever say so.
            from fullfinity.engine.migration_helpers import encrypt_stored_plaintext

            await encrypt_stored_plaintext(env, model, entry["field"])
        elif action == "complex":
            from fullfinity.engine.module_registry import resolve_ledger_hook

            await resolve_ledger_hook(entry["hook"], entry.get("module"))(env)

    def _validate_engine_compatibility(cls, installed):
        """Refuse to upgrade when an installed app was built for a NEWER engine major than the one
        now running (a downgrade of the engine under it). An app built for an older major is
        fine: what a release breaks is caught by the broken-reference check, not the number
        (fullfinity#335). Cheap: one integer compare per module."""
        bad = [
            f"{m.identifier}: built for engine major {m.requires_engine}"
            for m in installed
            if not is_engine_compatible(m.requires_engine)
        ]
        if bad:
            from fullfinity.engine import __version__ as engine_version
            raise ConfigurationError(
                f"Refusing to upgrade: installed module(s) are built for a newer engine than major "
                f"{engine_major()} (version {engine_version}). Offending:\n  - " + "\n  - ".join(bad)
            )

    def _validate_third_party_baselines(cls, env, installed):
        """Refuse to upgrade a THIRD-PARTY module whose code broke its own contract.

        First-party modules are gated in CI (`check --only schema`); third-party modules installed
        from an app store never run our CI, so the engine self-checks them at upgrade time —
        the one boundary we control on the customer's machine. For each installed module whose
        directory is NOT under PRODUCT_ROOTS, we compare its owned field/model surface (from
        the LIVE composition — no second build) against the baseline that ships inside its own
        package, and raise if:
          - it ships a stored surface (or a ledger) but no baseline.json at all (silent
            absence — the publisher never ran resolve --snapshot), or
          - its code removed/renamed/retyped an owned field, or removed/renamed an owned
            model, with no matching sanctioned record (the publisher forgot resolve).
        Either way the baseline a correctly-published module ships always equals its current
        surface (resolve re-snapshots), so any divergence is an unsanctioned break. Cheap: if
        no third-party module is installed we do nothing.
        """
        import os

        from fullfinity.engine.schema_baseline import (
            choice_diff, compute_field_modules, dependency_closure, diff_surface, extract_surface,
            is_under_product, imported_modules, load_baseline, model_diff, model_fields, owned_models,
            partition_surface, split_model_moves,
        )
        from fullfinity.engine.schema_changes import load_ledger

        third_party = [m for m in installed if m.path and not is_under_product(m.path)]
        if not third_party:
            return  # nothing untrusted installed — no work, no overhead

        attribution = compute_field_modules(
            env._composition_module_models, env._composition_load_order
        )
        surface = extract_surface(env.model_registry, attribution)
        partitions = partition_surface(surface)
        imported = imported_modules(env._composition_module_models)
        deps = dependency_closure([
            {"identifier": m.identifier,
             "dependencies": m.dependencies if isinstance(m.dependencies, list) else []}
            for m in installed
        ])

        violations = []
        for module in third_party:
            module_dir = os.path.abspath(module.path)
            current = partitions.get(module.identifier, {})
            baseline = load_baseline(module_dir)
            if baseline is None:
                if any(model_fields(e) for e in current.values()) or load_ledger(module_dir):
                    violations.append(
                        f"{module.identifier}: ships a stored surface but no schema_baseline.json "
                        f"(publisher must run `resolve --snapshot --module {module.identifier}`)"
                    )
                continue
            drift = diff_surface(baseline, current, module=module.identifier,
                                 imported=module.identifier in imported)
            models = model_diff(
                owned_models(baseline, module.identifier),
                owned_models(current, module.identifier),
            )
            for item in drift["removed"]:
                violations.append(f"{module.identifier}: removed/renamed field {item} with no record")
            for item in drift["retyped"]:
                violations.append(f"{module.identifier}: retyped field {item} with no record")
            for model_name, field_name, removed in choice_diff(baseline, current):
                violations.append(
                    f"{module.identifier}: removed/renamed Selection choice(s) "
                    f"{removed} on {model_name}.{field_name} with no record"
                )
            # A model moved into one of the module's dependencies keeps its table: not a removal.
            removed_models, _moved, move_breaks = split_model_moves(
                models["removed"], baseline, surface, module.identifier,
                deps.get(module.identifier, set()),
            )
            for msg in move_breaks:
                violations.append(f"{module.identifier}: {msg} with no record")
            for name in removed_models:
                violations.append(f"{module.identifier}: removed model {name} with no record")
            for name, old_t, new_t in models["table_renamed"]:
                violations.append(f"{module.identifier}: renamed table {name} ({old_t}->{new_t}) with no record")

        if violations:
            raise ConfigurationError(
                "Refusing to upgrade: third-party module(s) made unsanctioned breaking schema "
                "changes (code diverged from the baseline shipped in the module's own package "
                "with no recorded migration). The publisher must record the change via "
                "`resolve` and re-publish. Offending:\n  - " + "\n  - ".join(violations)
            )

    async def _replay_schema_changes(cls, progress=None):
        """Replay sanctioned ledger changes for installed modules, dependencies first (see
        `_ledger_ordered`).

        Per-module and install-scoped: each installed module replays its own entries with
        id > its schema_applied_id; entries for uninstalled modules are skipped. Runs inside
        the upgrade transaction (after schema sync), so it commits or rolls back atomically.
        Idempotent — once a module's mark is advanced, its entries are not re-applied.
        """
        import os

        from fullfinity.engine.db import invalidate_statement_cache
        from fullfinity.engine.schema_changes import max_id

        env = env_ctx.get()
        installed = (
            await get_model("Module")
            .filter(state="Installed")
            .with_fields("id", "identifier", "schema_applied_id", "path", "requires_engine", "dependencies")
            .all()
        )
        # Downgrade guard. The per-module mark is a version clock: a DB's schema_applied_id is
        # only ever set to an id that exists in the ledger. If the code on disk has a SMALLER
        # max ledger id than the DB's mark, the installed module is OLDER than the schema this
        # DB already carries (the customer plugged in a previous version). Migrations are
        # forward-only — there is no down-migration — and the additive sync would silently
        # re-add the columns the newer version reshaped away (stranding data under the new
        # names). Refuse, loudly, rather than run the older code against a newer schema.
        behind = []
        for module in installed:
            if not module.path:
                continue
            ceiling = max_id(os.path.abspath(module.path))
            if (module.schema_applied_id) > ceiling:
                behind.append(f"{module.identifier}: DB at schema id {module.schema_applied_id}, "
                              f"installed code only ships up to {ceiling}")
        if behind:
            raise ConfigurationError(
                "Refusing to upgrade: a module on disk is OLDER than the schema this database "
                "already carries (a downgrade). Migrations are forward-only — restore the newer "
                "module version (or restore from a backup taken before the upgrade). Offending:\n"
                "  - " + "\n  - ".join(behind)
            )
        # Engine-compatibility gate: refuse to upgrade an installed app that targets a different
        # engine major than the one now running (e.g. a 1.x app on a freshly-installed 2.0 engine).
        cls._validate_engine_compatibility(installed)
        # Install-time gate for THIRD-PARTY modules (app-store installs that never went
        # through our CI). Refuse to upgrade one whose shipped code diverged from its shipped
        # baseline with no sanctioned record — or that ships a stored surface but no baseline.
        cls._validate_third_party_baselines(env, installed)
        pending = cls._pending_ledger_entries(installed)
        if not pending:
            return
        if progress:
            progress.log(f"Replaying {len(pending)} schema change(s)")

        # Collapse rename chains BEFORE applying: a chain (X->Y, Y->Z) within the pending
        # set must become a single X->Z. The intermediate column (Y) never exists in the DB
        # — the additive diff only added the FINAL field (Z) — so applying each hop
        # independently would fail on the missing intermediate. Operates on the pending set,
        # so a DB already mid-chain only collapses the hops it still needs.
        # Every table dropped in this batch — lets a parent dropped before its child
        # CASCADE past that (also-dropped) child without cascading past a survivor.
        delete_model_tables = frozenset(e["table"] for e in pending if e.get("action") == "delete_model")
        builder_notices = []
        for entry in cls._ledger_ordered(cls._collapse_rename_chains(pending), installed):
            await cls._apply_schema_change(env, entry, delete_model_tables=delete_model_tables)
            # A ledger entry runs its DDL straight on `conn` (not through execute_ddl), so shed
            # the prepared-statement plans it just invalidated — inside this one upgrade
            # transaction a stale plan is fatal, not retryable. See db.invalidate_statement_cache.
            await invalidate_statement_cache(env.conn)
            # After the base change lands, carry DB-stored Builder customizations across it (a
            # rename rewrites their references; a delete prunes them) so a customer's no-code
            # customizations keep working through the upgrade — no CLI, no manual fix. Rides this
            # same id-clock, so it applies once per DB, inside this atomic transaction.
            from fullfinity.engine.builder_reference_replay import carry_ledger_entry
            builder_notices.extend(await carry_ledger_entry(env, entry))
        if builder_notices and progress:
            progress.log(f"Carried {len(builder_notices)} Builder customization(s) across base changes")

        # Advance each touched module's high-water mark to the highest ORIGINAL id it
        # covered (including collapsed-away intermediate hops), so nothing re-applies.
        highest = {}
        for entry in pending:
            highest[entry["module"]] = max(highest.get(entry["module"], 0), entry["id"])
        by_identifier = {m.identifier: m for m in installed}
        for module_id, applied_id in highest.items():
            if module_id in by_identifier:
                await by_identifier[module_id].update(schema_applied_id=applied_id)

    def _pending_ledger_entries(cls, installed):
        """Every installed module's ledger entries this DB has not applied yet, in replay order.

        Each module's ledger lives inside its own directory (Module.path) and its ids are a
        clock of its OWN — `cost_center` #6 and `accounting_budget` #3 say nothing about each
        other. So the combined set is ordered by module dependency first (see `_ledger_ordered`),
        then by id within a module.
        """
        import os

        from fullfinity.engine.schema_changes import entries_after

        pending = []
        for module in installed:
            if module.path:
                pending.extend(entries_after(os.path.abspath(module.path), module.schema_applied_id))
        return cls._ledger_ordered(pending, installed)

    def _ledger_ordered(cls, entries, installed):
        """Order ledger entries dependencies-first, then by id within each module.

        Ids are per-module clocks, so sorting the combined set by bare id interleaves modules
        arbitrarily — and entries DO cross module lines: a field in `accounting_budget` holds
        ids into a table `cost_center` renames. Sorted by id, the budget's rename (#3) copied
        those ids into its new column before cost_center's #6 had moved the rows they point
        at, and the upgrade died on the foreign key. A dependent's change can lean on its
        dependency's; never the reverse.
        """
        graph = cls.build_dependency_graph(installed)
        rank = {identifier: i for i, identifier in enumerate(reversed(cls.topological_sort(graph)))}
        return sorted(entries, key=lambda e: (rank.get(e["module"], len(rank)), e["id"]))

    async def _carry_module_renames(cls, catalog):
        """Carry every INSTALLED module a ledger says was renamed onto the module it became.

        A `rename_module` entry (see `schema_changes`) declares that this module is what module
        `from` became. Without it the engine sees two unrelated modules: the old one installed
        with no code (its menus, actions and settings tab live, pointing at models that no
        longer exist) and the new one installed fresh — and a fresh install stamps its ledger
        as already applied, so the table renames written for exactly this upgrade never run and
        the data stays stranded in the old tables. Nothing raises.

        So the old row is renamed in place, here, before the operation reads which modules are
        installed: same row, same install state, same ledger mark (the ids continue in the
        moved ledger), so the table renames replay and the update's own cleanup deletes the
        old module's menus and views, which the new module no longer declares. Ownership of
        menus, views, actions and the rest is re-keyed to the new module — some record it by
        identifier and some by display name. When the new module is already installed (two
        modules merged), the old module's records are handed to it and the old row goes.

        Raw SQL on columns `module` has always had: this runs before the schema sync, which is
        why it can come first at all (the composition the sync builds reads these rows).
        Returns [(old, new)] carried; idempotent — once carried, no row has the old name.
        """
        from fullfinity.engine.schema_changes import module_renames

        renames = module_renames({mid: entry["path"] for mid, entry in catalog.items()})
        if not renames:
            return []
        env = env_ctx.get()
        conn = env.conn
        if await conn.fetchval("SELECT to_regclass('module')") is None:
            return []  # the database's first install: nothing is installed to carry
        rows = await conn.fetch("SELECT id, identifier, name, state FROM module")
        by_identifier = {row["identifier"]: dict(row) for row in rows}
        carried = []
        for old, new in sorted(renames.items()):
            old_row = by_identifier.get(old)
            # A row that is not installed is only a catalog listing; the module-list refresh
            # removes it once its code is gone. And while the old code is still on disk, the
            # old module still exists — the release gate refuses that contradiction.
            if old_row is None or old_row["state"] != "Installed" or old in catalog:
                continue
            new_row = by_identifier.get(new)
            if new_row is not None and new_row["state"] == "Installed":
                # Merged into a module this database already has: that row stays, with its own
                # mark — the old module's ledger clock means nothing to it.
                survivor, new_name = new_row, new_row["name"]
                await cls._repoint_module_references(conn, old_row["id"], survivor["id"])
                await conn.execute("DELETE FROM module WHERE id = $1", old_row["id"])
            else:
                if new_row is not None:
                    # The new module's catalog listing (a module-list refresh wrote it): the
                    # installed row takes its place, and whatever hangs off the listing with it.
                    await cls._repoint_module_references(conn, new_row["id"], old_row["id"])
                    await conn.execute("DELETE FROM module WHERE id = $1", new_row["id"])
                new_name = catalog[new]["name"]
                await conn.execute(
                    "UPDATE module SET identifier = $1, name = $2, path = $3 WHERE id = $4",
                    new, new_name, catalog[new]["path"], old_row["id"],
                )
                survivor = {**old_row, "identifier": new, "name": new_name}
            await cls._rekey_module_ownership(env, old_row, new, new_name, by_identifier)
            by_identifier.pop(old, None)
            by_identifier[new] = survivor
            carried.append((old, new))
            logger.info(f"Module {old!r} carried onto {new!r} (declared rename_module)")
        if carried:
            invalidate_all_caches()
        return carried

    async def _repoint_module_references(cls, conn, from_id, to_id):
        """Point every foreign key into `module` at `to_id` instead of `from_id` — read from the
        physical constraint graph, so a table added later is covered without being listed."""
        refs = await conn.fetch(
            """
            SELECT c.conrelid::regclass::text AS table_name, a.attname AS column_name
            FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.confrelid = 'module'::regclass AND c.contype = 'f'
            """
        )
        for ref in refs:
            await conn.execute(
                f"UPDATE {quote_identifier(ref['table_name'])} SET {quote_identifier(ref['column_name'])} = $1 "
                f"WHERE {quote_identifier(ref['column_name'])} = $2",
                to_id, from_id,
            )

    async def _rekey_module_ownership(cls, env, old_row, new_identifier, new_name, by_identifier):
        """Re-key the `module` column of every engine record that names its owning module —
        menus, views, actions, groups, access rules, crons, reports, templates, translations,
        the stored model registry. Some record the identifier and some the display name, so
        both move. Every model with a stored `module` Char is one of these (the column means
        nothing else anywhere), so the set is read from the registry instead of listed.

        A display name is not unique; one another module also carries is left alone rather
        than handing that module's records over too."""
        conn = env.conn
        pairs = [(old_row["identifier"], new_identifier)]
        name_shared = any(
            row["name"] == old_row["name"] and row["id"] != old_row["id"] for row in by_identifier.values()
        )
        if old_row["name"] != new_name and not name_shared:
            pairs.append((old_row["name"], new_name))
        tables = set()
        for definition in env.model_registry.values():
            if not isinstance(definition, dict) or not definition.get("_table_name"):
                continue
            field = (definition.get("fields") or {}).get("module")
            if field and field.get("type") == "Char" and field.get("store") is not False:
                tables.add(definition["_table_name"])
        for table in sorted(tables):
            has_column = await conn.fetchval(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = $1 AND column_name = 'module'",
                table,
            )
            if not has_column:
                continue
            for old, new in pairs:
                await conn.execute(
                    f"UPDATE {quote_identifier(table)} SET module = $1 WHERE module = $2", new, old
                )

    async def _refuse_orphaned_modules(cls, catalog, leaving=()):
        """Stop a module operation while an installed module has no code on this server.

        Such a module cannot be updated, and leaving it installed is what kept a renamed app's
        menus live next to its successor, each opening a screen whose model was gone, while the
        data sat in tables nothing read. Its way out exists on the version already running:
        uninstalling reads what to drop from the database, not from the code. So every
        operation except that uninstall (`leaving`) refuses, naming the module. Runs after
        `_carry_module_renames`, so a declared rename is never an orphan."""
        conn = env_ctx.get().conn
        if await conn.fetchval("SELECT to_regclass('module')") is None:
            return  # the database's first install
        rows = await conn.fetch("SELECT identifier, name, path FROM module WHERE state = 'Installed'")
        orphans = [r for r in rows if r["identifier"] not in catalog and r["identifier"] not in set(leaving)]
        if not orphans:
            return
        logger.error(
            "Installed module(s) with no code on disk: "
            + ", ".join(f"{r['identifier']} ({r['path']})" for r in orphans)
            + ". Uninstall them (`--uninstall " + ",".join(r["identifier"] for r in orphans) + "`), "
            "restore their code, or — if one was renamed — declare `rename_module` in the "
            "schema_changes.yaml of the module it became."
        )
        raise UserError(t_plural(
            "{modules} is installed, but its code is no longer on this server. Uninstall it "
            "from Apps (this removes its data) or restore its code, then try again.",
            "{modules} are installed, but their code is no longer on this server. Uninstall "
            "them from Apps (this removes their data) or restore their code, then try again.",
            count=len(orphans),
            modules=summarize_list(sorted(r["name"] or r["identifier"] for r in orphans)),
        ))

    async def _rename_tables_before_sync(cls, progress=None):
        """Move every pending `rename_model` table to its new name BEFORE the additive sync.

        The additive sync diffs the stored registry against the code, and a renamed model looks
        like a brand-new one there: it would CREATE the new table empty and point every relation
        at it. The replay's rename then finds its target taken and stands down — the rows stay
        stranded under the old name, nothing raises, and the feature comes up empty. Done here
        first, the sync finds the table already at its new name (with its rows) and only
        reconciles its columns; the replay's own pass of the entry is then a no-op that still
        carries Builder references across. Same transaction as the rest of the update.
        """
        from fullfinity.engine.db import invalidate_statement_cache

        env = env_ctx.get()
        installed = (
            await get_model("Module")
            .filter(state="Installed")
            .with_fields("id", "identifier", "schema_applied_id", "path", "dependencies")
            .all()
        )
        renames = [e for e in cls._pending_ledger_entries(installed) if e["action"] == "rename_model"]
        for entry in renames:
            await cls._apply_schema_change(env, entry)
        if renames:
            await invalidate_statement_cache(env.conn)
            if progress:
                progress.log(f"Renamed {len(renames)} table(s) ahead of the schema migration")

    def _collapse_rename_chains(cls, pending):
        """Collapse linear rename chains per (module, model): (X->Y, Y->Z) -> (X->Z).

        Returns the entries to actually apply: each collapsed rename carries straight from
        the column the DB has (the chain start) to the final field name (which exists, added
        by the additive diff), skipping intermediate names that were never materialized.
        Non-rename entries pass through unchanged. Result is ordered by id.
        """
        passthrough = [e for e in pending if e["action"] != "rename"]
        groups = {}
        for e in pending:
            if e["action"] == "rename":
                groups.setdefault((e["module"], e["model"]), []).append(e)

        collapsed = []
        for (module, model), renames in groups.items():
            nxt = {e["from"]: (e["to"], e["id"]) for e in renames}
            tos = {e["to"] for e in renames}
            starts = [e["from"] for e in renames if e["from"] not in tos]  # chain heads
            for start in starts:
                cur, first_id, seen = start, None, set()
                while cur in nxt and cur not in seen:
                    seen.add(cur)
                    to, eid = nxt[cur]
                    first_id = eid if first_id is None else first_id
                    cur = to
                collapsed.append({
                    "id": first_id, "module": module, "model": model,
                    "action": "rename", "from": start, "to": cur,
                })
        return sorted(passthrough + collapsed, key=lambda e: e["id"])

    async def update_modules(cls, modules, skip_implicit_install=False, cli_mode=False, skip_module_list_update=False):
        """Update multiple modules in a batch.

        Runs as a system operation (see `_system_operation`): a module operation
        does not inherit the caller's company selection, so a UI-triggered install
        behaves exactly like a CLI one — and it acts AS the seeded System user, so
        install/data hooks and any computed field hydrated during import read a real
        system actor on `env.user` rather than None (from the CLI there is no user).

        The schema window wraps BOTH of those, because resolving the System user is itself
        a read of `sysuser` — the very table an upgrade may be about to add a column to.
        See `Env.schema_window`.
        """
        with _op_schema_window():
            async with _acting_as_system_user():
                with _system_operation():
                    return await cls._update_modules_impl(modules, skip_implicit_install=skip_implicit_install, cli_mode=cli_mode, skip_module_list_update=skip_module_list_update)

    async def _update_modules_impl(cls, modules, skip_implicit_install=False, cli_mode=False, skip_module_list_update=False):
        import time
        from fullfinity.engine.base import elevate
        from fullfinity.engine.progress import StepProgress

        # Ensure modules is a list of RECORDS. `list()` is the whole job: a single record
        # iterates as itself and a recordset iterates as its records, so both arrive here
        # the same shape. The isinstance check this replaces asked the wrong question —
        # `filter().all()` returns a recordset, which is not a `list`, so it got wrapped
        # into a one-element list whose element was all 41 modules, and the first
        # `m.identifier` raised SingletonError before `-u all` updated anything.
        modules = list(modules)

        if not modules:
            logger.info("No modules to update")
            return

        with elevate():
            # DISCOVER — files only. Nothing is written before the schema sync below (see
            # `perform_migration`); the module rows and the integration registry derived from
            # the manifests are applied after it. `skip_module_list_update` leaves that APPLY
            # to a caller that does its own (uninstall).
            catalog = _discover_module_catalog()
            # A module the ledger says was renamed is carried onto its new identifier before
            # anything below reads which modules are installed; then nothing installed may be
            # missing its code.
            carried = dict(await cls._carry_module_renames(catalog))
            await cls._refuse_orphaned_modules(catalog)

            # Fresh claim registry for this batch (managed-record relocation hand-off).
            _su_env0 = env_ctx.get()
            if _su_env0:
                _batch_claimed_managed[_su_env0.db_name] = {}

            # Install STATE is the row's; what a module depends on is the disk's (the stored
            # dependencies are rewritten only by the APPLY after the sync).
            all_modules = (
                await cls.filter()
                .with_fields("id", "identifier", "name", "state", "dependencies", "path", "implicit")
                .all()
            )
            modules_by_id = {m.identifier: m for m in all_modules}
            installed_ids = {m.identifier for m in all_modules if m.state == "Installed"}

            def deps_of(mid):
                entry = catalog.get(mid)
                if entry is not None:
                    return entry["dependencies"]
                record = modules_by_id.get(mid)
                return list(record.dependencies or []) if record else []

            # Build set of module identifiers to update (including dependents)
            # (A caller's records were read before the carry: name them by what they became.)
            modules_to_update = {carried.get(m.identifier, m.identifier) for m in modules}

            # Find all modules that depend on any of the modules being updated
            # Recursively include dependents of dependents
            added = True
            while added:
                added = False
                for mod in all_modules:
                    if mod.state != "Installed" or mod.identifier in modules_to_update:
                        continue
                    # Check if this module depends on any module being updated
                    for dep in deps_of(mod.identifier):
                        if dep in modules_to_update:
                            modules_to_update.add(mod.identifier)
                            added = True
                            break

            # Check if any modules to update have new dependencies that aren't installed
            # Collect all missing dependencies
            missing_deps = set()
            for mid in modules_to_update:
                for dep in deps_of(mid):
                    if dep not in installed_ids:
                        missing_deps.add(dep)

            # Install missing dependencies first (using batch install). Named by identifier:
            # one new on disk has no row until the install applies the catalog.
            if missing_deps:
                missing_modules = sorted(dep for dep in missing_deps if dep in catalog or dep in modules_by_id)
                if missing_modules:
                    logger.info(f"Installing new dependencies: {', '.join(missing_deps)}")
                    await cls.install_modules(missing_modules, skip_implicit_install=True, cli_mode=cli_mode)
                    # Re-fetch installed_ids after installing new deps
                    installed_ids.update(missing_modules)

            # Sort modules by dependencies - reverse to update dependencies before dependents
            sorted_modules = cls.topological_sort(cls.build_dependency_graph(
                [_graph_node(mid, deps_of(mid)) for mid in modules_to_update if mid in installed_ids]
            ))
            sorted_modules.reverse()

            # Initialize step progress for visual feedback
            progress = StepProgress(
                sorted_modules, title=f"Updating {len(sorted_modules)} module(s)", cli_mode=cli_mode
            )

            try:
                # Run schema migration ONCE at the start for all modules
                # The target registry (Python code) doesn't change between modules, so after one migration
                # source == target for all subsequent modules. This saves ~0.5s per module.
                # It always runs: the APPLY below writes manifest-derived records, which is
                # only safe once the schema has been synced.
                runner = await cls.filter(identifier="core").first()
                # Tables a ledger renames move first, so the sync below sees them at their
                # new name with their rows instead of creating them empty.
                await cls._rename_tables_before_sync(progress=progress)
                progress.log("Running schema migration for all modules")
                await runner.perform_migration(module=None, progress=progress)

                # Replay sanctioned ledger changes now that the schema is synced (new
                # columns exist, old ones are still present) — inside the same transaction,
                # so data carry-over commits or rolls back atomically with the migration.
                await cls._replay_schema_changes(progress=progress)

                # Now — and not in the additive pass — add the UNIQUE constraints that pass
                # deferred. A constraint is a promise about data, and the replay above is what
                # reshapes the data to keep it (the "(company, number)" constraint on the
                # financial documents is addable only once the entry clearing the "Draft"
                # placeholder has run). Same transaction, so it commits or rolls back with
                # everything else. No-op when nothing was deferred.
                await DatabaseManager().finalize_deferred_unique(env_ctx.get(), progress=progress)

                # APPLY: the schema now matches the code and the ledger has reshaped the data,
                # so the records derived from manifests are written now — module rows (every
                # manifest field, a new one included) and the integration registry (which
                # reads and links tables a release may introduce). Before the per-module
                # update below, so each module is updated from its current row.
                if not skip_module_list_update:
                    progress.log("Applying the module list")
                    await cls._apply_module_rows(catalog)
                    await cls.sync_integration_registry()

                for i, module_identifier in enumerate(sorted_modules):
                    module = (
                        await cls.filter(identifier=module_identifier)
                        .with_fields("id", "identifier", "name", "state", "dependencies", "path", "implicit")
                        .first()
                    )
                    if module:
                        progress.start_step(f"Updating {module_identifier}")
                        # Skip migration and post-cleanup since we handle them at batch level
                        try:
                            await module.immediate_update(
                                skip_dependents=True,
                                skip_implicit_install=True,  # We'll do this once at the end
                                skip_migration=True,
                                skip_post_cleanup=True,  # We'll do cleanup once at the end
                                progress=progress,
                            )
                        except Exception as exc:
                            # A CUSTOM module failing to re-import against the new base almost always
                            # means it references a field/model/anchor a release renamed or removed —
                            # its view/report re-import raises. Our own modules are CI-gated, so a
                            # first-party failure is a real bug (let it surface raw). For a custom
                            # module, turn the raw traceback into an actionable pointer: the upgrade
                            # rolls back atomically (nothing changed), and `preview --db` lists exactly
                            # what to fix. See docs/.../architecture/upgrade-transparency.md.
                            from fullfinity.engine.schema_baseline import is_under_product

                            if module.path and not is_under_product(module.path):
                                raise UserError(t(
                                    "Custom module '{module}' no longer composes against the new base "
                                    "— it references something this release renamed or removed ({error}). "
                                    "Run `./fullfinity-server preview --db <db>` for the full punch-list "
                                    "of declarative references to fix, then re-run the upgrade. Nothing "
                                    "was changed — the upgrade rolled back.",
                                    module=module_identifier, error=str(exc),
                                )) from exc
                            raise
                        progress.complete_step(f"{module_identifier} updated")

                # Enforce any NOT NULL constraints the migration deferred until after the
                # post_update hooks ran (a newly-required field whose default depends on
                # records a hook creates). No-op when nothing was deferred.
                env = env_ctx.get()
                await DatabaseManager().finalize_deferred_not_null(env, progress=progress)

                # Final cleanup (once for all modules instead of per-module)
                await env.build_caches(only_user_registry=True)

                await _bump_cache_version(env, user_registry=True)

                clear_view_cache()
                invalidate_all_caches()

                from fullfinity.engine.module_registry import clear_installed_modules_cache
                from fullfinity.engine.controller import clear_db_controller_cache

                clear_installed_modules_cache(env.db_name)
                clear_db_controller_cache(env.db_name)

                # Auto-install implicit modules
                if not skip_implicit_install:
                    await cls.install_implicit_modules()

                progress.finish("All modules updated successfully")
            except Exception:
                # Update failed — DB transaction will rollback automatically.
                # Invalidate in-memory caches so the next request rebuilds cleanly.
                logger.warning("Module update failed, invalidating environment caches")
                env = env_ctx.get()
                from fullfinity.engine.middleware import initialized_orms
                from fullfinity.engine.module_registry import clear_installed_modules_cache
                from fullfinity.engine.controller import clear_db_controller_cache

                Env.clear_cache(env.db_name)
                Env._model_cache_versions[env.db_name] = 0
                Env._user_registry_versions[env.db_name] = 0
                initialized_orms.pop(env.db_name, None)
                clear_installed_modules_cache(env.db_name)
                clear_db_controller_cache(env.db_name)
                clear_view_cache()
                invalidate_all_caches()
                raise
            finally:
                # The schema window is owned by the operation entry (`update_modules`),
                # which closes it once every step here — including the post-update hooks —
                # has run against the freshly-synced schema.
                _su_env = env_ctx.get()
                if _su_env:
                    _batch_claimed_managed.pop(_su_env.db_name, None)

    async def immediate_update(
        self,
        skip_dependents=False,
        skip_implicit_install=False,
        skip_migration=False,
        skip_post_cleanup=False,
        progress=None,
    ):
        """
        Update this module.

        When called directly (without skip flags), delegates to update_modules for batch optimization.
        When called with skip flags (from update_modules), runs the actual update logic.
        """
        import time
        from fullfinity.engine.base import elevate

        # If called directly (not from update_modules), delegate to batch method
        # This ensures dependents are updated efficiently in one batch
        if not skip_migration and not skip_post_cleanup:
            name = self.name
            await Module.update_modules([self], skip_implicit_install=skip_implicit_install)
            return app_reload(t("{name} has been updated.", name=name))

        # Called from update_modules with skip flags - run actual update logic
        # Create a default progress indicator for API calls if none provided
        if progress is None:
            progress = StepProgress([self.identifier], title=f"Updating {self.name}", cli_mode=False)
            progress.start_step(f"Updating {self.identifier}")

        update_start = time.perf_counter()
        env = env_ctx.get()
        db_name = env.db_name

        # Take the module-operation gate BEFORE any state changes, so requests and cron
        # jobs wait for the entire update to complete (see perform_migration).
        from fullfinity.engine import module_op_lock

        newly_acquired = await module_op_lock.acquire(db_name)

        try:
            with elevate():
                if self.state != "Installed":
                    pass

                t0 = time.perf_counter()
                progress.log("Running pre-update hooks")
                await self.execute_hooks("pre_update")
                t1 = time.perf_counter()

                # Skip migration if already run by update_modules at the batch level
                if skip_migration:
                    t2 = t1
                else:
                    progress.log("Migrating database schema")
                    # perform_migration will see flag is already set and won't re-set/clear it
                    await self.perform_migration(self.name, progress=progress)
                    t2 = time.perf_counter()

                progress.log("Importing views and data")
                # Same seam on the update path, so a module's data import sees the same prepared
                # database whichever way it got here.
                demo_mail_floor = await self._demo_mail_floor()
                await self.execute_hooks("pre_data")
                await self.import_views(progress=progress)
                t3 = time.perf_counter()

                # Recompute stored computed fields (ensures changed calculation logic is applied)
                progress.log("Recomputing stored computed fields")
                await self.recompute_stored_fields(progress=progress)
                t3b = time.perf_counter()

                # Skip post-cleanup when called from update_modules (done once at batch level)
                if skip_post_cleanup:
                    t4 = t5 = t6 = t3
                    progress.log("Running post-update hooks")
                    await self.execute_hooks("post_update")
                    await self._withhold_demo_mail(demo_mail_floor)
                    t5 = time.perf_counter()
                else:
                    # Rebuild user registry after importing security records (ModelAccess, Groups, etc.)
                    # This ensures updated permissions take effect immediately
                    await env.build_caches(only_user_registry=True)
                    t4 = time.perf_counter()

                    # Bump user registry version (after commit) so other workers rebuild
                    # their permissions cache from committed state, not mid-transaction.
                    await _bump_cache_version(env, user_registry=True)

                    # Clear the view cache to ensure updated views are properly resolved
                    clear_view_cache()
                    invalidate_all_caches()

                    progress.log("Running post-update hooks")
                    await self.execute_hooks("post_update")
                    await self._withhold_demo_mail(demo_mail_floor)
                    t5 = time.perf_counter()

                    # Skip updating dependents when called from update_modules (already sorted)
                    if not skip_dependents:
                        await self.update_dependents()

                    # Clear the installed modules cache
                    from fullfinity.engine.module_registry import clear_installed_modules_cache
                    from fullfinity.engine.controller import clear_db_controller_cache

                    clear_installed_modules_cache(db_name)
                    # Clear controller cache so controllers are recomposed with updated module's extensions
                    clear_db_controller_cache(db_name)

                    # Auto-install implicit modules whose dependencies are now satisfied
                    # Skip this during uninstall operations to prevent re-installing modules being uninstalled
                    if not skip_implicit_install:
                        await Module.install_implicit_modules()
        finally:
            # Release the module-op gate after the txn settles (commit or rollback).
            if newly_acquired:
                _defer_module_op_release(db_name)

    async def recompute_stored_fields(self, progress=None, batch_size: int = 500):
        """
        Recompute all stored computed fields for models belonging to this module.
        This ensures that when calculation logic changes, existing records get updated values.

        Args:
            progress: Optional progress tracker for visual feedback
            batch_size: Number of records to process per batch
        """
        from fullfinity.engine.env import Env
        from fullfinity.engine.context import env_ctx

        env = env_ctx.get()
        db_name = env.db_name
        model_cache = Env._model_caches.get(db_name, {})

        if not model_cache:
            return

        module_identifier = self.identifier

        # Find all models belonging to this module that have stored computed fields.
        #
        # __inherit__ extensions are aliased to the SAME composed class object under
        # multiple names in the cache (e.g. Message, EmailMessage, MessageHelpdesk,
        # MessageLivechat all point to one composed Message class sharing one table).
        # Dedupe by object identity so a shared table is swept ONCE, not once per alias
        # over the same rows — mirrors the processed_class_ids guard in env.py.
        models_to_process = []
        processed_class_ids = set()
        for model_name, Model in model_cache.items():
            class_id = id(Model)
            if class_id in processed_class_ids:
                continue

            # Check if model belongs to this module
            model_module = getattr(Model, "_module", None)
            if model_module != module_identifier:
                continue

            # Skip transient models
            if getattr(Model, "_transient", False):
                continue

            processed_class_ids.add(class_id)

            # Find stored computed fields — all but the EDITABLE ones (`readonly=False`).
            # An editable compute's stored value is the answer once somebody has given one:
            # an order's pricelist, payment terms or tax rule default from the customer and
            # stay what the salesperson picked. A wholesale re-derivation cannot tell the two
            # apart, so it put the default back over every choice — each `-u all` re-pointed
            # every existing sale order at the default pricelist. A calculation change
            # reaches an editable compute the way it reaches a user: when what it derives
            # from moves.
            editable = editable_computes(Model)
            stored_computed_fields = []
            for field_name, field_def in Model._fields.items():
                if field_def.calculate and field_def.store and field_name not in editable:
                    stored_computed_fields.append(field_name)

            if stored_computed_fields:
                models_to_process.append((model_name, Model, stored_computed_fields))

        if not models_to_process:
            return

        if progress:
            progress.log(f"Recomputing stored fields for {len(models_to_process)} model(s)")

        for model_name, Model, fields in models_to_process:
            try:
                # Records a `_controlled_edits` rule freezes keep their stored figures. A
                # posted invoice's totals are what was posted — its journal entry and its
                # payments were made against them — so a calculation that has changed since
                # applies to the records still being worked on, never retroactively to the
                # books: re-deriving them gave a posted invoice a tax its entry never carried
                # and marked as paid an amount nobody paid. A frozen record's figures still
                # move the way they always do, when what they derive from moves (a payment);
                # a fix that must reach posted history is a `data` ledger entry, by name.
                live = unfrozen_records(Model)

                # Count total records
                count = await Model.filter(live).count()
                if count == 0:
                    continue

                if progress:
                    progress.log_detail(f"  {model_name}: Recomputing {len(fields)} field(s) for {count} record(s)")

                # Process in batches
                offset = 0
                processed = 0

                while True:
                    # Fetch batch of records
                    records = (
                        await Model.filter(live)
                        .order_by("id ASC")
                        .skip_calculated_fields()
                        .limit(batch_size)
                        .offset(offset)
                        .all()
                    )

                    if not records:
                        break

                    # Hydrate the whole batch in ONE call. Per record, each call computes
                    # for every row the batch holds, so a 500-row batch ran each compute
                    # 500 times — quadratic, and several seconds for a hundred records.
                    # The batch form is the same work either way and is what the recordset
                    # contract is for.
                    await RecordList(list(records)).hydrate_calculated_fields(
                        only_fields=set(fields)
                    )

                    # Bulk persist all records in this batch
                    await Model._bulk_persist_stored_calculated_fields(records, set(fields))

                    processed += len(records)
                    offset += batch_size

                    if progress and processed % 2000 == 0:
                        progress.log_detail(f"    Processed {processed}/{count} records...")

            except Exception as e:
                # Raised, not skipped: a model whose stored values could not be recomputed
                # keeps the answers of the OLD calculation, and every filter, total and state
                # reading them is wrong with nothing to say so. The update is atomic, so
                # failing it leaves the database exactly as it was before the upgrade.
                if progress:
                    progress.log_detail(f"  Error recomputing {model_name}: {e}")
                raise

    async def uninstall_modules(cls, modules, cli_mode=False, decline_auto_install=True):
        """Uninstall multiple modules, expanding to dependents.

        Runs as a system operation (see `_system_operation`): a module operation
        does not inherit the caller's company selection, so a UI-triggered install
        behaves exactly like a CLI one — and acts AS the seeded System user so hooks and
        computed fields hydrated during teardown read a real actor on `env.user`, not None.

        `decline_auto_install` records the removal as deliberate, so an implicit module stays
        gone instead of returning at the next upgrade. It is the default because an uninstall
        normally IS someone's decision. Pass False when the removal is a consequence rather
        than a choice — a licence lapsing takes the enterprise addons down, and re-activating
        must bring the implicit ones straight back.
        """
        _refuse_inside_a_test()
        with _op_schema_window():
            async with _acting_as_system_user():
                with _system_operation():
                    return await cls._uninstall_modules_impl(
                        modules, cli_mode=cli_mode, decline_auto_install=decline_auto_install
                    )

    async def _uninstall_modules_impl(cls, modules, cli_mode=False, decline_auto_install=True):
        from fullfinity.engine.base import elevate
        from fullfinity.engine.progress import StepProgress

        # Ensure modules is a list of RECORDS. `list()` is the whole job: a single record
        # iterates as itself and a recordset iterates as its records, so both arrive here
        # the same shape. The isinstance check this replaces asked the wrong question —
        # `filter().all()` returns a recordset, which is not a `list`, so it got wrapped
        # into a one-element list whose element was all 41 modules, and the first
        # `m.identifier` raised SingletonError before `-u all` updated anything.
        modules = list(modules)

        if not modules:
            logger.info("No modules to uninstall")
            return

        with elevate():
            # DISCOVER — files only; nothing is written before the uninstall's schema sync
            # (see `perform_migration`). The rows are applied once it has run, below.
            catalog = _discover_module_catalog()
            carried = dict(await cls._carry_module_renames(catalog))

            # Get all installed modules. Their install state is the row's; what each depends
            # on is the disk's.
            all_installed = (
                await cls.filter(state="Installed")
                .with_fields("id", "identifier", "name", "state", "dependencies", "path", "implicit")
                .all()
            )
            installed_by_id = {m.identifier: m for m in all_installed}
            nodes = [
                _graph_node(
                    m.identifier,
                    catalog[m.identifier]["dependencies"] if m.identifier in catalog else m.dependencies,
                )
                for m in all_installed
            ]

            # Build set of module identifiers to uninstall (the named ones plus every
            # installed module that depends on them, transitively). Shared with the
            # removal preview the Apps screen shows — see `expand_uninstall_chain`.
            requested = [carried.get(m.identifier, m.identifier) for m in modules]
            modules_to_uninstall = set(cls.expand_uninstall_chain(requested, nodes))
            # Uninstalling a module whose code is gone is the way out of the refusal, so it
            # is the one operation an orphan may be part of.
            await cls._refuse_orphaned_modules(catalog, leaving=modules_to_uninstall)

            # Sort modules by dependencies - dependents first for uninstall (no reverse)
            # This ensures modules that depend on others are uninstalled before their dependencies
            sorted_modules = cls.topological_sort(cls.build_dependency_graph(
                [node for node in nodes if node.identifier in modules_to_uninstall]
            ))

            # For single module, use immediate_uninstall directly (simpler flow); batch
            # uninstall otherwise: hooks, migration and cleanup in phases instead of
            # repeating build_caches for each module.
            if len(sorted_modules) == 1:
                module = installed_by_id.get(sorted_modules[0])
                if module:
                    await module.immediate_uninstall(skip_dependents=True, skip_dep_update_for=modules_to_uninstall)
            elif sorted_modules:
                await cls._batch_uninstall_modules(sorted_modules, installed_by_id, modules_to_uninstall, cli_mode)

            # The uninstall has synced the schema; what follows writes.
            #
            # Record the removal as deliberate — but only for the modules the caller NAMED.
            # The dependents expanded above come down as a consequence of this uninstall, not
            # as a decision about them, so re-installing what was actually removed brings its
            # implicit dependents back with it. Rolls back with the transaction if the
            # uninstall fails.
            if decline_auto_install and requested:
                await cls.filter(identifier__in=requested).update(auto_install_declined=True)

            # APPLY the module list discovered above.
            await cls._apply_module_rows(catalog)
            await cls.sync_integration_registry()

    async def _batch_uninstall_modules(cls, sorted_modules, installed_by_id, modules_to_uninstall, cli_mode=False):
        """
        Optimized batch uninstall that avoids redundant registry rebuilds.

        Phases:
        1. Run all pre_uninstall hooks (dependents first, tables still exist)
        2. Set all modules to "Not Installed"
        3. Build caches ONCE and run ONE migration
        4. Cleanup views/menus/security for each module
        5. Run all post_uninstall hooks
        6. Update remaining dependencies ONCE
        """
        from fullfinity.engine.progress import StepProgress
        from fullfinity.engine import module_op_lock

        env = env_ctx.get()
        db_name = env.db_name

        # Take the module-operation gate for the batch (see perform_migration).
        newly_acquired = await module_op_lock.acquire(db_name)

        progress = StepProgress(
            sorted_modules, title=f"Uninstalling {len(sorted_modules)} module(s)", cli_mode=cli_mode
        )

        try:
            try:
                # Phase 1: Run all pre_uninstall hooks (tables still exist)
                progress.log("Running pre-uninstall hooks")
                for module_identifier in sorted_modules:
                    module = installed_by_id.get(module_identifier)
                    if module:
                        progress.log_detail(f"pre_uninstall: {module_identifier}")
                        await module.execute_hooks("pre_uninstall")

                # Phase 2: the modules leave the composition here; their rows are marked
                # "Not Installed" by the migration below, once the schema is synced (nothing
                # is written before it — see `perform_migration`).
                leaving = {
                    module_identifier: {"state": "Not Installed"}
                    for module_identifier in sorted_modules
                    if installed_by_id.get(module_identifier)
                }

                # Phase 2.5: Snapshot the physical schema each module brought in, BEFORE the
                # migration strips attribution (it deletes removed models' registry rows). The
                # per-module captures are merged into ONE batch drop set: cross-module references
                # inside the batch (a dependent's FK into a dependency's table) resolve by dropping
                # the whole tables together, and contributed-column drops target only tables that
                # SURVIVE the batch — a batch-owned table goes wholesale, so never ALTER it.
                # (The single-module path does the same via immediate_uninstall; without this,
                # uninstalling a module that has dependents leaked every table it owned.)
                batch_owned, batch_contributed, batch_inbound = set(), [], []
                per_module_schema = []
                for module_identifier in sorted_modules:
                    module = installed_by_id.get(module_identifier)
                    if module:
                        snap = await module._compute_module_schema_to_drop()
                        per_module_schema.append(snap)
                        batch_owned |= snap[0]
                for owned, contributed, inbound in per_module_schema:
                    batch_contributed.extend(contributed)
                    batch_inbound.extend(inbound)

                # Phase 3: Build caches ONCE and run ONE migration
                progress.log("Migrating database schema")
                # Use first module's perform_migration - it will rebuild caches once
                # and handle all schema changes in one pass
                first_module = installed_by_id.get(sorted_modules[0])
                if first_module:
                    await first_module.perform_migration(
                        module=", ".join(sorted_modules), progress=progress, module_states=leaving
                    )

                # Phase 3.5: Drop the captured physical schema for the whole batch. Survival is
                # judged against the post-migration registry, so batch-owned tables (their rows
                # now deleted) correctly count as non-survivors and go wholesale, while tables
                # outside the batch keep their data and lose only the batch's contributed columns.
                if first_module:
                    await first_module._drop_module_schema(batch_owned, batch_contributed, batch_inbound)

                # Phase 4: Cleanup views/menus/security for each module
                progress.log("Cleaning up views, menus, and security records")
                for module_identifier in sorted_modules:
                    module = installed_by_id.get(module_identifier)
                    if module:
                        progress.start_step(f"Cleaning up {module_identifier}")
                        await module._cleanup_module_records(env, progress)
                        progress.complete_step(f"{module_identifier} cleaned up")

                # Phase 5: Run all post_uninstall hooks
                progress.log("Running post-uninstall hooks")
                for module_identifier in sorted_modules:
                    module = installed_by_id.get(module_identifier)
                    if module:
                        progress.log_detail(f"post_uninstall: {module_identifier}")
                        await module.execute_hooks("post_uninstall")

                # Clear caches after all modules are uninstalled
                from fullfinity.engine.module_registry import clear_installed_modules_cache
                from fullfinity.engine.controller import clear_db_controller_cache

                clear_installed_modules_cache(db_name)
                clear_db_controller_cache(db_name)
                clear_view_cache()
                invalidate_all_caches()

                # Rebuild model cache once
                await env.build_caches(clear_cache=True)

                # Bump user registry version (after commit) so other workers rebuild
                # their permissions cache from committed state.
                await _bump_cache_version(env, user_registry=True)
            except Exception:
                # Uninstall failed — DB transaction will rollback automatically.
                # Invalidate in-memory caches so the next request rebuilds cleanly.
                logger.warning("Module uninstall failed, invalidating environment caches")
                from fullfinity.engine.middleware import initialized_orms
                from fullfinity.engine.module_registry import clear_installed_modules_cache
                from fullfinity.engine.controller import clear_db_controller_cache

                Env.clear_cache(db_name)
                Env._model_cache_versions[db_name] = 0
                Env._user_registry_versions[db_name] = 0
                initialized_orms.pop(db_name, None)
                clear_installed_modules_cache(db_name)
                clear_db_controller_cache(db_name)
                clear_view_cache()
                invalidate_all_caches()
                raise

            # Phase 6: Collect and update all unique dependencies ONCE
            all_deps_to_update = set()
            for module_identifier in sorted_modules:
                module = installed_by_id.get(module_identifier)
                if module and module.dependencies:
                    deps = module.dependencies if isinstance(module.dependencies, list) else []
                    for dep in deps:
                        if dep not in modules_to_uninstall:
                            all_deps_to_update.add(dep)

            if all_deps_to_update:
                progress.log(f"Updating {len(all_deps_to_update)} dependencies to restore original state")
                Module = get_model("Module")
                dep_modules = []
                for dep_id in all_deps_to_update:
                    dep_module = await Module.filter(identifier=dep_id, state="Installed").first()
                    if dep_module:
                        dep_modules.append(dep_module)

                if dep_modules:
                    await Module.update_modules(dep_modules, skip_implicit_install=True, skip_module_list_update=True)

            progress.finish("All modules uninstalled successfully")

        finally:
            # Release the module-op gate after the txn settles (commit or rollback).
            if newly_acquired:
                _defer_module_op_release(db_name)

    async def _cleanup_module_records(self, env, progress=None):
        """
        Clean up views, menus, actions, and security records owned by this module.
        This is extracted for reuse by both immediate_uninstall and batch uninstall.
        """
        # Get model classes from env to ensure we use composed models with all extensions
        Group = get_model("Group")
        ModelAccess = get_model("ModelAccess")
        RecordRule = get_model("RecordRule")

        # Delete only records OWNED by this module (module field = this module's name). The
        # security types are removed below, by what the module's security files declare.
        # Crons are among these so they stop firing after uninstall, and web blocks so a
        # template extension stops patching another module's page; user-made ones (no owning
        # module) are untouched.
        for class_name in _MANAGED_TYPES:
            if class_name in ("Group", "ModelAccess", "RecordRule"):
                continue
            owned = get_model(class_name).filter(module=self.name)
            count = await owned.count()
            if progress and count:
                progress.log_detail(f"Removing {count} {class_name} records")
            await owned.delete()

        # Remove groups and security records OWNED by this module
        fs_path = os.path.join(self.path, "security")
        if os.path.isdir(fs_path):
            config_files = [f for f in os.listdir(fs_path) if f.endswith((".json", ".yaml", ".yml"))]
            for file_name in config_files:
                file_path = os.path.join(fs_path, file_name)
                try:
                    with open(file_path, "r") as config_file:
                        if file_path.endswith((".yaml", ".yml")):
                            data = yaml.safe_load(config_file)
                        else:
                            data = json.load(config_file)
                        if isinstance(data, list):
                            for entry in data:
                                if isinstance(entry, dict) and "identifier" in entry:
                                    data_type = entry.get("data_type", "Group")
                                    identifier = entry["identifier"]

                                    # Get the model class for this data type
                                    model_class = None
                                    if data_type == "Group":
                                        model_class = Group
                                    elif data_type == "ModelAccess":
                                        model_class = ModelAccess
                                    elif data_type == "RecordRule":
                                        model_class = RecordRule

                                    if model_class:
                                        try:
                                            existing = (
                                                await model_class.filter(identifier=identifier)
                                                .include_archived()
                                                .first()
                                            )
                                            if existing:
                                                if hasattr(existing, "module"):
                                                    if existing.module == self.name:
                                                        await (
                                                            model_class.filter(identifier=identifier)
                                                            .include_archived()
                                                            .delete()
                                                        )
                                                else:
                                                    await (
                                                        model_class.filter(identifier=identifier)
                                                        .include_archived()
                                                        .delete()
                                                    )
                                        except Exception as e:
                                            logger.warning(
                                                f"Could not check ownership for {data_type} {identifier}: {e}"
                                            )
                                else:
                                    raise ValueError(
                                        f"Security file: {file_name} contains an entry without 'identifier': {entry}"
                                    )
                        else:
                            raise ValueError(f"Security file: {file_name} does not contain a list of entries.")
                except json.JSONDecodeError as e:
                    logger.error(f"Error decoding JSON in file {file_name}: {e}")
                except Exception as e:
                    logger.error(f"Error processing file {file_name}: {e}")

    async def _compute_module_schema_to_drop(self):
        """Snapshot, from the DB metadata, the physical schema this module owns — its own
        models' tables, the columns it added (via ``__inherit__``) to OTHER modules' tables, and
        every foreign key that points INTO an owned table. Must run BEFORE the uninstall
        migration strips attribution / deletes removed models' registry rows.

        Returns ``(owned_tables, contributed_columns, inbound_fks)``:
          * ``owned_tables``    — this module's own model tables (dropped wholesale).
          * ``contributed_columns`` — ``(table, column)`` this module added to OTHER modules'
            tables (attribution via ``field.module``): its scalar and explicit relation fields.
          * ``inbound_fks``     — ``(referring_table, fk_column)`` for every FK from a NON-owned
            table into an owned one, read from the PHYSICAL fk graph (catches an auto-materialized
            reverse M2O that carries no ``field`` attribution). The whole-table-vs-column decision
            for these is deferred to drop time — see ``_drop_module_schema``.
        """
        conn = env_ctx.get().conn
        ident = self.identifier

        owned_rows = await conn.fetch(
            "SELECT table_name FROM modelregistry "
            "WHERE module = $1 AND COALESCE(is_transient, false) = false AND table_name IS NOT NULL",
            ident,
        )
        owned_tables = {r["table_name"] for r in owned_rows}

        # Columns this module contributed to tables it does NOT own. Skip its own tables (the
        # whole table goes) and non-columnar fields (OneToMany/ManyToMany hold no column here).
        col_rows = await conn.fetch(
            """
            SELECT mr.table_name AS table_name, f.name AS field_name, f.type AS field_type
            FROM field f
            JOIN modelregistry mr ON f.model_id = mr.id
            WHERE f.module = $1
              AND mr.module IS DISTINCT FROM $1
              AND COALESCE(f.store, true) = true
              AND f.type NOT IN ('OneToMany', 'ManyToMany')
              AND mr.table_name IS NOT NULL
              AND COALESCE(mr.is_transient, false) = false
            """,
            ident,
        )
        contributed_columns = []
        for r in col_rows:
            if r["table_name"] in owned_tables:
                continue
            is_fk = r["field_type"] in ("ManyToOne", "OneToOne")
            column = f"{r['field_name']}_id" if is_fk else r["field_name"]
            contributed_columns.append((r["table_name"], column))

        # Every FK pointing INTO an owned table, from a table this module does NOT own — read
        # from the physical graph so it catches an auto-materialized reverse M2O (declared only as
        # the OneToMany side on our model, so it has no attributed `field` row). Whether each
        # referring table is dropped WHOLE (an orphaned junction whose model is gone) or just has
        # its FK column stripped (a table that survives — e.g. a custom through table another
        # module still declares, carrying other modules' fields) is decided at drop time from
        # post-migration registry survival, not here.
        inbound_fks = []
        if owned_tables:
            fk_rows = await conn.fetch(
                """
                SELECT c.conrelid::regclass::text AS table_name, a.attname AS column_name
                FROM pg_constraint c
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                WHERE c.contype = 'f' AND c.confrelid = ANY($1::regclass[])
                """,
                list(owned_tables),
            )
            for r in fk_rows:
                tbl = (r["table_name"] or "").split(".")[-1].strip('"')
                if tbl and tbl not in owned_tables:
                    inbound_fks.append((tbl, r["column_name"]))

        return owned_tables, contributed_columns, inbound_fks

    async def _drop_module_schema(self, owned_tables, contributed_columns, inbound_fks=()):
        """Drop the schema captured by ``_compute_module_schema_to_drop``, inside the caller's
        atomic uninstall transaction. MUST run AFTER the migration, which has by now deleted the
        registry rows of every removed model — that deletion is the survival oracle used below.

        For each table with an inbound FK into an owned table, the whole-table-vs-column choice is
        decided HERE by post-migration registry survival:
          * the referring table is GONE from the registry  → it's an orphaned derived table (e.g.
            an auto-generated followers junction whose model was removed) → DROP it whole; while
          * the referring table SURVIVES (still declared by an installed module — a plain table
            with a reverse M2O we added, OR a custom through table another module owns and that
            may carry other modules' fields) → strip only the FK column, keeping the table and
            everyone else's data.
        Owned tables use the same plain-DROP-then-CASCADE rule as the sanctioned ``delete_model``
        ledger path: CASCADE only when every remaining referrer is itself being dropped here, so a
        genuinely surviving dependency fails loud instead of silently losing a constraint.
        """
        import asyncpg

        from fullfinity.engine.db import invalidate_statement_cache, quote_identifier

        conn = env_ctx.get().conn
        # Only a real transaction can hold a SAVEPOINT. Uninstall reaches here in autocommit
        # (perform_migration manages its own transaction and returns without one), so guard the
        # savepoint on the connection's actual state: in a transaction we roll back just the
        # failed DROP to a savepoint; in autocommit each statement is independent, so a failed
        # DROP can't poison anything and no savepoint is needed.
        in_txn = conn.is_in_transaction()

        # Judge every referenced table by post-migration registry survival. Cover both the
        # inbound-FK referrers AND the tables we contributed columns to — a contributed column may
        # sit on a table with no FK into ours (a plain scalar field), so it wouldn't appear among
        # the inbound FKs.
        candidate_tables = ({t for t, _ in inbound_fks} | {t for t, _ in contributed_columns}) - owned_tables
        survivors = set()
        if candidate_tables:
            rows = await conn.fetch(
                "SELECT DISTINCT table_name FROM modelregistry WHERE table_name = ANY($1::text[])",
                list(candidate_tables),
            )
            survivors = {r["table_name"] for r in rows}
        # Only an inbound-FK referrer can be an orphaned junction to drop whole; a removed
        # contributed-column table is another batch module's own table, dropped via its owned set.
        orphan_tables = ({t for t, _ in inbound_fks} - owned_tables) - survivors

        # Column drops: our attributed contributions + inbound FK columns, but ONLY on tables that
        # SURVIVE. A table that's owned or an orphan junction is dropped whole below, so never
        # ALTER it (it's about to disappear, and it may already be gone).
        column_drops = set()
        for tbl, col in list(contributed_columns) + list(inbound_fks):
            if tbl in survivors:
                column_drops.add((tbl, col))
        for table, column in column_drops:
            await conn.execute(
                f"ALTER TABLE {quote_identifier(table)} DROP COLUMN IF EXISTS {quote_identifier(column)}"
            )

        # Drop orphaned junctions before the owned tables they point at, so the owned-table DROP
        # no longer sees them as blocking referrers. A junction has no dependents of its own.
        for table in orphan_tables:
            await conn.execute(f"DROP TABLE IF EXISTS {quote_identifier(table)}")

        for table in owned_tables:
            table_sql = quote_identifier(table)
            if in_txn:
                await conn.execute("SAVEPOINT uninstall_drop")
            try:
                await conn.execute(f"DROP TABLE IF EXISTS {table_sql}")
                if in_txn:
                    await conn.execute("RELEASE SAVEPOINT uninstall_drop")
            except asyncpg.exceptions.DependentObjectsStillExistError:
                if in_txn:
                    await conn.execute("ROLLBACK TO SAVEPOINT uninstall_drop")
                    await conn.execute("RELEASE SAVEPOINT uninstall_drop")
                rows = await conn.fetch(
                    "SELECT DISTINCT conrelid::regclass::text AS t FROM pg_constraint "
                    "WHERE contype = 'f' AND confrelid = to_regclass($1)",
                    table,
                )
                referrers = {(r["t"] or "").split(".")[-1].strip('"') for r in rows}
                referrers.discard("")
                if referrers and referrers.issubset(owned_tables):
                    await conn.execute(f"DROP TABLE IF EXISTS {table_sql} CASCADE")
                else:
                    raise

        if owned_tables or column_drops or orphan_tables:
            # These DROPs ran straight on `conn`, so shed the prepared-statement plans they
            # invalidated before the rest of the uninstall queries those tables again.
            await invalidate_statement_cache(conn)
            logger.info(
                f"Uninstall {self.identifier}: dropped {len(owned_tables)} owned table(s), "
                f"{len(orphan_tables)} orphaned junction(s), and "
                f"{len(column_drops)} contributed column(s)"
            )

    async def immediate_uninstall(self, skip_dependents=False, skip_dep_update_for=None, progress=None):
        """
        Uninstall this module.

        When called directly (not from uninstall_modules), delegates to uninstall_modules
        for batch optimization of dependents.

        Args:
            skip_dependents: If True, skip uninstalling modules that depend on this one
            skip_dep_update_for: Set of module identifiers that are also being uninstalled.
                                  Dependencies in this set won't be updated since they're
                                  about to be uninstalled anyway. If None and skip_dependents
                                  is False, this will be auto-calculated from the dependency chain.
            progress: Progress tracker for visual feedback
        """
        # If called directly (not from uninstall_modules), delegate to batch method
        # This ensures dependents are uninstalled efficiently in one batch
        if not skip_dependents:
            Module = get_model("Module")
            # Read the label before the uninstall: dependents come down with it, and the
            # record's own fields are re-read from a registry that has just changed shape.
            name = self.name
            await Module.uninstall_modules([self])
            return app_reload(t("{name} has been removed.", name=name))

        # Called from uninstall_modules with skip_dependents=True - run actual uninstall logic
        # Create a default progress indicator for API calls if none provided
        if progress is None:
            progress = StepProgress([self.identifier], title=f"Uninstalling {self.name}", cli_mode=False)
            progress.start_step(f"Uninstalling {self.identifier}")

        current_env = env_ctx.get()
        env = env_ctx.get()
        db_name = env.db_name

        # Take the module-operation gate BEFORE any state changes, so requests and cron
        # jobs wait for the entire uninstall to complete (see perform_migration).
        from fullfinity.engine import module_op_lock

        newly_acquired = await module_op_lock.acquire(db_name)

        try:
            with elevate():
                if self.state == "Not Installed":
                    raise ValueError(f"Module {self.name} is not installed. Only installed modules can be uninstalled.")

                try:
                    # Note: skip_dependents is always True here (direct calls delegate to batch)
                    # Dependents are handled by uninstall_modules batch method

                    if progress:
                        progress.log("Running pre-uninstall hooks")
                    await self.execute_hooks("pre_uninstall")

                    # Snapshot the physical schema this module brought in BEFORE the migration
                    # strips its attribution from the metadata. Uninstall is an explicit,
                    # intentional removal — unlike a code-change diff (which is additive-only so
                    # a bad diff can't destroy data), so it drops what the module owns rather
                    # than leaking orphaned tables/columns.
                    schema_to_drop = await self._compute_module_schema_to_drop()

                    if progress:
                        progress.log("Migrating database schema")
                    # The module leaves the composition, and its row is marked "Not
                    # Installed" once the schema is synced (nothing is written before it).
                    await self.perform_migration(
                        self.name, progress=progress, module_states={self.identifier: {"state": "Not Installed"}}
                    )

                    # Now drop the module's own tables + the columns it added to other modules'
                    # tables, inside this same atomic uninstall transaction (pre-op snapshot is
                    # the net). The additive-only migration above never drops; this is the
                    # explicit, sanctioned removal.
                    await self._drop_module_schema(*schema_to_drop)

                    if progress:
                        progress.log("Cleaning up views and menus")

                    await self._cleanup_module_records(current_env, progress)

                    # Clear the view cache to remove any cached views that reference fields from this module
                    clear_view_cache()
                    invalidate_all_caches()

                    await self.execute_hooks("post_uninstall")

                    # Clear the installed modules cache so routes become unavailable
                    from fullfinity.engine.module_registry import clear_installed_modules_cache
                    from fullfinity.engine.controller import clear_db_controller_cache

                    clear_installed_modules_cache(db_name)
                    # Clear controller cache so controllers are recomposed without this module's extensions
                    clear_db_controller_cache(db_name)

                    # Rebuild the model cache so models are recomposed without this module's extensions
                    # This is critical for __inherit__ models - without this, the composed model
                    # would still have fields from the uninstalled module
                    # Using clear_cache=True ensures atomic swap - other workers see the complete
                    # old cache until the new one is fully built, then swap atomically
                    await env.build_caches(clear_cache=True)

                    # Bump user registry version (after commit) so other workers rebuild
                    # their permissions cache (security records were deleted with the module)
                    # from committed state, not mid-transaction.
                    await _bump_cache_version(env, user_registry=True)

                    # Update all dependencies to restore their original state
                    # This reverts any extensions this module made to parent records
                    # (e.g., M2M links, field overwrites, etc.)
                    # Skip updating dependencies that are also being uninstalled
                    if self.dependencies:
                        deps = self.dependencies if isinstance(self.dependencies, list) else []
                        # Filter out dependencies that are also being uninstalled
                        if skip_dep_update_for:
                            deps = [d for d in deps if d not in skip_dep_update_for]
                        if deps:
                            logger.info(f"Updating dependencies to restore original state: {deps}")
                            Module = get_model("Module")
                            dep_modules = []
                            for dep_id in deps:
                                dep_module = await Module.filter(identifier=dep_id, state="Installed").first()
                                if dep_module:
                                    dep_modules.append(dep_module)

                            if dep_modules:
                                # Skip implicit module installation during uninstall to prevent
                                # re-installing modules that were just uninstalled
                                await Module.update_modules(dep_modules, skip_implicit_install=True)
                except Exception:
                    # Uninstall failed — DB transaction will rollback automatically, so the
                    # durable version is NOT bumped and peer workers (whose DB view is unchanged)
                    # need no signal. Just rebuild THIS worker's caches to match the rolled-back
                    # DB state, and reset its local version to 0 so its next transaction re-reads
                    # the (unchanged) DB version and reconciles.
                    #
                    # INVALIDATE ONLY — never rebuild here. The failure that lands in this
                    # handler has usually poisoned the transaction (Postgres refuses every
                    # further statement with "current transaction is aborted" until it
                    # settles), and the ambient transaction only rolls back AFTER this handler
                    # returns. A build_caches() call here therefore raised a second exception
                    # that buried the first — the caller saw "current transaction is aborted"
                    # instead of the real cause. Dropping the in-memory caches is pure local
                    # state, always safe, and the middleware's version check rebuilds them from
                    # committed state on the next request. Same shape as the install/update/
                    # batch-uninstall handlers.
                    logger.warning("Module uninstall failed, invalidating environment caches")
                    from fullfinity.engine.middleware import initialized_orms
                    from fullfinity.engine.module_registry import clear_installed_modules_cache
                    from fullfinity.engine.controller import clear_db_controller_cache

                    Env.clear_cache(db_name)
                    Env._model_cache_versions[db_name] = 0
                    Env._user_registry_versions[db_name] = 0
                    initialized_orms.pop(db_name, None)
                    clear_installed_modules_cache(db_name)
                    clear_db_controller_cache(db_name)
                    clear_view_cache()
                    invalidate_all_caches()
                    raise
        finally:
            # Release the module-op gate after the txn settles (commit or rollback).
            if newly_acquired:
                _defer_module_op_release(db_name)

    @staticmethod
    def expand_uninstall_chain(seed_identifiers, installed_modules):
        """Every installed module that comes down when `seed_identifiers` are removed.

        Removing a module removes everything installed that depends on it, transitively —
        that is the consequence the Apps screen has to show BEFORE it happens, and the one
        the uninstall then carries out. Both read this: `_uninstall_modules_impl` for the
        set it tears down, and `ModuleUninstallWizard` for the list it previews. Keeping
        the two on one implementation is the point — a preview computed by a second copy
        of this walk is a preview that can quietly disagree with the removal it describes.

        Returns an ordered ``{identifier: pulled_in_by}`` — seeds map to ``None``, a
        dependent maps to the identifier whose removal dragged it in (so the preview can
        say *why* each row is there). Seeds come first, then dependents in discovery order.

        Pure/synchronous over anything exposing ``identifier`` and ``dependencies``, so the
        rule is unit-testable without a real install.
        """
        chain = {identifier: None for identifier in seed_identifiers}
        added = True
        while added:
            added = False
            for module in installed_modules:
                if module.identifier in chain:
                    continue
                for dep in module.dependencies or []:
                    if dep in chain:
                        chain[module.identifier] = dep
                        added = True
                        break
        return chain

    @staticmethod
    def build_dependency_graph(modules):
        dependency_graph = {}
        for module in modules:
            # dependencies is stored as JSON (list), not a comma-separated string
            dependencies = module.dependencies if module.dependencies else []
            # Ensure it's a list (handle edge cases where it might be stored differently)
            if isinstance(dependencies, str):
                dependencies = [d.strip() for d in dependencies.split(",") if d.strip()]
            # Use identifier as key since dependencies reference identifiers
            dependency_graph[module.identifier] = dependencies
        return dependency_graph

    @staticmethod
    def topological_sort(dependency_graph):
        # Only consider dependencies that are in the graph (being updated)
        in_degree = {u: 0 for u in dependency_graph}
        for u in dependency_graph:
            for v in dependency_graph[u]:
                if v in in_degree:  # Only count if dependency is in the graph
                    in_degree[v] += 1

        queue = [u for u in dependency_graph if in_degree[u] == 0]
        result = []

        while queue:
            u = queue.pop(0)
            result.append(u)
            for v in dependency_graph[u]:
                if v in in_degree:  # Only process if dependency is in the graph
                    in_degree[v] -= 1
                    if in_degree[v] == 0:
                        queue.append(v)

        if len(result) != len(dependency_graph):
            logger.error("Dependency cycle detected")
            raise ValueError("Dependency cycle detected")

        return result


class ModuleCategory(Model):
    _verbose_name = "Module Category"
    name = Char(max_length=50, required=True, translate=True)


