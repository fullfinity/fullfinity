"""
Portal View Renderer

Converts PortalList and PortalDetail UiView arch definitions into
Jinja-ready context for rendering portal templates.

The renderer processes UiView arch and:
- For PortalList: extracts columns with their field name, label, widget, properties
- For PortalDetail: processes row/column/field structure (like backend views),
  evaluates visibility, resolves field values, and returns processed arch for rendering
"""

from typing import Any

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.Q import Q


def _evaluate_visibility(expr: str, record: Any) -> bool:
    """
    Evaluate a Q expression for visibility against a record.

    Args:
        expr: Q expression string like "Q(state__eq='Draft')"
        record: The record to evaluate against

    Returns:
        True if visible, False otherwise
    """
    if not expr or not isinstance(expr, str):
        return True
    if "Q(" not in expr:
        return True

    try:
        # Create a context with Q and the record
        eval_ctx = {"Q": Q, "_record": record}

        # Parse the Q expression
        q_obj = eval(expr, {"__builtins__": {}}, eval_ctx)
        if not q_obj:
            return True

        # Evaluate Q against record
        return _match_q(q_obj, record)
    except Exception:
        return True


def _match_q(q_obj: Q, record: Any) -> bool:
    """Match a Q object against a record."""
    if not q_obj.conditions and not q_obj.children:
        return True

    # Handle combined Q expressions
    if q_obj.children:
        results = [_match_q(child, record) for child in q_obj.children]
        if q_obj.connector == "OR":
            result = any(results)
        else:
            result = all(results)
        return not result if q_obj.negated else result

    # Handle single filter
    for key, value in q_obj.conditions.items():
        field_name, *lookup_parts = key.split("__")
        lookup = lookup_parts[0] if lookup_parts else "eq"

        # dynamic: field_name is parsed from a runtime Q() expression
        record_value = getattr(record, field_name, None)

        if not _match_lookup(record_value, lookup, value):
            return False if not q_obj.negated else True

    return True if not q_obj.negated else False


def _match_lookup(record_value: Any, lookup: str, value: Any) -> bool:
    """Match a single lookup operation."""
    if lookup == "eq":
        return record_value == value
    elif lookup == "neq":
        return record_value != value
    elif lookup == "gt":
        return record_value is not None and record_value > value
    elif lookup == "gte":
        return record_value is not None and record_value >= value
    elif lookup == "lt":
        return record_value is not None and record_value < value
    elif lookup == "lte":
        return record_value is not None and record_value <= value
    elif lookup == "in":
        return record_value in value
    elif lookup == "nin":
        return record_value not in value
    elif lookup == "isnull":
        return (record_value is None) == value
    elif lookup == "contains":
        return value in (record_value or "")
    elif lookup == "icontains":
        return value.lower() in (record_value or "").lower()
    return True


def _get_field_value(record: Any, field_name: str) -> Any:
    """Get a field value from a record, handling nested paths with dot notation."""
    if not field_name:
        return None

    # Support both dot notation (invoice_address.formatted_address) and dunder (field__subfield)
    parts = field_name.replace(".", "__").split("__")
    value = record
    for part in parts:
        if value is None:
            return None
        # dynamic: part is a segment of a runtime-provided dotted field path
        value = getattr(value, part, None)
    return value


def _get_field_label(field_name: str, properties: dict, model_fields: dict) -> str:
    """Get the label for a field."""
    if properties and properties.get("label"):
        return properties["label"]

    # Get base field name (before dot or dunder)
    base_field = field_name.split(".")[0].split("__")[0]
    field_info = model_fields.get(base_field, {})
    if field_info.get("description"):
        return field_info["description"]

    return field_name.replace("_", " ").replace(".", " ").title()


async def render_portal_list_view(view, records: list, model_name: str) -> dict:
    """
    Render a PortalList view into Jinja context.

    Args:
        view: UiView instance with type=PortalList
        records: List of records to display
        model_name: Name of the model

    Returns:
        Dict with:
        - columns: List of column definitions
        - rows: List of row data
    """
    env = env_ctx.get()
    registry_entry = env.model_registry.get(model_name, {})
    model_fields = registry_entry.get("fields", {})

    arch = view.arch or []
    columns = []
    row_data = []

    # Extract field definitions from arch
    root = arch[0] if arch else {}
    content = root.get("content", [])

    for item in content:
        if item.get("type") != "field":
            continue

        field_name = item.get("name")
        if not field_name:
            continue

        properties = item.get("properties", {})

        # Skip if explicitly hidden
        if properties.get("visible") is False:
            continue

        columns.append(
            {
                "name": field_name,
                "label": _get_field_label(field_name, properties, model_fields),
                "widget": properties.get("widget", "Text"),
                "properties": properties,
                "field_type": model_fields.get(field_name, {}).get("type", "Char"),
            }
        )

    # Build row data
    for record in records:
        row = {"id": record.id, "record": record, "cells": {}}
        for col in columns:
            field_name = col["name"]
            value = _get_field_value(record, field_name)
            row["cells"][field_name] = value
        row_data.append(row)

    return {
        "columns": columns,
        "rows": row_data,
        "view": view,
    }


