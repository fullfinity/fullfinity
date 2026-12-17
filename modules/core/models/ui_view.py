# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.view_prop_schema import normalize_arch, validate_node_types, validate_properties
from fullfinity.engine.lucide_icons import PORTAL_VIEW_PREFIX, icon_error, icon_is_renderable
from fullfinity.engine import default_widgets
import json
import os
import re
import logging

logger = logging.getLogger(__name__)

# Q-expression validation patterns. The lookups are the compiler's own table — a hand copy
# here had already fallen behind it (`ne`, then `search`), reading the lookup as a field name.
from fullfinity.engine.Q import _LOOKUP_MAPPINGS as _Q_LOOKUPS

_Q_KEY_PATTERN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.]*(?:__[A-Za-z_][A-Za-z0-9_]*)*)\s*=")
_Q_STRING_PATTERN = re.compile(r"(\"(\\.|[^\"])*\"|'(\\.|[^'])*')")
_D_FUNC_PATTERN = re.compile(r"\bD\([^)]*\)")

# Right-side field reference patterns
_BRACKET_REF_PATTERN = re.compile(r"\[([A-Za-z_][A-Za-z0-9_]*(?:__[A-Za-z_][A-Za-z0-9_]*)*)\]")
_PARENT_REF_PATTERN = re.compile(r"\b_parent\.([A-Za-z_][A-Za-z0-9_]*(?:__[A-Za-z_][A-Za-z0-9_]*)*)")
_UNBRACKETED_REF_PATTERN = re.compile(r"=([A-Za-z_][A-Za-z0-9_]*(?:__[A-Za-z_][A-Za-z0-9_]*)+)(?=[)\s&|,]|$)")

# Maximum depth for right-side field references (matches backend serialize depth)
_MAX_FIELD_REF_DEPTH = 2

# Valid aggregate operations (matching api.py _calculate_footer_aggregates)
_VALID_AGGREGATE_OPS = {"sum", "avg", "average", "min", "max", "count"}

# Numeric field types that support sum/avg/min/max aggregation
_NUMERIC_FIELD_TYPES = {"Integer", "BigInt", "Float", "Decimal", "Monetary"}

# Fields always available in forms (don't need to be explicitly in view)
_ALWAYS_AVAILABLE_FIELDS = {
    "id",
    "identifier",
    "display_name",
    "created_date",
    "updated_date",
    "created_by",
    "updated_by",
}

# Widgets that only DISPLAY a value and render no editable input. Putting one of
# these on a required, editable field produces a form whose field can never be
# filled in (silently broken). Such usage is rejected on Form views below.
_DISPLAY_ONLY_WIDGETS = {"Text", "Badge", "Avatar", "Image", "Sparkline", "Url"}

# Widgets that render a scalar string/number and have no notion of a relation. A relation
# column must use a relation-aware widget instead: DataCombo (to-one) / MultiCombo (to-many).
# Both render the record's name read-only in a display List and become an editable picker in
# an editable List. Rejected on List views below.
#
# `Text`/`Url` are here because a relation column is a picker's job, not because they cannot
# draw: the grid renderers collapse a relation to display_name for the TEXT widgets
# (Text/Badge/Url) exactly as a Kanban card does, so `widget: Badge` on a stage is correct
# and stays allowed. What is rejected is an INPUT widget on a relation — a dead cell.
_SCALAR_ONLY_WIDGETS = {"Text", "TextInput", "TextArea", "NumberInput", "Monetary", "Url"}
_RELATIONAL_FIELD_TYPES = {"ManyToOne", "OneToOne", "ManyToMany", "OneToMany"}


# View types rendered by the React field-widget renderer (so a `widget:` value on
# a field must be a real, registered widget). Portal*/Dashboard/Gantt/Calendar/etc.
# are separate renderers with their own widget vocabularies and are not checked here.
_APP_VIEW_TYPES = {"Form", "List", "Kanban"}

# FieldDeck is app-rendered too: its field widgets must be real registered widgets (validated
# against the same _VALID_FIELD_WIDGETS manifest as Form/List/Kanban), and its node types are
# a fixed vocabulary. A typo (`type: metr`, `widget: SignaturPad`) otherwise passes the gate
# and silently renders nothing on a technician's phone — the exact class this catches at load.
_FIELDDECK_NODE_TYPES = {
    "fielddeck", "step", "row", "column", "group", "field",
    "statusbar", "actionButton", "timer", "meter", "list",
    "link", "widget",
}

# Element types whose descendant fields are rendered read-only (the status ribbon),
# so the "editable display widget" rule must not apply inside them. Note: browsePanel
# is a Search-view element, not a Form container — it must not be listed here, or it
# would wrongly exempt required fields dropped into a (non-rendering) form browsePanel.
_DISPLAY_CONTAINER_TYPES = {"statusbar"}

def _load_valid_field_widgets():
    """Load the generated widget manifest. No fallback — an unreadable manifest is fatal.

    The source of truth is the frontend widget registry; `fullfinity-server --rebuild`
    regenerates `_field_widgets.json` (next to this file) from it, so the set can never drift
    from what the renderer actually accepts.

    There used to be a hardcoded "last-known-good" literal here for the missing/unreadable case.
    It demonstrably was not last-known-good: it carried two names (`Gantt`, `FinancialReport`)
    that are not registered widgets at all and that the generated manifest rejects — so the ERROR
    PATH was strictly more permissive than the happy path, on exactly the licensed names. For a
    validation whitelist that is the wrong direction to fail: refusing to load beats loading with
    different rules, because a whitelist that quietly widens is a whitelist that isn't one.
    """
    path = os.path.join(os.path.dirname(__file__), "_field_widgets.json")
    try:
        with open(path) as fh:
            widgets = json.load(fh).get("widgets")
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            t(
                "The field-widget manifest at {path} could not be read ({reason}). It is "
                "generated from the frontend widget registry and is the whitelist every view's "
                "`widget:` is validated against — without it, view validation would run with "
                "different rules than the renderer. Rebuild it with "
                "`./fullfinity-server --rebuild --init-only`.",
                path=path,
                reason=exc,
            )
        ) from exc
    if not widgets:
        raise ConfigurationError(
            t(
                "The field-widget manifest at {path} is empty. Rebuild it with "
                "`./fullfinity-server --rebuild --init-only`.",
                path=path,
            )
        )
    return set(widgets)


_VALID_FIELD_WIDGETS = _load_valid_field_widgets()




def _strip_q_strings(expr: str) -> str:
    """Strip string literals and D() function calls from expression for validation."""
    cleaned = _D_FUNC_PATTERN.sub("", expr)
    return _Q_STRING_PATTERN.sub("", cleaned)


def _extract_q_keys(expr: str) -> list[str]:
    if not isinstance(expr, str):
        return []
    cleaned = _strip_q_strings(expr)
    return _Q_KEY_PATTERN.findall(cleaned)


def _get_relation_depth(field_path: str) -> int:
    """Calculate the relation traversal depth of a field path."""
    parts = field_path.split("__")
    return len(parts) - 1 if len(parts) > 1 else 0


_BOARD_TIME_TYPES = ("Date", "Datetime")


def resource_timeline_errors(arch, model_fields, model_registry) -> list[str]:  # i18n: diagnostic — view-authoring output
    """What a ResourceTimeline arch gets wrong about its model, or nothing."""
    from fullfinity.engine.view_inheritance_validation import _ARCH_CHROME_TYPES

    root = next(
        (node for node in arch if isinstance(node, dict) and node.get("type") not in _ARCH_CHROME_TYPES),
        None,
    )
    if not isinstance(root, dict):
        return []
    roles = {}
    for node in root.get("content") or []:
        if isinstance(node, dict) and node.get("type") == "field" and node.get("display_mode"):
            roles.setdefault(node["display_mode"], []).append(node.get("name"))

    errors = []
    expected = {
        "resource": ("ManyToOne",),
        "start": _BOARD_TIME_TYPES,
        "end": _BOARD_TIME_TYPES,
        "duration": ("Float", "Integer"),
        "color": None,  # any field: a hex Char, or a stage/state coloured per value
    }
    for mode, types in expected.items():
        names = roles.get(mode) or []
        if len(names) > 1:
            errors.append(f"more than one field has display_mode '{mode}' ({', '.join(names)})")
        for name in names:
            field_type = (model_fields.get(name) or {}).get("type")
            if types is None:
                if field_type is None:
                    errors.append(f"'{name}' (display_mode '{mode}') is not a field")
                continue
            if field_type not in types:
                errors.append(
                    f"'{name}' (display_mode '{mode}') is {field_type or 'not a field'}; "
                    f"it must be {' or '.join(types)}"
                )
    for mode in ("resource", "start"):
        if not roles.get(mode):
            errors.append(f"no field has display_mode '{mode}'")
    if roles.get("end") and roles.get("duration"):
        errors.append("give either an 'end' or a 'duration', not both — the duration defines the end")

    scope = root.get("resource_scope")
    if scope:
        resource_name = (roles.get("resource") or [None])[0]
        resource_model = (model_fields.get(resource_name) or {}).get("related_model")
        resource_fields = (model_registry.get(resource_model) or {}).get("fields", {})
        if (model_fields.get(scope) or {}).get("type") != "ManyToOne":
            errors.append(f"resource_scope '{scope}' is not a ManyToOne on the booking model")
        elif (resource_fields.get(scope) or {}).get("related_model") != model_fields[scope].get("related_model"):
            errors.append(f"resource_scope '{scope}' is not a ManyToOne to the same model on {resource_model}")
        bound = {
            node.get("name") for node in root.get("content") or []
            if isinstance(node, dict) and node.get("type") == "field"
        }
        if scope not in bound:
            errors.append(f"resource_scope '{scope}' must also be a field node in content, or the bookings never carry it")
    return errors


def _validate_field_ref_depth(field_path: str, ref_type: str, expr: str, view_identifier: str) -> None:
    """Validate that a right-side field reference doesn't exceed serialization depth."""
    depth = _get_relation_depth(field_path)
    if depth > _MAX_FIELD_REF_DEPTH:
        raise UserError(
            t(
                "UiView {view_identifier} has {ref_type} field reference "
                "'{field_path}' with depth {depth} (max {max_depth}). "
                "Data may not be available at runtime due to serialization depth limits. "
                "Expression: {expr}",
                view_identifier=view_identifier,
                ref_type=ref_type,
                field_path=field_path,
                depth=depth,
                max_depth=_MAX_FIELD_REF_DEPTH,
                expr=expr,
            )
        )


def _validate_field_ref_exists(
    field_path: str, model_fields: dict, model_name: str, current_env, ref_type: str, expr: str, view_identifier: str
) -> None:
    """Validate that a field reference path exists in the model."""
    parts = field_path.split("__")
    current_model = model_name
    current_fields = model_fields

    for idx, part in enumerate(parts):
        field_info = current_fields.get(part)
        if not field_info:
            raise UserError(
                t(
                    "UiView {view_identifier} has {ref_type} field reference "
                    "'{field_path}' with unknown field '{part}' on model {current_model}. "
                    "Expression: {expr}",
                    view_identifier=view_identifier,
                    ref_type=ref_type,
                    field_path=field_path,
                    part=part,
                    current_model=current_model,
                    expr=expr,
                )
            )

        if idx < len(parts) - 1:
            field_type = field_info.get("type")
            if field_type not in ["ManyToOne", "OneToOne", "OneToMany", "ManyToMany"]:
                raise UserError(
                    t(
                        "UiView {view_identifier} has {ref_type} field reference "
                        "'{field_path}' traversing non-relational field '{part}' on model {current_model}. "
                        "Expression: {expr}",
                        view_identifier=view_identifier,
                        ref_type=ref_type,
                        field_path=field_path,
                        part=part,
                        current_model=current_model,
                        expr=expr,
                    )
                )
            related_model = field_info.get("related_model")
            if not related_model:
                raise UserError(
                    t(
                        "UiView {view_identifier} has {ref_type} field reference "
                        "'{field_path}' with missing related model for field '{part}'. "
                        "Expression: {expr}",
                        view_identifier=view_identifier,
                        ref_type=ref_type,
                        field_path=field_path,
                        part=part,
                        expr=expr,
                    )
                )
            registry_entry = current_env.model_registry.get(related_model)
            if not registry_entry:
                raise UserError(
                    t(
                        "UiView {view_identifier} has {ref_type} field reference "
                        "'{field_path}' referencing unknown model '{related_model}'. "
                        "Expression: {expr}",
                        view_identifier=view_identifier,
                        ref_type=ref_type,
                        field_path=field_path,
                        related_model=related_model,
                        expr=expr,
                    )
                )
            current_model = related_model
            current_fields = registry_entry.get("fields", {})


def _validate_q_rhs_against_record(
    expr: str,
    model_name: str,
    model_fields: dict,
    current_env,
    view_identifier: str,
) -> None:
    """Validate the RIGHT-hand side of a picker scope against the record being edited.

    `filter: Q(product__variants=product_variant)` compares a field of the TARGET (left) with
    a value read off the record on screen (right). `_validate_q_expression` checks the left;
    this checks the right, against the model whose form is drawing the picker. Without it a
    typo'd right half is invisible — the query still runs and simply matches nothing, so the
    only symptom is a dropdown that is always empty.

    Literals, runtime globals (`uid`) and `_parent.` paths are not field references on this
    model and are skipped — the shared parser in reference_surfaces decides which is which,
    so the static gate and this save-time check can't drift.
    """
    from fullfinity.engine.reference_surfaces import q_value_field_paths, unfollowable_value_paths

    if not isinstance(expr, str) or "Q(" not in expr:
        return
    for path in q_value_field_paths(expr):
        _validate_field_ref_exists(
            path, model_fields, model_name, current_env, "filter value", expr, view_identifier
        )
    for path in unfollowable_value_paths(expr, model_fields):
        raise ValidationError(  # i18n: diagnostic
            f"View '{view_identifier}': filter {expr} reads '{path}' off the record being "
            f"edited, which the screen holds as an id and a name only — while it is picked or "
            f"changed the picker silently stops filtering. Traverse on the target side instead "
            f"(Q(product__variants=product_variant), not Q(product=product_variant__product))."
        )


def _validate_q_expression(
    expr: str,
    model_name: str,
    model_fields: dict,
    current_env,
    view_identifier: str,
    view_fields: set = None,
    check_view_fields: bool = False,
    require_stored: bool = False,
) -> None:
    """Validate a Q-expression for field existence and valid operators.

    Args:
        expr: The Q-expression string to validate
        model_name: Name of the model being validated
        model_fields: Dict of field definitions for the model
        current_env: Current environment for registry lookups
        view_identifier: Identifier for error messages
        view_fields: Set of fields included in the view (optional)
        check_view_fields: If True, validate that Q-expression fields are in the view
    """
    if not isinstance(expr, str):
        return
    if "Q(" not in expr and "~Q(" not in expr:
        return

    keys = _extract_q_keys(expr)
    if not keys:
        return

    for key in keys:
        parts = key.split("__")
        operator = None
        if parts[-1] in _Q_LOOKUPS:
            operator = parts[-1]
            path_parts = parts[:-1]
        else:
            path_parts = parts

        if not path_parts:
            raise UserError(
                t(
                    "UiView {view_identifier} has invalid Q expression: {expr}",
                    view_identifier=view_identifier,
                    expr=expr,
                )
            )

        if operator is None and len(parts) > 1:
            base_info = model_fields.get(parts[0])
            if base_info and base_info.get("type") not in [
                "ManyToOne",
                "OneToOne",
                "OneToMany",
                "ManyToMany",
            ]:
                raise UserError(
                    t(
                        "UiView {view_identifier} has invalid operator '{operator}' in Q expression: {expr}",
                        view_identifier=view_identifier,
                        operator=parts[-1],
                        expr=expr,
                    )
                )

        # Check if root field is in view (for visible/readonly/required expressions)
        root_field = path_parts[0]
        # Skip validation for _parent. prefixed fields (they reference parent record)
        if root_field.startswith("_parent."):
            # _parent.field references the parent record, skip validation
            # The field after _parent will be validated against the parent model at runtime
            continue
        if check_view_fields and view_fields is not None:
            if root_field not in view_fields and root_field not in _ALWAYS_AVAILABLE_FIELDS:
                raise UserError(
                    t(
                        "UiView {view_identifier} uses field '{root_field}' in Q expression "
                        "but it is not included in the view. Add '{root_field}' to the view "
                        "or the condition may not evaluate correctly. Expression: {expr}",
                        view_identifier=view_identifier,
                        root_field=root_field,
                        expr=expr,
                    )
                )

        current_model = model_name
        current_fields = model_fields
        for idx, part in enumerate(path_parts):
            field_info = current_fields.get(part)
            if not field_info:
                raise UserError(
                    t(
                        "UiView {view_identifier} references unknown field "
                        "{part} on model {current_model} in Q expression: {expr}",
                        view_identifier=view_identifier,
                        part=part,
                        current_model=current_model,
                        expr=expr,
                    )
                )

            # A search filter becomes a WHERE clause, so every field it names needs a
            # column. A `store=False` field (a related_field passthrough, or a calculate
            # that never asked to be stored) has none: the view loads, the list opens, and
            # Postgres raises `UndefinedColumnError` only once a user applies the filter.
            #
            # Opt-in, because it is only true of expressions the DATABASE evaluates. A
            # form's `visible`/`readonly` rule is resolved client-side against the loaded
            # record, where a non-stored field is present and perfectly valid.
            if require_stored and field_info.get("store") is False:
                raise UserError(
                    t(
                        "UiView {view_identifier} filters on '{part}' of model {current_model}, "
                        "which is not stored — it has no database column, so the filter fails at "
                        "query time. Filter on a stored field instead.",
                        view_identifier=view_identifier,
                        part=part,
                        current_model=current_model,
                    )
                )
            if idx < len(path_parts) - 1:
                field_type = field_info.get("type")
                if field_type not in ["ManyToOne", "OneToOne", "OneToMany", "ManyToMany"]:
                    raise UserError(
                        t(
                            "UiView {view_identifier} references non-relational field "
                            "{part} in nested Q expression: {expr}",
                            view_identifier=view_identifier,
                            part=part,
                            expr=expr,
                        )
                    )
                related_model = field_info.get("related_model")
                if not related_model:
                    raise UserError(
                        t(
                            "UiView {view_identifier} missing related model for field {part} in Q expression: {expr}",
                            view_identifier=view_identifier,
                            part=part,
                            expr=expr,
                        )
                    )
                registry_entry = current_env.model_registry.get(related_model)
                if not registry_entry:
                    raise UserError(
                        t(
                            "UiView {view_identifier} references unknown model {related_model} in Q expression: {expr}",
                            view_identifier=view_identifier,
                            related_model=related_model,
                            expr=expr,
                        )
                    )
                current_model = related_model
                current_fields = registry_entry.get("fields", {})

    # A Selection compared with a value it can never hold. A `visible:` rule is judged in the
    # browser and a filter in SQL — either way the wrong value just never matches, so the
    # view is refused here, when it is saved, instead.
    from fullfinity.engine.selection_vocabulary import impossible_in_expression

    def _fields_of(name):
        entry = current_env.model_registry.get(name)
        return entry.get("fields", {}) if entry else None

    for _path, owner, field, bad, known in impossible_in_expression(expr, model_name, _fields_of):
        raise UserError(
            t(
                "UiView {view_identifier} compares {model}.{field} with {values}, which it can "
                "never hold (its values: {choices}). Expression: {expr}",
                view_identifier=view_identifier, model=owner, field=field,
                values=", ".join(repr(v) for v in bad), choices=", ".join(sorted(known)), expr=expr,
            )
        )

    # Validate right-side field references (value substitution patterns)
    cleaned_expr = _strip_q_strings(expr)

    # 1. Validate bracketed field references: [field] or [field__nested]
    for match in _BRACKET_REF_PATTERN.finditer(cleaned_expr):
        field_path = match.group(1)
        if field_path.lower() in ("true", "false", "null", "none"):
            continue
        _validate_field_ref_depth(field_path, "bracket", expr, view_identifier)
        _validate_field_ref_exists(field_path, model_fields, model_name, current_env, "bracket", expr, view_identifier)

    # 2. Validate _parent. field references
    for match in _PARENT_REF_PATTERN.finditer(cleaned_expr):
        field_path = match.group(1)
        _validate_field_ref_depth(field_path, "parent", expr, view_identifier)

    # 3. Validate unbracketed field references: =field__nested
    for match in _UNBRACKETED_REF_PATTERN.finditer(cleaned_expr):
        field_path = match.group(1)
        if field_path.lower() in ("true", "false", "null", "none"):
            continue
        _validate_field_ref_depth(field_path, "unbracketed", expr, view_identifier)


def _validate_sub_line_props(
    properties: dict,
    field_name: str,
    model_fields: dict,
    model_name: str,
    view_identifier: str,
    view_fields: set = None,
) -> None:
    """
    Validate the sub-line props (`under`, `hide_if_same_as`) on a field node.

    Every failure here is otherwise SILENT — the field renders nowhere at all, or never
    suppresses itself and the author sees a duplicated value with nothing to explain it. That
    is exactly the class of mistake the view gate exists to turn into a build failure, so each
    one raises.
    """
    under = properties.get("under")
    hide_if_same_as = properties.get("hide_if_same_as")

    # A field renders in ONE place. Both set is not a layout with two answers, it is an author
    # who meant one of them, and picking silently is how a field ends up somewhere nobody
    # chose.
    if under and properties.get("detail") is True:
        raise UserError(
            t(
                "UiView {view_identifier} field '{field_name}': carries both 'under' and "
                "'detail'. A field renders either under a column or in the row's panel — "
                "choose one.",
                view_identifier=view_identifier,
                field_name=field_name,
            )
        )

    if under:
        # A field cannot render inside its own cell.
        if under == field_name:
            raise UserError(
                t(
                    "UiView {view_identifier} field '{field_name}': 'under' names the field "
                    "itself. Name the column this field should render underneath.",
                    view_identifier=view_identifier,
                    field_name=field_name,
                )
            )

        if under not in model_fields:
            raise UserError(
                t(
                    "UiView {view_identifier} field '{field_name}': 'under' references unknown "
                    "field '{other}' on model {model_name}.",
                    view_identifier=view_identifier,
                    field_name=field_name,
                    other=under,
                    model_name=model_name,
                )
            )

        # The host has to be a column of THIS view — that cell is the only place the sub-line
        # can be drawn. Naming a field the view doesn't show means the field never appears.
        if view_fields is not None and under not in view_fields:
            raise UserError(
                t(
                    "UiView {view_identifier} field '{field_name}': 'under' references "
                    "'{other}', which this view does not include. There is no cell to render "
                    "this field in, so it would never appear.",
                    view_identifier=view_identifier,
                    field_name=field_name,
                    other=under,
                )
            )

    if not hide_if_same_as:
        return

    # Only a sub-line consults it. On a plain column it does nothing at all, so an author who
    # put it there has misunderstood it and should be told, not ignored.
    if not under:
        raise UserError(
            t(
                "UiView {view_identifier} field '{field_name}': 'hide_if_same_as' applies only "
                "to a sub-line field. Add 'under: <column>', or remove it — on a column it has "
                "no effect.",
                view_identifier=view_identifier,
                field_name=field_name,
            )
        )

    # Comparing a field against itself always matches, hiding the field on every row.
    if hide_if_same_as == field_name:
        raise UserError(
            t(
                "UiView {view_identifier} field '{field_name}': 'hide_if_same_as' names the field "
                "itself, which would hide it on every row. Name the field whose value it would "
                "duplicate.",
                view_identifier=view_identifier,
                field_name=field_name,
            )
        )

    # A typo'd name reads as `undefined` on the row, so the comparison never matches and the
    # prop quietly does nothing.
    if hide_if_same_as not in model_fields:
        raise UserError(
            t(
                "UiView {view_identifier} field '{field_name}': 'hide_if_same_as' references "
                "unknown field '{other}' on model {model_name}.",
                view_identifier=view_identifier,
                field_name=field_name,
                other=hide_if_same_as,
                model_name=model_name,
            )
        )

    # Existing on the model is not enough: the value has to be ON THE ROW to be compared
    # against, and a row carries the view's fields. A field absent from the view is fetched
    # for nothing and compares against undefined — silent no-op again.
    if view_fields is not None and hide_if_same_as not in view_fields:
        raise UserError(
            t(
                "UiView {view_identifier} field '{field_name}': 'hide_if_same_as' references "
                "'{other}', which this view does not include. Add it to the view (a hidden field "
                "is fine) so its value is available to compare against.",
                view_identifier=view_identifier,
                field_name=field_name,
                other=hide_if_same_as,
            )
        )