_RELATIONAL_TYPES = ("ManyToOne", "OneToOne", "OneToMany", "ManyToMany")


def collect_relation_prefixes(model_name: str, paths) -> set:
    """Given a model and dotted field paths, return the relation paths to
    prefetch as objects: the longest leading run of relation segments in each
    path (scalar leaf dropped), deep-nesting aware. e.g. on SaleOrder,
    "invoice_address__formatted_address" -> "invoice_address",
    "company__country__name" -> "company__country", "total" -> "" (skipped).

    serialize()/getattr resolve a value only when its root relation is loaded as
    an object; computed fields then self-fetch deeper. Prefetching these is what
    makes the portal's serialize render correctly, for any model, with no list.
    """
    env = env_ctx.get()
    registry = env.model_registry
    model_fields = registry.get(model_name, {}).get("fields", {})
    relations = set()
    for path in paths:
        if not isinstance(path, str) or not path:
            continue
        cur = model_fields
        out = []
        for seg in path.replace(".", "__").split("__"):
            info = cur.get(seg)
            if not info or info.get("type") not in _RELATIONAL_TYPES:
                break
            out.append(seg)
            cur = registry.get(info.get("related_model"), {}).get("fields", {})
        if out:
            relations.add("__".join(out))
    return relations


def _value_from_serialized(data: dict, field_name: str):
    """Read a value from a serialized record dict by a dotted/dunder path.

    serialize() resolves computed fields, related_field proxies and relations
    into nested dicts; this walks that structure (e.g. "invoice_address_formatted"
    -> data[...], "company__currency" -> data["company"]["currency"]).
    """
    if not data:
        return None
    value = data
    for part in field_name.replace(".", "__").split("__"):
        if isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