def _validate_aggregate(
    agg_config: dict,
    model_fields: dict,
    model_name: str,
    view_identifier: str,
    view_fields: set = None,
    context: str = "aggregate",
) -> None:
    """
    Validate an aggregate configuration.

    Args:
        agg_config: Dict with 'field' and 'type' keys (or just 'type' for column aggregates)
        model_fields: Dict of model field definitions
        model_name: Name of the model
        view_identifier: View identifier for error messages
        view_fields: Set of field names in the view (for column aggregate validation)
        context: Description of where the aggregate is used (for error messages)
    """
    if not isinstance(agg_config, dict):
        return

    agg_type = agg_config.get("type")
    field_name = agg_config.get("field")

    # Validate aggregate operation type
    if agg_type:
        agg_type_lower = agg_type.lower() if isinstance(agg_type, str) else ""
        if agg_type_lower not in _VALID_AGGREGATE_OPS:
            raise UserError(
                t(
                    "UiView {view_identifier} {context} has invalid aggregate type "
                    "'{agg_type}'. Valid types: {valid_types}",
                    view_identifier=view_identifier,
                    context=context,
                    agg_type=agg_type,
                    valid_types=", ".join(sorted(_VALID_AGGREGATE_OPS)),
                )
            )

        # For group_aggregates/header_aggregate, field is required
        if field_name:
            # Validate field exists in model
            field_info = model_fields.get(field_name)
            if not field_info:
                raise UserError(
                    t(
                        "UiView {view_identifier} {context} references unknown field '{field_name}' on model {model_name}",
                        view_identifier=view_identifier,
                        context=context,
                        field_name=field_name,
                        model_name=model_name,
                    )
                )

            # For numeric aggregates (sum, avg, min, max), validate field is numeric
            if agg_type_lower in {"sum", "avg", "average", "min", "max"}:
                field_type = field_info.get("type")
                if field_type not in _NUMERIC_FIELD_TYPES:
                    raise UserError(
                        t(
                            "UiView {view_identifier} {context} uses '{agg_type}' on field "
                            "'{field_name}' which has type '{field_type}'. "
                            "Only numeric fields ({numeric_types}) "
                            "support {agg_type} aggregation.",
                            view_identifier=view_identifier,
                            context=context,
                            agg_type=agg_type,
                            field_name=field_name,
                            field_type=field_type,
                            numeric_types=", ".join(sorted(_NUMERIC_FIELD_TYPES)),
                        )
                    )


def _validate_column_aggregate(
    agg_type: str,
    field_name: str,
    model_fields: dict,
    model_name: str,
    view_identifier: str,
) -> None:
    """
    Validate a column-level aggregate property.

    Args:
        agg_type: The aggregate type (sum, avg, min, max, count)
        field_name: The field this aggregate is on
        model_fields: Dict of model field definitions
        model_name: Name of the model
        view_identifier: View identifier for error messages
    """
    if not agg_type or not isinstance(agg_type, str):
        return

    agg_type_lower = agg_type.lower()
    if agg_type_lower not in _VALID_AGGREGATE_OPS:
        raise UserError(
            t(
                "UiView {view_identifier} field '{field_name}' has invalid aggregate type "
                "'{agg_type}'. Valid types: {valid_types}",
                view_identifier=view_identifier,
                field_name=field_name,
                agg_type=agg_type,
                valid_types=", ".join(sorted(_VALID_AGGREGATE_OPS)),
            )
        )

    # For numeric aggregates, validate the field is numeric
    if agg_type_lower in {"sum", "avg", "average", "min", "max"}:
        field_info = model_fields.get(field_name)
        if field_info:
            field_type = field_info.get("type")
            if field_type not in _NUMERIC_FIELD_TYPES:
                raise UserError(
                    t(
                        "UiView {view_identifier} field '{field_name}' uses aggregate '{agg_type}' "
                        "but has type '{field_type}'. Only numeric fields "
                        "({numeric_types}) support {agg_type} aggregation.",
                        view_identifier=view_identifier,
                        field_name=field_name,
                        agg_type=agg_type,
                        field_type=field_type,
                        numeric_types=", ".join(sorted(_NUMERIC_FIELD_TYPES)),
                    )
                )