async def render_portal_detail_view(view, record: Any, data: dict, model_name: str) -> dict:
    """
    Render a PortalDetail view into Jinja context.

    Processes row/column/field structure (like backend views) and returns:
    - arch: Processed arch with evaluated visibility and resolved field values
    - actions: Action button configurations (for sidebar)
    - info_panel: Fields marked for info panel display (for sidebar)
    - view: The original view

    Args:
        view: UiView instance with type=PortalDetail
        record: The record to display
        model_name: Name of the model

    Returns:
        Dict with processed arch ready for template rendering
    """
    env = env_ctx.get()
    registry_entry = env.model_registry.get(model_name, {})
    model_fields = registry_entry.get("fields", {})

    arch = view.arch or []

    # `data` is the record serialized for this view (by the route handler, the
    # backend's with_fields + serialize() path). Field values below are read from
    # it via _value_from_serialized — the same resolution the backend frontend
    # gets — instead of getattr on the record.

    # Collect actions and info_panel fields for sidebar
    actions = []
    info_panel = []

    def process_node(node):
        """
        Recursively process arch nodes, evaluating visibility and resolving values.
        Returns processed node or None if not visible.
        """
        if isinstance(node, dict):
            node_type = node.get("type")
            properties = node.get("properties", {})

            # Check visibility
            visible_expr = properties.get("visible")
            if not _evaluate_visibility(visible_expr, record):
                return None

            if node_type == "actionButton":
                # Collect action for sidebar
                action = {
                    "label": properties.get("label"),
                    "icon": properties.get("icon"),
                    "method": properties.get("method"),
                    "variant": properties.get("variant", "secondary"),
                    "confirm": properties.get("confirm"),
                    "properties": properties,
                }
                actions.append(action)
                # Return None - actions are rendered in sidebar, not inline
                return None

            elif node_type == "field":
                field_name = node.get("name")
                display_mode = properties.get("display_mode")
                widget = properties.get("widget", "Text")

                if not field_name:
                    return None

                # Skip fields marked as not visible (used for Q expressions only)
                if properties.get("visible") is False:
                    return None

                # Build processed field node
                base_field = field_name.split(".")[0].split("__")[0]
                field_info = model_fields.get(base_field, {})
                processed = {
                    "type": "field",
                    "name": field_name,
                    "label": _get_field_label(field_name, properties, model_fields),
                    # List widgets render their rows separately (render_portal_lines),
                    # so the collection value is unused here — and resolving it would
                    # touch an O2M relation. Skip it for any List field (whatever its
                    # name); resolve normally for everything else.
                    "value": None if widget == "List" else _value_from_serialized(data, field_name),
                    "widget": widget,
                    "properties": properties,
                    "field_type": field_info.get("type", "Char"),
                }

                # For Float fields, resolve precision
                if field_info.get("type") == "Float":
                    precision_spec = field_info.get("precision")
                    if precision_spec:
                        # Precision can be a related field path like "uom__rounding"
                        precision_value = _value_from_serialized(data, precision_spec)
                        processed["precision"] = precision_value if precision_value is not None else 2
                    else:
                        processed["precision"] = 2

                # For List widget, also include view and title info
                if widget == "List":
                    processed["view"] = properties.get("view")
                    processed["title"] = properties.get("title", field_name.replace("_", " ").title())
                    processed["icon"] = properties.get("icon", "bi-box-seam")
                    # Process totals if defined
                    totals_spec = properties.get("totals", [])
                    if totals_spec:
                        processed_totals = []
                        for total in totals_spec:
                            total_name = total.get("name")
                            if total_name:
                                processed_totals.append(
                                    {
                                        "name": total_name,
                                        "label": total.get("label", total_name.replace("_", " ").title()),
                                        "value": _value_from_serialized(data, total_name),
                                        "widget": total.get("widget", "Text"),
                                        "fw": total.get("fw"),
                                    }
                                )
                        processed["totals"] = processed_totals

                # If marked for info_panel, collect it for sidebar
                if display_mode == "info_panel":
                    info_panel.append(processed)
                    # Still return the node - it can also appear in main content if desired
                    return None

                return processed

            elif node_type == "row":
                # Process row and its children
                content = node.get("content", [])
                processed_content = []
                for child in content:
                    processed_child = process_node(child)
                    if processed_child is not None:
                        processed_content.append(processed_child)

                if not processed_content:
                    return None

                return {
                    "type": "row",
                    "properties": properties,
                    "title": node.get("title"),
                    "content": processed_content,
                }

            elif node_type == "column":
                # Process column and its children
                content = node.get("content", [])
                processed_content = []
                for child in content:
                    processed_child = process_node(child)
                    if processed_child is not None:
                        processed_content.append(processed_child)

                if not processed_content:
                    return None

                return {
                    "type": "column",
                    "span": node.get("span", 12),
                    "title": node.get("title"),
                    "properties": properties,
                    "content": processed_content,
                }

            elif node_type == "divider":
                return {
                    "type": "divider",
                    "properties": properties,
                }

            elif node_type == "card":
                # Process card container
                content = node.get("content", [])
                processed_content = []
                for child in content:
                    processed_child = process_node(child)
                    if processed_child is not None:
                        processed_content.append(processed_child)

                if not processed_content:
                    return None

                return {
                    "type": "card",
                    "title": node.get("title"),
                    "icon": node.get("icon"),
                    "properties": properties,
                    "content": processed_content,
                }

            elif node_type == "totals":
                # Totals section
                content = node.get("content", [])
                processed_content = []
                for child in content:
                    processed_child = process_node(child)
                    if processed_child is not None:
                        processed_content.append(processed_child)

                return {
                    "type": "totals",
                    "properties": properties,
                    "content": processed_content,
                }

            elif node_type == "messages":
                # Messages section marker
                return {
                    "type": "messages",
                    "properties": properties,
                }

            elif node_type == "signature":
                # Signature section marker
                return {
                    "type": "signature",
                    "properties": properties,
                }

            else:
                # Unknown type - pass through
                return node

        elif isinstance(node, list):
            processed = []
            for item in node:
                processed_item = process_node(item)
                if processed_item is not None:
                    processed.append(processed_item)
            return processed if processed else None

        return node

    # Process the arch
    processed_arch = process_node(arch)
    if processed_arch is None:
        processed_arch = []

    # Render EACH List-widget field's table generically (any number of O2M list
    # fields, any name) and attach it to the node — no single "the lines"
    # assumption. The template reads field.lines_data per node.
    async def _attach_list_tables(node):
        if isinstance(node, dict):
            if node.get("type") == "field" and node.get("widget") == "List":
                node["lines_data"] = await render_portal_lines(node, record)
            for value in node.values():
                await _attach_list_tables(value)
        elif isinstance(node, list):
            for item in node:
                await _attach_list_tables(item)

    await _attach_list_tables(processed_arch)

    return {
        "arch": processed_arch,
        "actions": actions,
        "info_panel": info_panel,
        "view": view,
    }