class UiView(Model):
    _verbose_name = "View"
    # LOWEST priority wins — that is the convention every resolution in the tree documents
    # (a quick-create/secondary form declares a HIGHER number precisely so it loses), and
    # this default is what makes an unordered `.first()` agree with it. It used to read
    # `priority DESC`, which meant the model's own default order said the opposite of the
    # rule: `/api/load_view`, asked for a model's Form with no identifier, returned the
    # form with the biggest number. Contact has two — `contact_form_view` (default 1) and
    # the narrow `addresses_form_view` (10, raised to lose) — so every relation combo's
    # "Create & Edit" opened the address form, silently, and the resolved arch was then
    # cached under `model:Contact:type:Form` for the whole database.
    #
    # Resolution sites that spell the order out (`get_action`) are unaffected; this is for
    # every query that does not, so the answer cannot differ by call site again.
    _order_by = ["priority ASC", "id ASC"]

    name = Char(max_length=255, required=True)
    model = Char(max_length=255)
    module = Char(max_length=255)
    priority = Integer(default=1)
    type = Selection(
        # All view types live here in core — the single source of truth. A view type is a
        # rendering contract owned by the frontend (the compiled ViewRenderer or the portal
        # renderer), so modules never add their own via _selection_add. Bespoke, one-off
        # screens are Client actions (client_action:), not view types.
        choices=[
            "Tree", "Kanban", "Form", "List", "Calendar", "Chart", "Pivot", "Search",
            "Wizard", "Gantt", "Designer", "Dashboard", "TimelineHeatmap", "OrgChart",
            "TimeGrid", "Map", "FieldDeck", "DocumentBrowser", "PortalList", "PortalDetail",
            "ResourceTimeline",
        ],
        max_length=60,
    )
    inherited_view = ManyToOne("UiView", related_name="child_views", on_delete="SET NULL")
    groups = ManyToMany("Group", related_name="views", through="FkViewGroup")
    arch = JSON(description="Architecture")
    display_mode = Selection(
        choices=["Drawer", "Modal"],
        max_length=16,
        description="Display As",
        hint="How a Wizard view is presented. Left empty the framework decides: a multi-step "
             "wizard is a modal, a single-step one a drawer, and any wizard opening on top of "
             "another overlay is promoted to a modal. Set this only when that reads wrong.",
    )

    properties = JSON(description="View Properties", default={})

    async def create(cls, records):
        """Override create to validate view definition."""
        # Canonicalize authored `confirm` props BEFORE the write, so the stored arch is
        # what every consumer reads (backend composition, the portal renderer, Builder).
        for record in records:
            if record.get("arch") is not None:
                record["arch"] = normalize_arch(record["arch"], location=record.get("identifier") or "")

        # Create instances first so we can validate them
        result = await super().create(records)

        # Validate each created view
        for instance in result:
            await instance._validate_view()

        # Invalidate view cache so all workers refresh
        from fullfinity.engine.ormcache import view_cache

        view_cache.invalidate()

        # ...and tell the browsers: they hold composed action payloads keyed by this version
        # and reuse them with no request while it is unchanged. A Builder edit that skipped
        # this would leave every open session on the pre-edit screen, reload or not.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()

        return result

    async def update(cls, records, **vals):
        """Override update to validate view definition."""
        if vals.get("arch") is not None:
            vals["arch"] = normalize_arch(vals["arch"])

        result = await super().update(records, **vals)

        # Validate updated views if arch or model changed
        if "arch" in vals or "model" in vals:
            for record in records:
                await record._validate_view()

        # Invalidate view cache so all workers refresh
        from fullfinity.engine.ormcache import view_cache

        view_cache.invalidate()

        # ...and tell the browsers: they hold composed action payloads keyed by this version
        # and reuse them with no request while it is unchanged. A Builder edit that skipped
        # this would leave every open session on the pre-edit screen, reload or not.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()

        return result

    async def delete(cls, records):
        """Override delete to invalidate caches."""
        result = await super().delete(records)

        from fullfinity.engine.ormcache import view_cache

        view_cache.invalidate()

        # ...and tell the browsers: they hold composed action payloads keyed by this version
        # and reuse them with no request while it is unchanged. A Builder edit that skipped
        # this would leave every open session on the pre-edit screen, reload or not.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()

        return result

    async def check_as_the_view_gate_would(self):
        """Hold a view authored in the Builder to the rules `check --only views` holds a
        shipped view to. The Builder's save paths call this after writing the view (and roll
        back on the error it raises).

        That gate reads YAML, so a view that exists only in the database never met it: a
        `widget:` restating the default, a second hero button, a second Setup panel, a Form
        tied with another for the model's default all saved cleanly. Not run from
        create/update themselves: a view written by code (an install, a test fixture probing
        one rule) is that code's own business. For an inheriting view only what THIS view
        introduces is reported: the composed arch is judged with and without it, so a
        problem already in the shipped view never blocks an unrelated customization.
        """
        from fullfinity.engine.action_builder import is_builder_overlay, resolve_inheritance
        from fullfinity.engine.view_gate import saved_view_findings

        if self.module not in (None, "", "custom") and not is_builder_overlay(self):
            return
        env = env_ctx.get()

        # The root decides what this renders as (type, model).
        root = self
        seen = set()
        while True:
            await root.fetch_related("inherited_view")
            if not root.inherited_view or root.id in seen:
                break
            seen.add(root.id)
            root = root.inherited_view
        view_type, model = root.type, root.model
        fields = (env.model_registry.get(model) or {}).get("fields", {})
        settings_fields = (env.model_registry.get("Configuration") or {}).get("fields")
        common = dict(
            fields=fields,
            settings_fields=settings_fields,
            is_settings_form=model == "Configuration",
            known_models=env.model_registry,
        )

        if root.id == self.id:
            findings = saved_view_findings(self.arch, view_type, **common)
        else:
            after = (await resolve_inheritance(root, use_cache=False)).arch
            # Without this view only — every other child (incl. ones sorted after it) stays,
            # so another view's problem is never reported as this one's.
            before = (await resolve_inheritance(root, use_cache=False, skip_view=self)).arch
            already = set(saved_view_findings([], view_type, composed_arch=before, **common))
            findings = [
                f for f in saved_view_findings(self.arch, view_type, composed_arch=after, **common)
                if f not in already
            ]

        # Two Forms tied at a model's lowest priority: which one opens a record is whichever
        # the database returns first (the views gate's rule for shipped forms).
        if view_type == "Form" and root.id == self.id:
            tied = await get_model("UiView").filter(
                model=model, type="Form", inherited_view=None, priority=self.priority, id__neq=self.id
            ).first()
            lower = await get_model("UiView").filter(
                model=model, type="Form", inherited_view=None, priority__lt=self.priority
            ).first()
            if tied and not lower:
                findings.append(  # i18n: diagnostic — the views gate's own wording, for the view author
                    f"ties with '{tied.identifier}' as the model's default form (both priority "
                    f"{self.priority}) — give the alternative form a higher priority"
                )

        if findings:
            raise UserError(  # i18n: diagnostic — authoring output, aimed at the view author
                f"UiView {self.identifier}: " + "; ".join(findings)
            )

    async def _validate_view(self):
        """Validate the view's arch structure, field references, and Q-expressions."""
        current_env = env_ctx.get()
        identifier = self.identifier if hasattr(self, "identifier") else f"id={self.id}"
        model_name = self.model
        view_type = self.type
        arch = self.arch

        if not model_name:
            raise UserError(t("UiView {identifier} missing model", identifier=identifier))

        registry_entry = current_env.model_registry.get(model_name)
        if not registry_entry:
            raise UserError(
                t(
                    "UiView {identifier} model {model_name} not found in registry",
                    identifier=identifier,
                    model_name=model_name,
                )
            )

        model_fields = registry_entry.get("fields", {})

        if arch is None:
            raise UserError(t("UiView {identifier} missing arch", identifier=identifier))
        if not isinstance(arch, (list, dict)):
            raise UserError(t("UiView {identifier} arch must be a list or dict", identifier=identifier))

        # R1/R2: non-model-bound targetable nodes (tabs/accordions/fieldsets/papers/buttons)
        # must carry a stable, unique `anchor` — the view/template analog of the schema gate.
        # (Cross-view anchor uniqueness is enforced over the composed arch by `check --only views`.)
        from fullfinity.engine.view_inheritance_validation import validate_view_structure

        # `view_type` matters: FieldDeck resolves several keys (`visible`, `label`, `color`,
        # `variant`) off the node itself, so P1 must not fire inside one.
        structure_violations = validate_view_structure(arch, view_type=view_type)
        if structure_violations:
            raise UserError(
                t(
                    "UiView {identifier} structure errors:\n  - {details}",
                    identifier=identifier,
                    details="\n  - ".join(structure_violations),
                )
            )

        # An actionButton must sit at the ARCH ROOT — the action bar is collected from the
        # top-level nodes and nothing descends, so a nested button renders nowhere at all. Same
        # dual-enforcement stance as the other view rules: `check --only views` catches it in our
        # pipeline, this catches a view saved at runtime or shipped by a third-party module that
        # never runs the build gate.
        from fullfinity.engine.view_inheritance_validation import check_action_buttons_at_root

        button_violations = check_action_buttons_at_root(arch, view_type)
        if button_violations:
            raise UserError(
                t(
                    "UiView {identifier} action-button placement errors:\n  - {details}",
                    identifier=identifier,
                    details="\n  - ".join(button_violations),
                )
            )

        # A data view's arch is chrome plus EXACTLY ONE container node — the precondition the
        # renderers rely on to resolve their container (they can no longer take arch[0], since a
        # contributed root-level button legitimately sits ahead of it). Two containers make the
        # choice arbitrary and zero leaves nothing to draw; both fail silently on screen.
        from fullfinity.engine.view_inheritance_validation import check_single_arch_container

        container_violations = check_single_arch_container(arch, view_type)
        if container_violations:
            raise UserError(
                t(
                    "UiView {identifier} arch container errors:\n  - {details}",
                    identifier=identifier,
                    details="\n  - ".join(container_violations),
                )
            )

        # S1/S3 (local): a Configuration settings panel must be homogeneous (fields XOR links),
        # and any link panel must carry an anchor for add-ons to target. The cross-module "one
        # 'Setup' panel per tab, last" rule (S2) is enforced on the composed arch by check --only views.
        from fullfinity.engine.settings_layout_validation import validate_settings_panels_local

        # The model's fields let F2 see a toggle that names no widget (a Boolean is a Switch).
        settings_violations = validate_settings_panels_local(arch, model_fields)
        if settings_violations:
            raise UserError(
                t(
                    "UiView {identifier} settings-layout errors:\n  - {details}",
                    identifier=identifier,
                    details="\n  - ".join(settings_violations),
                )
            )

        # Read allowed types from the Selection field's actual choices (supports _selection_add from modules)
        type_field = self.__class__._fields.get("type") if hasattr(self.__class__, "_fields") else None
        allowed_types = set(type_field.choices) if type_field and hasattr(type_field, "choices") else set()
        if view_type and allowed_types and view_type not in allowed_types:
            raise UserError(
                t("UiView {identifier} has unsupported type {view_type}", identifier=identifier, view_type=view_type)
            )

        # A List view's arch is a single root node carrying the grid's options (editable,
        # reorderable, sectionAndNote, card, …) with the columns nested under `content`.
        # Fields written straight at the top level produce no columns, and the renderer
        # then dies on an undefined column array — a minified React crash that says
        # nothing about the real mistake. Reject it here instead, where the view is named.
        # Inheritance patches are exempt: their arch is a dict of `operations`.
        if view_type == "List" and isinstance(arch, list) and arch:
            # The container is "the one top-level node that isn't chrome", NOT `arch[0]`.
            # A top-level button is the container's SIBLING, so indexing 0 rejects a list
            # whose button happens to be written first — and, worse, rejects any inheriting
            # view that contributes one with `position: first`, which is the only form a
            # root-level contribution takes. Same resolution the renderers use
            # (viewArchRoot) and the same chrome set the single-container gate uses, so all
            # three agree on which node is the grid.
            from fullfinity.engine.view_inheritance_validation import _ARCH_CHROME_TYPES

            root = next(
                (
                    node
                    for node in arch
                    if isinstance(node, dict) and node.get("type") not in _ARCH_CHROME_TYPES
                ),
                None,
            )
            if not (isinstance(root, dict) and "content" in root):
                raise UserError(
                    t(
                        "UiView {identifier}: a List view's columns must be nested under "
                        "`content` on a single root node, not written at the top level of "
                        "`arch`. Wrap them:\n"
                        "  arch:\n"
                        "  - editable: false      # plus reorderable / sectionAndNote / card as needed\n"
                        "    content:\n"
                        "    - type: field\n"
                        "      name: <your_field>",
                        identifier=identifier,
                    )
                )

        # A board the user shapes by hand has to be able to REMEMBER the shape. `drag_fields`
        # naming a ManyToOne whose model carries a `sequence` is a pipeline — ordered lanes a
        # card is moved between and placed within. The board writes the lane on drop and the
        # position through the resequence endpoint, but only into a `sequence` field on the
        # card's model; without one the drop lands, the next read sorts the lane by creation
        # order, and the card the user just placed slides somewhere else. Nothing raises: the
        # gesture completes, the toast says "updated". Four shipped pipelines did this for as
        # long as they existed. A lane model with no order of its own (a category, a parent
        # contact) is a grid, not a pipeline, and its cards need no position.
        if view_type == "Kanban" and isinstance(arch, list):
            self._validate_drag_lanes_have_a_position(identifier, arch, model_name, model_fields, current_env)
            # `column_limit` names fields of the LANE model; a misspelt one draws no limit
            # and no warning, with nothing raised anywhere — so it is refused here.
            self._validate_column_limit(identifier, arch, model_fields, current_env)
            # `order_by` replaces the model's order for this board. A key naming no stored
            # field would only fail when someone opened the board; on a pipeline it would
            # override the `sequence` a drop is kept in, and every placed card would slide
            # back with nothing raised — so both are refused here.
            self._validate_board_order(identifier, arch, model_name, model_fields, current_env)

        # A chart widget's target line can be read from a setting (`targetSetting`). A name
        # that is not a setting would only fail when someone opened the dashboard — so it
        # is refused here, which every module install and upgrade and `check --only views`
        # pass through.
        if view_type == "Dashboard":
            from fullfinity.engine.view_prop_schema import chart_target_settings

            setting_fields = (current_env.model_registry.get("Configuration") or {}).get("fields", {})
            unknown = sorted(
                {props["targetSetting"] for props in chart_target_settings(arch)}
                - set(setting_fields)
            )
            if unknown:
                raise UserError(
                    t(
                        "UiView {identifier}: targetSetting names {names}, which is not a setting "
                        "(a field on Configuration from this module or one it depends on).",
                        identifier=identifier,
                        names=", ".join(unknown),
                    )
                )

        # A resource board places each record by its fields' TYPES, and a wrong one draws
        # without complaint: a `resource` that is not a ManyToOne puts every bar on the
        # Unassigned row, a `duration` that is not a number of hours gives every bar one
        # hour, a `resource_scope` the resource model lacks empties every row.
        if view_type == "ResourceTimeline" and isinstance(arch, list):
            violations = resource_timeline_errors(arch, model_fields, current_env.model_registry)
            if violations:
                raise UserError(
                    t(
                        "UiView {identifier} board errors:\n  - {details}",
                        identifier=identifier,
                        details="\n  - ".join(violations),
                    )
                )

        # A line grid's `catalog:` names a product field, a quantity, a price and a card view,
        # and the client cannot tell a typo in any of them from an absence — the Catalog button
        # vanishes, or every card renders without its price or its body. Same `catalog_errors`
        # as `check --only views`, against the live registry.
        if view_type == "List":
            await self._validate_list_catalog(identifier, arch, model_name, current_env)
        # …and from the CARD's side: a card (or a view inheriting it) saved AFTER the catalogs
        # that use it — a module extending the product card once sales is installed — is
        # checked against those catalogs' lines now, since their own check has already run.
        await self._validate_card_line_fields(identifier, arch)

        # Validate inheritance operations if this is a child view
        await self._validate_inheritance_operations(identifier, arch)

        # Collect all field names defined in the view
        view_fields = self._collect_view_fields(arch)

        # For inherited views, also collect fields from parent view chain
        await self.fetch_related("inherited_view")
        if self.inherited_view:
            parent_fields = await self._collect_parent_view_fields(self.inherited_view)
            view_fields = view_fields.union(parent_fields)

        # Every node's `type` must be one the renderers know. A renderer ignores a type it
        # does not recognise — no error at load, at composition, or in the console — so an
        # invented or misspelled one is a blank space nobody sees until they open the page.
        # Checked before the field/Q walk so the message names the real problem.
        validate_node_types(arch, identifier=identifier, view_type=self.type or "")

        # Walk the arch tree and validate
        await self._walk_and_validate(arch, model_name, model_fields, current_env, identifier, view_fields=view_fields)

    async def _validate_card_line_fields(self, identifier, arch):
        """The card's side of the catalog rule — see the call site."""
        from fullfinity.engine.list_catalog_validation import (
            card_line_refs,
            catalog_errors,
            list_arch_root,
            list_field_names,
        )

        refs = card_line_refs(arch)
        if not refs:
            return
        UiView = get_model("UiView")
        # The card this view contributes to: itself, or the root of what it inherits.
        root_identifier = self.identifier
        await self.fetch_related("inherited_view")
        parent, seen = self.inherited_view, set()
        while parent is not None and parent.id not in seen:
            seen.add(parent.id)
            root_identifier = parent.identifier
            await parent.fetch_related("inherited_view")
            parent = parent.inherited_view

        env = env_ctx.get()
        for list_view in await UiView.filter(type="List", inherited_view__isnull=True).all():
            root = list_arch_root(list_view.arch)
            catalog = (root or {}).get("catalog")
            if not isinstance(catalog, dict) or catalog.get("view") != root_identifier:
                continue
            line_fields = (env.model_registry.get(list_view.model) or {}).get("fields", {})
            errors = [
                error
                for error in catalog_errors(
                    catalog,
                    list_view.model,
                    list_field_names(root),
                    lambda model, name: (
                        ((line_fields.get(name) or {}).get("type"), (line_fields.get(name) or {}).get("related_model"))
                        if model == list_view.model
                        else (None, None)
                    ),
                    lambda _identifier: ("Kanban", None),
                    card_line_fields=refs,
                )
                if "source: line" in error
            ]
            if errors:
                raise UserError(
                    t(
                        "UiView {identifier}: {details}",
                        identifier=identifier,
                        details="\n  - ".join(errors),
                    )
                )

    async def _validate_list_catalog(self, identifier, arch, model_name, env):
        """See the call site: every key of a List's `catalog:` must resolve."""
        from fullfinity.engine.list_catalog_validation import (
            card_line_refs,
            catalog_errors,
            list_arch_root,
            list_field_names,
        )

        root = list_arch_root(arch)
        if not root or "catalog" not in root:
            return
        catalog = root["catalog"]

        def field_lookup(model, name):
            info = ((env.model_registry.get(model) or {}).get("fields") or {}).get(name)
            if not info:
                return (None, None)
            return (info.get("type"), info.get("related_model"))

        # Every view the declaration names (the card Kanban, the optional Search view).
        named = [
            catalog.get(key)
            for key in ("view", "search")
            if isinstance(catalog, dict) and isinstance(catalog.get(key), str) and catalog.get(key)
        ]
        found = {
            v.identifier: (v.type, v.model)
            for v in (await get_model("UiView").filter(identifier__in=named).all() if named else [])
        }

        def view_lookup(identifier_):
            return found.get(identifier_)

        # The line values the card shows — from the card view and every view inheriting it.
        card_refs = set()
        card_id = catalog.get("view") if isinstance(catalog, dict) else None
        if isinstance(card_id, str) and card_id:
            UiView = get_model("UiView")
            frontier = list(await UiView.filter(identifier=card_id).all())
            seen = set()
            while frontier:
                view = frontier.pop()
                if view.id in seen:
                    continue
                seen.add(view.id)
                card_refs |= card_line_refs(view.arch)
                frontier.extend(await UiView.filter(inherited_view=view.id).all())

        errors = catalog_errors(
            catalog, model_name, list_field_names(root), field_lookup, view_lookup,
            card_line_fields=card_refs,
        )
        if errors:
            raise UserError(
                t(
                    "UiView {identifier}: {details}",
                    identifier=identifier,
                    details="\n  - ".join(errors),
                )
            )

    def _validate_drag_lanes_have_a_position(self, identifier, arch, model_name, model_fields, env):
        """See the call site: a drag lane over an ORDERED lane model needs `sequence` on the cards."""
        root = next(
            (node for node in arch if isinstance(node, dict) and node.get("drag_fields")),
            None,
        )
        if root is None or "sequence" in model_fields:
            return
        for field_name in root.get("drag_fields") or []:
            field_info = model_fields.get(field_name) or {}
            lane_model = field_info.get("related_model")
            if field_info.get("type") != "ManyToOne" or not lane_model:
                continue
            lane_fields = (env.model_registry.get(lane_model) or {}).get("fields", {})
            if "sequence" not in lane_fields:
                continue
            raise UserError(
                t(
                    "UiView {identifier}: `drag_fields` lets a card be dragged between "
                    "{field_name} lanes, and {lane_model} orders those lanes — this is a "
                    "pipeline, and a card dropped into a lane has to stay where it was put. "
                    "{model_name} has no `sequence` field to keep that position in, so every "
                    "drop silently slides back to creation order on the next read. Declare "
                    "`sequence = Integer(default=0, ...)` on {model_name} and lead its "
                    "`_order_by` with it.",
                    identifier=identifier,
                    field_name=field_name,
                    lane_model=lane_model,
                    model_name=model_name,
                )
            )

    def _validate_board_order(self, identifier, arch, model_name, model_fields, env):
        """A Kanban's `order_by: ["field ASC", ...]` names stored fields of the card model,
        and is not declared on a pipeline (whose lanes are ordered by the drop position)."""
        root = next(
            (node for node in arch if isinstance(node, dict) and "order_by" in node),
            None,
        )
        if root is None:
            return
        keys = root["order_by"]
        problems = []  # i18n: diagnostic — view-authoring errors, for the developer
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            problems.append('`order_by` is a list of sort keys, e.g. ["scheduled_start ASC", "id ASC"]')
        else:
            for key in keys:
                parts = key.split()
                if len(parts) not in (1, 2) or (len(parts) == 2 and parts[1].upper() not in ("ASC", "DESC")):
                    problems.append(f"`order_by: {key}` is not `<field>` or `<field> ASC|DESC`")
                    continue
                info = model_fields.get(parts[0])
                if info is None:
                    problems.append(f"`order_by: {key}` names no field of {model_name}")
                elif info.get("store") is False:
                    problems.append(
                        f"`order_by: {key}` names a field {model_name} does not store, which "
                        f"the database cannot sort by"
                    )
            for field_name in root.get("drag_fields") or []:
                lane_model = (model_fields.get(field_name) or {}).get("related_model")
                lane_fields = (env.model_registry.get(lane_model) or {}).get("fields", {}) if lane_model else {}
                if (model_fields.get(field_name) or {}).get("type") == "ManyToOne" and "sequence" in lane_fields:
                    problems.append(
                        f"`order_by` on a pipeline (cards dragged between ordered `{field_name}` "
                        f"lanes) would replace the `sequence` a dropped card is kept in, so every "
                        f"placed card slides back on the next read — order a pipeline by the "
                        f"model's `_order_by`, led by `sequence`"
                    )
                    break
        if problems:
            raise UserError(
                t(
                    "UiView {identifier}: {details}",
                    identifier=identifier,
                    details="; ".join(problems),
                )
            )

    def _validate_column_limit(self, identifier, arch, model_fields, env):
        """A Kanban's `column_limit: {limit, count}` must name two number fields of the model
        its cards are dragged between (the lane model of its first `drag_fields` entry)."""
        root = next(
            (node for node in arch if isinstance(node, dict) and node.get("column_limit")),
            None,
        )
        if root is None:
            return
        spec = root["column_limit"]
        drag_fields = root.get("drag_fields") or []
        lane_model = (model_fields.get(drag_fields[0]) or {}).get("related_model") if drag_fields else None
        problems = []  # i18n: diagnostic — view-authoring errors, for the developer
        if not isinstance(spec, dict) or set(spec) != {"limit", "count"}:
            problems.append("`column_limit` takes exactly two keys, `limit` and `count`")
        elif not lane_model:
            problems.append(
                "`column_limit` reads its fields off the lane model, so the view needs a "
                "`drag_fields` ManyToOne naming one"
            )
        else:
            lane_fields = (env.model_registry.get(lane_model) or {}).get("fields", {})
            for key in ("limit", "count"):
                info = lane_fields.get(spec[key]) or {}
                if info.get("type") != "Integer":
                    problems.append(
                        f"`column_limit.{key}: {spec[key]}` is not an Integer field of {lane_model}"
                    )
        if problems:
            raise UserError(
                t(
                    "UiView {identifier}: {details}",
                    identifier=identifier,
                    details="; ".join(problems),
                )
            )

    async def _validate_inheritance_operations(self, identifier: str, arch):
        """Validate that inheritance operation targets exist in the parent view."""
        # Check if this view inherits from another and has operations
        await self.fetch_related("inherited_view")
        if not self.inherited_view:
            return

        # Check if arch contains operations
        if not isinstance(arch, dict) or "operations" not in arch:
            return

        operations = arch.get("operations", [])
        if not operations:
            return

        parent_view = self.inherited_view

        # Resolve the parent view's effective arch (the fully composed arch
        # that this view's operations will be applied against).
        # If the parent is itself an inherited view, we must walk up to the root
        # and apply each intermediate view's operations to build the effective arch.
        import copy
        from fullfinity.engine.action_builder import (
            resolve_inheritance,
            apply_operation,
            parse_target,
            LIST_COMMAND_PROPS,
            is_list_command,
        )

        # Collect inheritance chain from parent up to root
        chain = []
        current = parent_view
        while current:
            chain.append(current)
            await current.fetch_related("inherited_view")
            current = current.inherited_view

        # chain = [parent, grandparent, ..., root]
        # root is the last element (has no inherited_view, contains real arch)
        root = chain[-1]

        if len(chain) == 1:
            # Parent IS the root. Compose the surface THIS view patches = root + the siblings
            # that apply before it, EXCLUDING this view itself (and later siblings). Passing
            # `until_view=self` avoids the self-inclusion that would otherwise double-count a
            # node this view adds (e.g. an ambiguous {type: actionButton} the view itself grows).
            #
            # resolve_inheritance returns a detached twin and leaves `root` untouched, so
            # composition can no longer accumulate across sibling validations. (It previously
            # published by assigning root.arch, which needed a snapshot + restore here — and
            # leaked on any raised exception, giving configuration_form_view N duplicate tabs.)
            resolved_parent = await resolve_inheritance(root, use_cache=False, until_view=self)
            parent_arch = copy.deepcopy(resolved_parent.arch)
        else:
            # Parent is an inherited view - build effective arch from root + chain
            parent_arch = copy.deepcopy(root.arch) if root.arch else []

            # Apply operations from each view in the chain (root's child → parent)
            for view in reversed(chain[:-1]):
                if isinstance(view.arch, dict) and "operations" in view.arch:
                    for op in view.arch["operations"]:
                        target = parse_target(op["target"])
                        try:
                            apply_operation(parent_arch, op["action"], target, op)
                        except Exception:
                            pass

        # R3/R4: every operation must target a stable handle (anchor / model-bound name),
        # never a mutable display string (title/method) or a position, and must resolve to
        # exactly one node in the parent surface. Validate + apply each op incrementally so an
        # op may legitimately target an element an EARLIER op in this same view introduced
        # (chained adds). This mirrors runtime resolve_inheritance and the check --only views gate
        # exactly — parent_arch is the before-self surface (root + preceding siblings).
        from fullfinity.engine.view_inheritance_validation import validate_inheritance_ops

        surface = copy.deepcopy(parent_arch)
        target_violations = []
        for i, operation in enumerate(operations):
            target_violations += validate_inheritance_ops(surface, [operation], index_offset=i)
            try:
                apply_operation(surface, operation.get("action"), parse_target(operation.get("target")), operation)
            except Exception:
                pass
        if target_violations:
            raise UserError(
                t(
                    "UiView {identifier} inheritance errors against parent '{parent_identifier}':\n  - {details}",
                    identifier=identifier,
                    parent_identifier=parent_view.identifier,
                    details="\n  - ".join(target_violations),
                )
            )

        # `surface` is now this view's contribution composed onto the parent, which is the only
        # place a button's final depth is visible: an op targeting a field resolves cleanly and
        # lands the button inside that field's column, where no renderer looks for one.
        from fullfinity.engine.view_inheritance_validation import check_action_buttons_at_root

        placement_violations = check_action_buttons_at_root(surface, self.type)
        if placement_violations:
            raise UserError(
                t(
                    "UiView {identifier} action-button placement errors:\n  - {details}",
                    identifier=identifier,
                    details="\n  - ".join(placement_violations),
                )
            )

        # Same composed surface, the container rule: a contributed root-level node may be
        # chrome, never a second container.
        from fullfinity.engine.view_inheritance_validation import check_single_arch_container

        container_violations = check_single_arch_container(surface, self.type)
        if container_violations:
            raise UserError(
                t(
                    "UiView {identifier} arch container errors:\n  - {details}",
                    identifier=identifier,
                    details="\n  - ".join(container_violations),
                )
            )

        # Per-operation action + value-structure checks (shape of the payload being injected).
        for i, operation in enumerate(operations):
            action = operation.get("action")
            if not action:
                raise UserError(t("UiView {identifier} operation[{i}] missing 'action'", identifier=identifier, i=i))

            # Validate 'value' for add/replace/modify actions
            if action in ("add", "replace", "modify"):
                value = operation.get("value")
                if value is None:
                    raise UserError(
                        t(
                            "UiView {identifier} operation[{i}] with action '{action}' missing 'value'",
                            identifier=identifier,
                            i=i,
                            action=action,
                        )
                    )
                if isinstance(value, list):
                    raise UserError(
                        t(
                            "UiView {identifier} operation[{i}] 'value' must be an object, not an array. "
                            "To add multiple elements, use separate operations for each element.",
                            identifier=identifier,
                            i=i,
                        )
                    )
                if action in ("add", "replace") and isinstance(value, dict) and "type" not in value:
                    raise UserError(
                        t(
                            "UiView {identifier} operation[{i}] 'value' missing required 'type' field",
                            identifier=identifier,
                            i=i,
                        )
                    )

                # List commands ([["add", [...]]] / [["remove", [...]]]) splice a collection property
                # instead of assigning it. Composition tolerates a malformed op by skipping it,
                # so catch the mistakes loudly HERE — at authoring/save — where the author sees
                # them. Checked at the node level and inside `properties`, the two places a
                # renderer reads these from.
                if action == "modify" and isinstance(value, dict):
                    scopes = [value]
                    if isinstance(value.get("properties"), dict):
                        scopes.append(value["properties"])
                    for scope in scopes:
                        for key, val in scope.items():
                            if not is_list_command(val):
                                continue
                            if key not in LIST_COMMAND_PROPS:
                                raise UserError(
                                    t(
                                        "UiView {identifier} operation[{i}]: list commands are not "
                                        "supported for '{key}'. Supported properties: {supported}. "
                                        "Structural content is composed with add/remove/replace instead.",
                                        identifier=identifier,
                                        i=i,
                                        key=key,
                                        supported=", ".join(sorted(LIST_COMMAND_PROPS)),
                                    )
                                )
                            for verb, payload in val:
                                if not isinstance(payload, list):
                                    raise UserError(
                                        t(
                                            "UiView {identifier} operation[{i}]: list command "
                                            "'{verb}' on '{key}' expects a list payload.",
                                            identifier=identifier,
                                            i=i,
                                            verb=verb,
                                            key=key,
                                        )
                                    )

    def _collect_view_fields(self, node, fields=None):
        """Collect all field names defined in the view."""
        if fields is None:
            fields = set()

        if isinstance(node, dict):
            # Recognize field, statusbar, linkButton, and other elements that bind to a model field
            node_type = node.get("type")
            if node_type in ("field", "statusbar", "linkButton"):
                field_name = node.get("name")
                if field_name:
                    fields.add(field_name)
            # Portal list `totals` bind to model fields by name but aren't field
            # nodes — collect them so they're serialized (incl. computed ones).
            totals = node.get("totals")
            if isinstance(totals, list):
                for total in totals:
                    if isinstance(total, dict) and total.get("name"):
                        fields.add(total["name"])
            for value in node.values():
                self._collect_view_fields(value, fields)
        elif isinstance(node, list):
            for item in node:
                self._collect_view_fields(item, fields)

        return fields

    async def _collect_parent_view_fields(self, parent_view):
        """Collect fields from the parent view chain (traversing up the inheritance chain)."""
        fields = set()

        # Collect fields from this parent's arch
        if parent_view.arch:
            fields = self._collect_view_fields(parent_view.arch)

        # Recursively collect fields from grandparent if exists
        await parent_view.fetch_related("inherited_view")
        if parent_view.inherited_view:
            grandparent_fields = await self._collect_parent_view_fields(parent_view.inherited_view)
            fields = fields.union(grandparent_fields)

        return fields

    async def _walk_and_validate(
        self, node, model_name, model_fields, current_env, identifier, parent_field_name=None, view_fields=None,
        in_display_container=False, in_card=False,
    ):
        """Recursively walk the arch tree and validate field references and Q-expressions."""
        if isinstance(node, dict):
            current_field_name = parent_field_name
            # An inheritance operation's `value` is a FRAGMENT merged onto the targeted node,
            # so it inherits that node's field binding. A `modify` carrying only
            # `{properties: {filter: ...}}` has no `name` of its own, and a relation's
            # `filter` is a Q-expression over the RELATED model — so without the target's field the
            # picker's Q was validated against this view's own model and a valid contribution
            # was rejected ("unknown field track_inventory on model Bom"). Seed it from the
            # target; a fragment that names its own field still overrides this below.
            operation_target = node.get("target")
            if node.get("action") and isinstance(operation_target, dict) and operation_target.get("field"):
                current_field_name = operation_target["field"]
            # Once inside a browse panel / status ribbon, descendant fields render
            # read-only, so the "editable display widget" rule no longer applies.
            in_display = in_display_container or node.get("type") in _DISPLAY_CONTAINER_TYPES

            # Validate arch root level aggregates (group_aggregates, header_aggregate)
            # These appear at the top level of arch (e.g., arch[0].group_aggregates)
            group_aggregates = node.get("group_aggregates")
            if group_aggregates and isinstance(group_aggregates, list):
                for idx, agg in enumerate(group_aggregates):
                    _validate_aggregate(
                        agg,
                        model_fields,
                        model_name,
                        identifier,
                        view_fields=view_fields,
                        context=f"group_aggregates[{idx}]",
                    )

            header_aggregate = node.get("header_aggregate")
            if header_aggregate and isinstance(header_aggregate, dict):
                _validate_aggregate(
                    header_aggregate,
                    model_fields,
                    model_name,
                    identifier,
                    view_fields=view_fields,
                    context="header_aggregate",
                )

            # Validate stats banner cards
            stats_config = node.get("stats")
            if stats_config and isinstance(stats_config, list):
                for idx, stat in enumerate(stats_config):
                    if not isinstance(stat, dict):
                        continue
                    stat_props = stat.get("properties", {})
                    widget = stat_props.get("widget", "stat")
                    stat_field = stat.get("name")

                    # Validate date_field for widgets that need it
                    if widget in ("trend", "aging", "heatmap"):
                        date_field = stat_props.get("date_field")
                        if date_field and date_field not in model_fields:
                            raise UserError(
                                t(
                                    "UiView {identifier}: stats[{idx}] date_field "
                                    "'{date_field}' not found on model {model_name}",
                                    identifier=identifier,
                                    idx=idx,
                                    date_field=date_field,  # i18n: not-a-date — a field name
                                    model_name=model_name,
                                )
                            )

                    # Validate aggregate + field for trend/stat widgets
                    if widget in ("stat", "trend"):
                        stat_agg = stat_props.get("aggregate", "count" if widget == "stat" else "sum")
                        _validate_aggregate(
                            {"field": stat_field, "type": stat_agg} if stat_field else {"type": stat_agg},
                            model_fields,
                            model_name,
                            identifier,
                            view_fields=view_fields,
                            context=f"stats[{idx}]",
                        )

                    # Validate monetary field for aging widget
                    if widget == "aging" and stat_field:
                        if stat_field not in model_fields:
                            raise UserError(
                                t(
                                    "UiView {identifier}: stats[{idx}] field "
                                    "'{stat_field}' not found on model {model_name}",
                                    identifier=identifier,
                                    idx=idx,
                                    stat_field=stat_field,
                                    model_name=model_name,
                                )
                            )

                    # Validate filter Q-expressions
                    stat_filter = stat_props.get("filter")
                    if isinstance(stat_filter, str):
                        _validate_q_expression(
                            stat_filter,
                            model_name,
                            model_fields,
                            current_env,
                            identifier,
                            view_fields=None,
                            check_view_fields=False,
                        )

                    # Progress widget uses the standard 'filter' prop (validated above)

            # Validate field nodes. The name may be a relation path (e.g.
            # `course__subtitle`); validate each segment through the relation chain,
            # the same resolver used for Q-expression field references.
            if node.get("type") == "field":
                field_name = node.get("name")
                if not field_name:
                    raise UserError(t("UiView {identifier} has field without name", identifier=identifier))
                from fullfinity.engine.list_catalog_validation import CARD_LINE_SOURCE

                source = (node.get("properties") or {}).get("source")
                if source is not None:
                    # Which record the field is read from. Only a catalog card has a second
                    # one — the LINE it would create — so `line` is the only value, on a
                    # Kanban. The catalog rule checks the field against the line of every
                    # catalog that uses this card (UiView._validate_list_catalog, check
                    # --only views); it is not a field of this model.
                    if source != CARD_LINE_SOURCE or self.type != "Kanban":
                        raise UserError(
                            t(
                                "UiView {identifier}: field '{field_name}' has source '{source}' — "
                                "the only source is 'line', on a catalog card (a Kanban), where it "
                                "reads the field from the line the card would create.",
                                identifier=identifier,
                                field_name=field_name,
                                source=source,
                            )
                        )
                    if "__" in str(field_name) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(field_name)):
                        raise UserError(
                            t(
                                "UiView {identifier}: field '{field_name}' reads the line — name "
                                "one field of the line, not a path.",
                                identifier=identifier,
                                field_name=field_name,
                            )
                        )
                else:
                    _validate_field_ref_exists(
                        field_name, model_fields, model_name, current_env, "field", field_name, identifier
                    )
                current_field_name = field_name

                # A List/Kanban column whose type has no read-only cell widget (a File, a
                # OneToMany, JSON — see engine/default_widgets.LIST_DISPLAY) renders empty
                # unless it names one. That's an authoring mistake, so fail loudly (the
                # author picks a widget, e.g. `Image` for a File).
                if self.type in ("List", "Kanban"):
                    field_meta = model_fields.get(field_name) or {}
                    field_type = field_meta.get("type")
                    has_widget = bool((node.get("properties") or {}).get("widget"))
                    # Only a field the model HAS: a `source: line` card field names a field
                    # of some other model, and an unknown name is reported elsewhere.
                    if field_type and not has_widget and default_widgets.list_widget(field_meta, editable=False) is None:
                        raise UserError(
                            t(
                                "UiView {identifier}: {view_type} column '{field_name}' is a "
                                "{field_type}, which has no flat cell/card representation. Declare an "
                                "explicit widget (e.g. `Image` for a File) — without one the column "
                                "renders empty.",
                                identifier=identifier,
                                view_type=self.type,
                                field_name=field_name,
                                field_type=field_type,
                            )
                        )

                # A Form that DISPLAYS a Monetary field must also include that field's
                # currency source, or the amount renders as a bare number with no currency
                # symbol (the currency object is only in the form payload when its field is
                # laid out — the totals/subtotal smell). This is the IMPLICIT analog of the
                # explicit `currencyField` check below: here the currency_field is declared
                # on the model, not repeated as a view prop. Form-only — List columns and
                # embedded line views resolve currency by other means (per-row prefetch /
                # runtime injection). Nested/`__` currency paths (e.g. company__currency)
                # only need their ROOT relation in the view.
                if self.type == "Form":
                    _mfinfo = model_fields.get(field_name) or {}
                    if _mfinfo.get("type") == "Monetary":
                        _props = node.get("properties") or {}
                        _mcf = (
                            _props.get("currencyField")
                            or _props.get("currency_field")
                            or _mfinfo.get("currency_field")
                        )
                        if _mcf:
                            _mroot = _mcf.split("__")[0]
                            if view_fields is not None and _mroot not in view_fields:
                                raise UserError(
                                    t(
                                        "UiView {identifier} shows Monetary field '{field_name}' but "
                                        "its currency field '{root}' is not included in the view — the "
                                        "amount will render with no currency symbol. Add a (hidden) "
                                        "'{root}' field to the view.",
                                        identifier=identifier,
                                        field_name=field_name,
                                        root=_mroot,
                                    )
                                )

            # Validate field-bound non-`field` elements (linkButton / statusbar).
            # Each renders a value read from a model field named by `name`; if that name is
            # not a real field it is silently dropped from the fetch (with_fields keeps only
            # known fields) and the element renders blank — a stat button with no count, a
            # statusbar with no state. Fail loudly at save + check-views time instead. A
            # navigation-only linkButton (keyed on its `method`) legitimately omits `name`.
            if node.get("type") in ("linkButton", "statusbar"):
                bound_field = node.get("name")
                if bound_field and bound_field not in model_fields:
                    raise UserError(
                        t(
                            "UiView {identifier}: {node_type} references unknown field "
                            "{field_name} on model {model_name}. Bind it to a real field on "
                            "the model, or for a navigation-only linkButton omit 'name' and "
                            "use 'method'.",
                            identifier=identifier,
                            node_type=node.get("type"),
                            field_name=bound_field,
                            model_name=model_name,
                        )
                    )

            # FieldDeck uses a fixed node-type vocabulary — reject a typo'd/unsupported node
            # type before it silently renders nothing on the kiosk.
            if self.type == "FieldDeck":
                node_type = node.get("type")
                if node_type and node_type not in _FIELDDECK_NODE_TYPES:
                    raise UserError(
                        t(
                            "UiView {identifier}: unsupported FieldDeck node type '{node_type}'. "
                            "Allowed node types: {allowed}.",
                            identifier=identifier,
                            node_type=node_type,
                            allowed=", ".join(sorted(_FIELDDECK_NODE_TYPES)),
                        )
                    )

            # Every tab carries an icon. A bare tab renders perfectly well, so an omission
            # is invisible while authoring and only surfaces as a nav that reads
            # inconsistently beside every other app — which is exactly how most tabs ended
            # up bare. Tabs exist only on app-rendered views, so no view-type guard is
            # needed. (A top-level `icon` is rejected separately — it never renders.)
            if node.get("type") == "tab" and not (node.get("properties") or {}).get("icon"):
                raise UserError(
                    t(
                        "UiView {identifier}: tab '{tab}' has no icon. Add one under "
                        "'properties' (properties.icon: <lucide name>) — every tab carries "
                        "an icon so app navigation reads consistently.",
                        identifier=identifier,
                        tab=node.get("anchor") or node.get("title") or node.get("name") or "?",
                    )
                )

            # An icon name lucide doesn't ship renders a fallback glyph — indistinguishable
            # from a correct one until it is on screen, which is how the handful of typo'd
            # names survived review. Portal views are excluded: they are server-rendered
            # against a different icon set (`bi-*`, Bootstrap Icons).
            if not (self.type or "").startswith(PORTAL_VIEW_PREFIX):
                _icon = (node.get("properties") or {}).get("icon")
                if _icon and not icon_is_renderable(_icon):
                    raise UserError(
                        t(
                            "UiView {identifier}: {reason}",
                            identifier=identifier,
                            reason=icon_error(_icon),
                        )
                    )

            # Validate properties
            properties = node.get("properties")
            if isinstance(properties, dict):
                # Validate prop names and types against schema
                validate_properties(
                    props=properties,
                    element_type=node.get("type", "unknown"),
                    field_name=current_field_name or node.get("name", ""),
                    file_path=identifier,  # Use view identifier as location
                    log_warnings=True,
                )

                # Detail-strip props reference another field by name; a bad reference is a
                # silent no-op at render time, so it fails the gate instead.
                if node.get("type") == "field" and node.get("name"):
                    _validate_sub_line_props(
                        properties,
                        node.get("name"),
                        model_fields,
                        model_name,
                        identifier,
                        view_fields=view_fields,
                    )

                # Field widgets on app-rendered views must be real, registered widgets —
                # a typo'd name (e.g. `Select` instead of `SelectCombo`) is silently
                # ignored and the field falls back to its type default (wrong control).
                if (self.type in _APP_VIEW_TYPES or self.type == "FieldDeck") and node.get("type") in ("field", "widget"):
                    widget = properties.get("widget")
                    if widget and widget not in _VALID_FIELD_WIDGETS:
                        raise UserError(
                            t(
                                "UiView {identifier}: field '{field_name}' uses unknown widget "
                                "'{widget}'. Use a registered widget (see app/src/components/ui/fields) "
                                "or fix the typo.",
                                identifier=identifier,
                                field_name=field_name,
                                widget=widget,
                            )
                        )

                # A relational field on a List column must use a relation-aware widget.
                # A cell receives the whole related record; the grid renderers collapse it to
                # display_name for the TEXT widgets (Text/Badge/Url), so those render the name,
                # but an INPUT widget bound to a relation is a dead cell — it has no picker, so
                # an editable List offers a text box that cannot resolve a record and drops the
                # edit on save. A List's mobile `card:` block is exempt (Kanban grammar).
                if self.type == "List" and node.get("type") == "field" and not in_card:
                    widget = properties.get("widget")
                    field_type = (model_fields.get(field_name) or {}).get("type")
                    if widget in _SCALAR_ONLY_WIDGETS and field_type in _RELATIONAL_FIELD_TYPES:
                        to_many = field_type in ("ManyToMany", "OneToMany")
                        suggested = "MultiCombo" if to_many else "DataCombo"
                        raise UserError(
                            t(  # i18n: diagnostic — names the view, field and widget for
                                # whoever authored the YAML, not for an end user.
                                "UiView {identifier}: List column '{field_name}' is a {field_type} "
                                "relation but uses the scalar input widget '{widget}', which offers no "
                                "way to pick a record — in an editable List the cell is a text box that "
                                "cannot resolve one, and the edit is dropped on save. Use "
                                "'{suggested}' instead — it shows the record name read-only in a "
                                "display List and becomes an editable picker in an editable List.",
                                identifier=identifier,
                                field_name=field_name,
                                field_type=field_type,
                                widget=widget,
                                suggested=suggested,
                            )
                        )

                # A required, editable field must use an input widget, not a
                # display-only one (e.g. `widget: Text` on a required `name` renders
                # a dead field that can never be filled). Only enforced on Forms;
                # List/Kanban legitimately use display widgets, and fields inside a
                # browse panel / status ribbon are read-only display too.
                if self.type == "Form" and node.get("type") == "field" and not in_display_container:
                    widget = properties.get("widget")
                    if widget in _DISPLAY_ONLY_WIDGETS:
                        finfo = model_fields.get(field_name) or {}
                        always_readonly = (
                            properties.get("readonly") is True
                            or finfo.get("readonly")
                            or finfo.get("calculate")
                        )
                        if finfo.get("required") and not always_readonly:
                            raise UserError(
                                t(
                                    "UiView {identifier}: field '{field_name}' is required and editable "
                                    "but uses display-only widget '{widget}'. Use an input widget "
                                    "(e.g. TextInput, SelectCombo, DataCombo) or mark the field readonly.",
                                    identifier=identifier,
                                    field_name=field_name,
                                    widget=widget,
                                )
                            )

                # Validate Q-expressions in properties (visible, readonly, required, primary)
                # These need the referenced fields to be in the view for runtime evaluation
                for prop_name in ["visible", "readonly", "required", "primary"]:
                    prop_value = properties.get(prop_name)
                    if isinstance(prop_value, str):
                        _validate_q_expression(
                            prop_value,
                            model_name,
                            model_fields,
                            current_env,
                            identifier,
                            view_fields=view_fields,
                            check_view_fields=True,
                        )

                # Validate filter expression
                filter_expr = properties.get("filter")
                filter_model_name = model_name
                filter_model_fields = model_fields

                # Check if properties has its own model (e.g., dashboard widgets)
                props_model = properties.get("model")
                if props_model:
                    registry_entry = current_env.model_registry.get(props_model)
                    if registry_entry:
                        filter_model_name = props_model
                        filter_model_fields = registry_entry.get("fields", {})
                elif current_field_name:
                    field_info = model_fields.get(current_field_name)
                    if field_info and field_info.get("type") in [
                        "ManyToOne",
                        "OneToOne",
                        "OneToMany",
                        "ManyToMany",
                    ]:
                        related_model = field_info.get("related_model")
                        if related_model:
                            registry_entry = current_env.model_registry.get(related_model)
                            if registry_entry:
                                filter_model_name = related_model
                                filter_model_fields = registry_entry.get("fields", {})

                _validate_q_expression(filter_expr, filter_model_name, filter_model_fields, current_env, identifier)

                # A picker scope is the one Q-expression whose two sides resolve against
                # different models: the left against the TARGET (checked above), the right
                # against the record being EDITED. Validating only the left let a typo'd
                # right half ship as a dropdown that is silently always empty.
                if isinstance(filter_expr, str) and filter_model_name != model_name:
                    _validate_q_rhs_against_record(
                        filter_expr, model_name, model_fields, current_env, identifier
                    )

                # `delete` on an embedded list may be a per-row Q-expression ("which rows
                # may be removed"). Like `filter`, it is evaluated against the CHILD row, so
                # it validates against the related model — not the model this view is on.
                delete_expr = properties.get("delete")
                if isinstance(delete_expr, str):
                    _validate_q_expression(
                        delete_expr, filter_model_name, filter_model_fields, current_env, identifier
                    )

                # Validate column-level aggregate property
                aggregate_type = properties.get("aggregate")
                if aggregate_type and current_field_name:
                    _validate_column_aggregate(aggregate_type, current_field_name, model_fields, model_name, identifier)

                # Validate currencyField references a valid field and is included in view
                # `currency_field` is the snake-case alias used by the Monetary widget —
                # same meaning as currencyField, a field on this model (supports `__`).
                _snake_currency = properties.get("currency_field")
                if _snake_currency:
                    _validate_field_ref_exists(
                        _snake_currency, model_fields, model_name, current_env,
                        "currency_field", _snake_currency, identifier,
                    )

                # Supports nested paths like "company__currency"
                currency_field = properties.get("currencyField")
                if currency_field:
                    # Validate the field path exists (handles both simple and nested paths)
                    _validate_field_ref_exists(
                        currency_field,
                        model_fields,
                        model_name,
                        current_env,
                        "currencyField",
                        currency_field,
                        identifier,
                    )
                    # Ensure root field is included in view so data is fetched
                    root_field = currency_field.split("__")[0]
                    if view_fields is not None and root_field not in view_fields:
                        raise UserError(
                            t(
                                "UiView {identifier} uses currencyField '{currency_field}' "
                                "but field '{root_field}' is not included in the view. "
                                "Add '{root_field}' to the view for currency formatting to work.",
                                identifier=identifier,
                                currency_field=currency_field,
                                root_field=root_field,
                            )
                        )

                # initials_field (Image/ImageInput): names a sibling field whose value seeds
                # an auto-coloured initials avatar shown in place of the empty-image
                # placeholder. It must be a real field on this model, and only a
                # human-readable value makes sensible initials — Selection/Char/Text, or a
                # ManyToOne (its related record's display_name is used). The referenced field
                # is auto-fetched at runtime (action_builder), so it needn't be laid out in
                # the view itself.
                initials_field = properties.get("initials_field")
                if initials_field:
                    initials_info = model_fields.get(initials_field)
                    if not initials_info:
                        raise UserError(
                            t(
                                "UiView {identifier}: initials_field '{initials_field}' is not a "
                                "field on model {model_name}. Point it at a real field.",
                                identifier=identifier,
                                initials_field=initials_field,
                                model_name=model_name,
                            )
                        )
                    _INITIALS_FIELD_TYPES = {"Selection", "Char", "Text", "ManyToOne"}
                    initials_type = initials_info.get("type")
                    if initials_type not in _INITIALS_FIELD_TYPES:
                        raise UserError(
                            t(
                                "UiView {identifier}: initials_field '{initials_field}' is a "
                                "{initials_type}, but initials can only be derived from a "
                                "Selection, Char, Text or ManyToOne field.",
                                identifier=identifier,
                                initials_field=initials_field,
                                initials_type=initials_type,
                            )
                        )

                # targetField (BarChart/AreaChart): a numeric field on this model whose value
                # is drawn as a target line across the chart. The chart reads it from the
                # FORM's values, which hold only fields laid out in the view — so, like
                # currencyField, it must be in the view (a hidden node will do). Either
                # mistake leaves the line absent with no error anywhere.
                target_field = properties.get("targetField")
                if target_field:
                    target_info = model_fields.get(target_field)
                    if not target_info or target_info.get("type") not in {"Integer", "Float", "Monetary"}:
                        raise UserError(
                            t(
                                "UiView {identifier}: targetField '{target_field}' must name an "
                                "Integer, Float or Monetary field on model {model_name}.",
                                identifier=identifier,
                                target_field=target_field,
                                model_name=model_name,
                            )
                        )
                    if view_fields is not None and target_field not in view_fields:
                        raise UserError(
                            t(
                                "UiView {identifier} uses targetField '{target_field}' but that "
                                "field is not included in the view. Add it (a hidden field will "
                                "do) so the chart has a value to draw.",
                                identifier=identifier,
                                target_field=target_field,
                            )
                        )

                # compareField (Card): a numeric field on this model holding the value the
                # card's figure is compared with (last week's). Composition fetches it for the
                # card only when it names a real field, so a renamed or misspelled one drops the
                # change indicator with no error anywhere — refused here instead. It need not be
                # laid out in the view: composition adds it to the fetch itself.
                compare_field = properties.get("compareField")
                if compare_field:
                    compare_info = model_fields.get(compare_field)
                    if not compare_info or compare_info.get("type") not in {"Integer", "Float", "Monetary"}:
                        raise UserError(
                            t(
                                "UiView {identifier}: compareField '{compare_field}' must name an "
                                "Integer, Float or Monetary field on model {model_name}.",
                                identifier=identifier,
                                compare_field=compare_field,
                                model_name=model_name,
                            )
                        )

                # description_field (DataCombo): a field on the RELATED model shown as a
                # muted second line under the selected value (e.g. a Contact's address).
                # Only valid on a to-one relation, and the referenced field must be a
                # human-readable Selection/Char/Text or a ManyToOne (its display_name is
                # shown). The value is auto-fetched at runtime (action_builder) as
                # `<relation>__<description_field>`.
                description_field = properties.get("description_field")
                if description_field:
                    host_info = model_fields.get(current_field_name) if current_field_name else None
                    if not host_info or host_info.get("type") not in ("ManyToOne", "OneToOne"):
                        raise UserError(
                            t(
                                "UiView {identifier}: description_field is only valid on a to-one "
                                "relation field (ManyToOne/OneToOne); '{field_name}' is not one.",
                                identifier=identifier,
                                field_name=current_field_name or "",
                            )
                        )
                    desc_related_model = host_info.get("related_model")
                    desc_related_entry = (
                        current_env.model_registry.get(desc_related_model) if desc_related_model else None
                    )
                    desc_related_fields = desc_related_entry.get("fields", {}) if desc_related_entry else {}
                    desc_info = desc_related_fields.get(description_field)
                    if not desc_info:
                        raise UserError(
                            t(
                                "UiView {identifier}: description_field '{description_field}' is not a "
                                "field on the related model {related_model}.",
                                identifier=identifier,
                                description_field=description_field,
                                related_model=desc_related_model,
                            )
                        )
                    if desc_info.get("type") not in ("Selection", "Char", "Text", "ManyToOne"):
                        raise UserError(
                            t(
                                "UiView {identifier}: description_field '{description_field}' is a "
                                "{desc_type}, but only a Selection, Char, Text or ManyToOne field "
                                "can be shown as the description line.",
                                identifier=identifier,
                                description_field=description_field,
                                desc_type=desc_info.get("type"),
                            )
                        )

                # avatarField / color_field / colorField: name a field holding the avatar
                # image / the colour that tints the cell. When the widget is bound to a
                # RELATION (AvatarCombo on a manager, a MultiCombo of tags), the field lives
                # on the RELATED model (the picked record's `image` / a tag's `color`); on a
                # plain field it's a sibling on THIS model. Either way it must exist — a typo
                # silently drops the avatar/tint at runtime, so fail loudly here.
                # `colorField` and `color_field` are the same property under two spellings
                # (the Tags widget reads either); both resolve the same way, so neither can
                # be the one that goes unchecked.
                for _ref_prop in ("avatarField", "color_field", "colorField", "background_field"):
                    _ref_val = properties.get(_ref_prop)
                    if not _ref_val:
                        continue
                    host_info = model_fields.get(current_field_name) if current_field_name else None
                    if host_info and host_info.get("type") in ("ManyToOne", "OneToOne", "ManyToMany", "OneToMany"):
                        rel = host_info.get("related_model")
                        rel_entry = current_env.model_registry.get(rel) if rel else None
                        tgt_fields, tgt_model = (rel_entry.get("fields", {}) if rel_entry else {}), (rel or model_name)
                    else:
                        tgt_fields, tgt_model = model_fields, model_name
                    _validate_field_ref_exists(
                        _ref_val, tgt_fields, tgt_model, current_env, _ref_prop, _ref_val, identifier,
                    )

            # Arch-root field references that aren't in `properties`: `reorderable` (the
            # drag-handle sequence field) and `sectionAndNote` (the section/note text
            # field on an editable list). Both name a field on THIS model.
            #
            # The row-colour field is listed under BOTH spellings on purpose: the client
            # reads `row_color_field` first and falls back to `rowColorField`, and
            # `row_color_field` is the one views actually author — so validating only the
            # camelCase form left every real use of it unchecked, which is a typo'd field
            # name that silently stops colouring rows with nothing reported anywhere.
            for _root_prop in (
                "reorderable", "sectionAndNote", "rowColorField", "row_color_field", "state_field",
            ):
                _rp = node.get(_root_prop)
                if _rp and isinstance(_rp, str):
                    _validate_field_ref_exists(
                        _rp, model_fields, model_name, current_env, _root_prop, _rp, identifier,
                    )

            # `open` on a Kanban: `drawer`, or the name of a method to run. A method that
            # does not exist means clicking a card does nothing at all — no error, no
            # navigation, no clue — so it is resolved here like the other method references.
            _open = node.get("open")
            if _open and isinstance(_open, str) and _open != "drawer":
                if model_name in current_env.model_registry and not hasattr(
                    current_env(model_name), _open
                ):
                    raise UserError(
                        t(
                            "UiView {identifier}: open references unknown method "
                            "'{method}' on model {model}. Use `open: drawer`, or name a "
                            "method the model has.",
                            identifier=identifier,
                            method=_open,
                            model=model_name,
                        )
                    )

            # Arch-level METHOD references: a computed view's data source, the Gantt
            # dependency hooks (on THIS model), the calendar/gantt nonworking shading
            # (which runs against `nonworking_model`, default User — NOT the view model),
            # Each names a real method; a typo silently yields no data / no shading.
            for _method_prop in (
                "data_method", "nonworking_method", "dependency_create_method", "dependency_remove_method",
            ):
                _mname = node.get(_method_prop)
                if not (_mname and isinstance(_mname, str)):
                    continue
                if _method_prop == "nonworking_method":
                    # Calendar shades per-USER by default (nonworking_model, default User);
                    # Gantt shades per-resource on the view's own model. `nonworking_model`
                    # overrides either.
                    _target = node.get("nonworking_model") or ("User" if self.type == "Calendar" else model_name)
                else:
                    _target = model_name
                if _target not in current_env.model_registry:
                    continue  # unknown target model is a separate concern
                if not hasattr(current_env(_target), _mname):
                    raise UserError(
                        t(
                            "UiView {identifier}: {prop} references unknown method "
                            "'{method}' on model {model_name}.",
                            identifier=identifier, prop=_method_prop, method=_mname, model_name=_target,
                        )
                    )

            # Validate filter expression on search view filter elements
            node_filter_expr = node.get("filter")
            if node.get("type") == "filter" and node_filter_expr:
                _validate_q_expression(node_filter_expr, model_name, model_fields, current_env,
                                       identifier, require_stored=True)

            # Validate browsepanel elements in Search views
            if node.get("type") == "browsepanel":
                panel_field_name = node.get("name")
                if not panel_field_name:
                    raise UserError(t("UiView {identifier} has browsepanel without name", identifier=identifier))
                # A facet may follow to-one relations (`product__category`): every hop must
                # be a stored field, every hop but the last a ManyToOne/OneToOne, and the
                # facet is the LAST field. Its counts group through the joins.
                hops = str(panel_field_name).split("__")
                hop_model, hop_fields, panel_field_info = model_name, model_fields, {}
                for position, hop in enumerate(hops):
                    if hop not in hop_fields:
                        raise UserError(
                            t(
                                "UiView {identifier} browsepanel references unknown field "
                                "{panel_field_name} on model {model_name}",
                                identifier=identifier,
                                panel_field_name=panel_field_name,
                                model_name=model_name,
                            )
                        )
                    hop_info = hop_fields[hop]
                    if hop_info.get("store") is False:
                        raise UserError(
                            t(
                                "UiView {identifier} browse panel uses '{panel_field_name}' of model "
                                "{model_name}, which is not stored — it has no database column, so the "
                                "panel's grouping fails at query time.",
                                identifier=identifier,
                                panel_field_name=panel_field_name,
                                model_name=hop_model,
                            )
                        )
                    if position < len(hops) - 1:
                        if hop_info.get("type") not in ("ManyToOne", "OneToOne"):
                            raise UserError(
                                t(
                                    "UiView {identifier} browsepanel {panel_field_name} passes "
                                    "through {hop}, which is not a ManyToOne or OneToOne — a facet "
                                    "path may only follow single-record relations.",
                                    identifier=identifier,
                                    panel_field_name=panel_field_name,
                                    hop=hop,
                                )
                            )
                        hop_model = hop_info.get("related_model")
                        hop_fields = (current_env.model_registry.get(hop_model) or {}).get("fields", {})
                    else:
                        panel_field_info = hop_info
                panel_field_type = panel_field_info.get("type")
                if len(hops) > 1 and panel_field_type == "ManyToMany":
                    raise UserError(
                        t(
                            "UiView {identifier} browsepanel {panel_field_name} ends on a "
                            "ManyToMany — a facet reached through a relation must end on a "
                            "ManyToOne, OneToOne, Selection or Boolean field.",
                            identifier=identifier,
                            panel_field_name=panel_field_name,
                        )
                    )
                # Boolean belongs here: the facet endpoint counts both values, and the engine
                # itself injects a Boolean `active` panel (Records → Active / Archived) on
                # every archivable model — so a view declaring that same panel to set its
                # defaults was being rejected for a shape the framework ships by default.
                allowed_panel_types = {"ManyToOne", "ManyToMany", "OneToOne", "Selection", "Boolean"}
                if panel_field_type not in allowed_panel_types:
                    raise UserError(
                        t(
                            "UiView {identifier} browsepanel field {panel_field_name} "
                            "has type {panel_field_type}, but only {allowed_types} are allowed",
                            identifier=identifier,
                            panel_field_name=panel_field_name,
                            panel_field_type=panel_field_type,
                            allowed_types=", ".join(sorted(allowed_panel_types)),
                        )
                    )
                # Values ticked when the view opens. A bare scalar reads as "one default"
                # but every consumer iterates it, so a string would tick one facet value
                # per character — reject it here rather than render nonsense.
                panel_defaults = node.get("default")
                if panel_defaults is not None and not isinstance(panel_defaults, list):
                    raise UserError(
                        t(
                            "UiView {identifier} browsepanel {panel_field_name} has a "
                            "'default' that is not a list — write it as a list of values, "
                            "e.g. default: [true, false].",
                            identifier=identifier,
                            panel_field_name=panel_field_name,
                        )
                    )
                # A relation's facet values are record IDS, and an id means nothing across
                # databases — a shipped default would tick whichever record happens to hold
                # that id on the customer's install. Same reason a search-view filter keys on
                # stable semantics (`Q(stage__is_won=True)`) rather than on an id. A view that
                # wants to open narrowed to particular related records says so with a `filter`
                # node; only self-describing values (Selection text, a Boolean) can be defaulted.
                if panel_defaults and panel_field_type in ("ManyToOne", "ManyToMany", "OneToOne"):
                    raise UserError(
                        t(
                            "UiView {identifier} browsepanel {panel_field_name} declares a "
                            "'default', but a {panel_field_type} facet selects record ids, which "
                            "differ from one database to the next. Open the view narrowed with a "
                            "'filter' node keyed on a stable value instead.",
                            identifier=identifier,
                            panel_field_name=panel_field_name,
                            panel_field_type=panel_field_type,
                        )
                    )

            # Validate statusbar elements - must reference a valid field
            if node.get("type") == "statusbar":
                statusbar_field_name = node.get("name")
                if not statusbar_field_name:
                    raise UserError(t("UiView {identifier} has statusbar without name", identifier=identifier))
                if statusbar_field_name not in model_fields:
                    raise UserError(
                        t(
                            "UiView {identifier} statusbar references unknown field "
                            "{statusbar_field_name} on model {model_name}",
                            identifier=identifier,
                            statusbar_field_name=statusbar_field_name,
                            model_name=model_name,
                        )
                    )

            # Validate group elements in Search views - must reference a valid field
            if node.get("type") == "group":
                group_field_name = node.get("name")
                if group_field_name:
                    # Handle date grouping format: field_name:interval (e.g., created_date:month)
                    base_field_name = group_field_name.split(":")[0]
                    if base_field_name not in model_fields:
                        raise UserError(
                            t(
                                "UiView {identifier} group references unknown field "
                                "{base_field_name} on model {model_name}",
                                identifier=identifier,
                                base_field_name=base_field_name,
                                model_name=model_name,
                            )
                        )
                    # Grouping is a GROUP BY, so it needs a column just as a filter does.
                    # The auto-generation paths already skip non-stored fields when they
                    # DERIVE groupings; an authored group node had no such check anywhere,
                    # so it was rendered into Organize By and only failed when picked.
                    if model_fields.get(base_field_name, {}).get("store") is False:
                        raise UserError(
                            t(
                                "UiView {identifier} groups by '{base_field_name}' of model "
                                "{model_name}, which is not stored — it has no database column, "
                                "so grouping by it fails at query time.",
                                identifier=identifier,
                                base_field_name=base_field_name,
                                model_name=model_name,
                            )
                        )

            # Validate actionButton method exists on model
            if node.get("type") == "actionButton":
                properties = node.get("properties", {})
                method_name = properties.get("method") if isinstance(properties, dict) else None
                if method_name:
                    # Get the actual model class to check for method
                    model_class = current_env(model_name)
                    if not hasattr(model_class, method_name):
                        raise UserError(
                            t(
                                "UiView {identifier} actionButton references unknown method "
                                "'{method_name}' on model {model_name}",
                                identifier=identifier,
                                method_name=method_name,
                                model_name=model_name,
                            )
                        )

            # Skip walking into properties.content for LinkedRecords widget
            skip_content = False
            if isinstance(properties, dict) and properties.get("widget") == "LinkedRecords":
                skip_content = True

            # A FieldDeck `type: list` node's `fields`/`row` describe rows of the CHILD model
            # (its `_fielddeck_lists`), not this view's model — their field names/widgets are a
            # self-contained sub-grammar validated at render, so don't walk them against this
            # model (else `product_variant` etc. read as "unknown field").
            is_fielddeck_list = self.type == "FieldDeck" and node.get("type") == "list"

            for key, value in node.items():
                # Skip 'target' keys in operations - they reference elements, not define them
                if key == "target":
                    continue
                if is_fielddeck_list and key in ("fields", "row"):
                    continue
                # A List's mobile `card:` block is authored in Kanban card grammar and rendered
                # by the Kanban field renderer, which collapses a relation to display_name before
                # the widget — so the scalar-widget-on-relation rule below must not fire inside it.
                child_in_card = in_card or key == "card"
                if skip_content and key == "properties" and isinstance(value, dict):
                    for prop_key, prop_value in value.items():
                        if prop_key != "content":
                            await self._walk_and_validate(
                                prop_value,
                                model_name,
                                model_fields,
                                current_env,
                                identifier,
                                current_field_name,
                                view_fields,
                                in_display,
                                child_in_card,
                            )
                else:
                    await self._walk_and_validate(
                        value, model_name, model_fields, current_env, identifier, current_field_name, view_fields,
                        in_display, child_in_card,
                    )

        elif isinstance(node, list):
            for item in node:
                await self._walk_and_validate(
                    item, model_name, model_fields, current_env, identifier, parent_field_name, view_fields,
                    in_display_container, in_card,
                )


class FkViewGroup(Model):
    ui_view = ManyToOne("UiView", related_name="view_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_views", on_delete="CASCADE")