async def render_portal_lines(lines_node: dict, record: Any) -> dict:
    """
    Render lines (e.g., order lines) for portal detail view.

    Args:
        lines_node: Processed lines node from arch with 'name' and 'view' fields
        record: Parent record

    Returns:
        Dict with:
        - columns: Column definitions for lines table
        - rows: Line data
        - title: Optional title for the lines section
        - icon: Optional icon for the lines section
    """
    env = env_ctx.get()

    field_name = lines_node.get("name")
    view_identifier = lines_node.get("view")
    title = lines_node.get("title", "Items")
    icon = lines_node.get("icon", "bi-box-seam")

    # Load the lines relation ourselves (self-sufficient; the route handler no
    # longer prefetches view relations).
    if field_name:
        await record.fetch_related(field_name)
    # dynamic: field_name comes from the view JSON spec at runtime
    lines = getattr(record, field_name, None) or []

    if not lines:
        return {"columns": [], "rows": [], "title": title, "icon": icon}

    # Get the lines model
    first_line = lines[0] if lines else None
    if not first_line:
        return {"columns": [], "rows": [], "title": title, "icon": icon}

    model_name = first_line.__class__.__name__
    registry_entry = env.model_registry.get(model_name, {})
    model_fields = registry_entry.get("fields", {})

    # If a view is specified, use it for column definitions
    columns = []
    if view_identifier:
        UiView = get_model("UiView")
        view = await UiView.filter(identifier=view_identifier).first()
        if view and view.arch:
            root = view.arch[0] if view.arch else {}
            content = root.get("content", [])
            for item in content:
                if item.get("type") != "field":
                    continue
                properties = item.get("properties", {})
                if properties.get("visible") is False:
                    continue
                col_name = item.get("name")
                field_info = model_fields.get(col_name, {})
                col = {
                    "name": col_name,
                    "label": _get_field_label(col_name, properties, model_fields),
                    "widget": properties.get("widget", "Text"),
                    "properties": properties,
                }
                # Add precision for Float fields
                if field_info.get("type") == "Float":
                    col["precision"] = field_info.get("precision")
                columns.append(col)
    else:
        # Default columns for lines
        default_fields = ["description", "quantity", "unit_price", "subtotal"]
        for fname in default_fields:
            if fname in model_fields:
                field_info = model_fields.get(fname, {})
                col = {
                    "name": fname,
                    "label": fname.replace("_", " ").title(),
                    "widget": "Text",
                    "properties": {},
                }
                if field_info.get("type") == "Float":
                    col["precision"] = field_info.get("precision")
                columns.append(col)

    # Load exactly the fields this line view renders — every cell path and every
    # precision path — via with_fields, so the synchronous _get_field_value walk
    # below only ever touches loaded data. with_fields selects precise columns
    # and resolves nested paths at any depth (e.g. "uom__rounding") in a single
    # query: no over-fetch, no per-line N+1, and no hand-maintained prefetch
    # list. This is safe to re-select because the line rendering reads only
    # these column/precision paths off each line (the template uses cells and
    # precisions, never other fields of the line record).
    # Resolve line values the same way the detail record is resolved: prefetch
    # the ROOT relations the columns / precision paths reference (deep-nesting
    # aware), then serialize() — so values and relation-based precision (e.g.
    # "uom__rounding") come out correct, by the framework, no getattr hand-rolling.
    from fullfinity.engine.utils import serialize

    line_paths = set()
    for col in columns:
        for spec in (col["name"], col.get("precision")):
            if isinstance(spec, str) and spec:
                line_paths.add(spec.replace(".", "__"))

    serialized_by_id = {}
    if line_paths:
        line_model = first_line.__class__
        relations = collect_relation_prefixes(line_model.__name__, line_paths)
        ordered_ids = [line.id for line in lines]
        q = line_model.filter(id__in=ordered_ids)
        if relations:
            q = q.prefetch_related(*relations)
        loaded = await q.all()
        serialized = await serialize(loaded, fields=list(line_paths) + ["id"])
        serialized_by_id = {row["id"]: row for row in serialized}
        lines = [line for line in lines if line.id in serialized_by_id]

    # Build rows from the serialized line data.
    rows = []
    for line in lines:
        sdata = serialized_by_id.get(line.id, {})
        row = {"record": line, "cells": {}, "precisions": {}}
        for col in columns:
            col_name = col["name"]
            row["cells"][col_name] = _value_from_serialized(sdata, col_name)
            # Resolve precision per-line (e.g., each line might have different UOM).
            precision_spec = col.get("precision")
            if precision_spec:
                row["precisions"][col_name] = (
                    _value_from_serialized(sdata, precision_spec) if isinstance(precision_spec, str) else precision_spec
                )
        rows.append(row)

    return {"columns": columns, "rows": rows, "title": title, "icon": icon}
