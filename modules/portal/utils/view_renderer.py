# SPDX-License-Identifier: Apache-2.0
"""
Portal View Renderer

Converts PortalList and PortalDetail UiView arch definitions into
Jinja-ready context for rendering portal templates.

The renderer processes UiView arch and:
- For PortalList: extracts columns with their field name, label, widget, properties
- For PortalDetail: processes row/column/field structure (like backend views),
  evaluates visibility, resolves field values, and returns processed arch for rendering
"""

import re
from typing import Any

# {field} / {rel__subfield} tokens in a link-button `url`, resolved off the record.
_FIELD_TOKEN = re.compile(r"\{([\w.]+)\}")

from fullfinity.engine.base import elevate, env_ctx, get_model
from jinja2 import pass_context

from fullfinity.engine.jinja_filters import reader_locale
from fullfinity.engine.locale_format import format_date, format_datetime
from fullfinity.engine.q_expression_utils import (
    evaluate_parsed_q,
    extract_fields_from_q_expression,
    parse_q_expression,
)
from fullfinity.engine.utils import precision_digits


@pass_context
def format_portal_datetime(context, value: Any, mode: str = "DateTime") -> str:
    """A portal date or date-time, written the way THIS reader writes one.

    Delegates to the engine's `locale_format` — the formatter every public page uses — with
    the reader's formatting locale and time zone that the shared render context already
    carries (`_format_locale`, `_timezone`). So a German reader sees "15.09.2026", an
    Australian "15 Sept 2026", an American "Sep 15, 2026", and a stored (UTC) moment is
    shown in the reader's own zone.

    The portal used to format dates itself, three ways: a US pattern with translated month
    names here (German words in American order), and hand-written English `strftime` in
    the list cells and the message thread. None of them shifted a time out of UTC.

    `mode` is the node's widget: "Date" shows the day only — of a Datetime too, in the
    reader's zone — and anything else adds the time of day. `serialize()` hands Datetime
    fields over as ISO strings and Date fields as `date` objects; both are accepted.
    Registered as the ``portal_datetime`` Jinja filter.
    """
    if value is None or value == "":
        return "-"
    locale, tz = reader_locale(context), context.get("_timezone")
    if mode == "Date":
        return format_date(value, locale, tz)
    return format_datetime(value, locale, tz)


def _is_primary(primary: Any, record: Any) -> bool:
    """Is a portal action the hero? `primary: true`, or a `primary: Q(...)` matching `record`."""
    if primary is True:
        return True
    if isinstance(primary, str) and "Q(" in primary:
        return _evaluate_visibility(primary, record)
    return False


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

    # The engine's ONE reader of a Q expression against a record — the vocabulary the SQL compiler
    # and the browser share. This used to be a second, hand-written evaluator (twelve lookups, no
    # relation paths, a misspelt field read as None so `__neq` quietly passed) fed by eval() of
    # the expression text; the engine parses it without executing anything.
    try:
        parsed = parse_q_expression(expr)
        return evaluate_parsed_q(parsed, lambda path: _condition_value(record, path))
    except Exception:
        # NOT visible. This answer is also the server-side guard for portal actions
        # (`evaluate_node_visibility` in the action route), so "could not evaluate" must refuse:
        # it used to return True, and a portal user could run an accept/pay/sign action its own
        # `visible:` condition should have refused whenever that condition failed to evaluate.
        # Hiding the button on the page is the same answer — one function, one answer, so the
        # page never offers what the route will then refuse.
        return False


def evaluate_node_visibility(expr: str, record: Any) -> bool:
    """Public alias of the arch `visible:` evaluator.

    A server-side guard has to be able to answer "does this view currently offer that
    action for this record?" using the SAME expression that decided whether to draw the
    button — that is the only thing that stops the page and the route disagreeing.
    """
    return _evaluate_visibility(expr, record)


def _condition_value(record: Any, path: str) -> Any:
    """A field's value for a CONDITION — strict, unlike `_get_field_value` (display). A name the
    record does not have raises instead of reading as None: in a condition, None is an answer
    (`state__neq='Paid'` would quietly pass), so a misspelt field must be an evaluation error,
    which the caller treats as "not visible"."""
    value = record
    for part in path.split("__"):
        if value is None:
            return None
        # dynamic: `part` is a segment of a field path written in the view's `visible:` condition;
        # no default on purpose — an unknown name raises AttributeError.
        value = getattr(value, part)
    return value


def _get_field_value(record: Any, field_name: str) -> Any:
    """Resolve a field value off a record, walking dotted/dunder relation paths.

    Returns the NATIVE value (a date stays a date, a number a number) so list
    widgets that call e.g. ``.strftime`` get the object they expect. The field
    path comes from the view arch, so the attribute names are runtime-dynamic.
    """
    if not field_name:
        return None
    parts = field_name.replace(".", "__").split("__")
    value = record
    for part in parts:
        if value is None:
            return None
        # dynamic: part is a segment of a view-declared field path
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

    # Build row data. Values are resolved natively (dates stay date objects for
    # the template's .strftime, numbers stay numbers). A relation column resolves
    # to a record object, so walk into the related model's name-field to render a
    # scalar label (e.g. a ManyToOne `stage` -> its stage name). The route
    # prefetches the relations these columns reference.
    registry = env.model_registry
    for record in records:
        row = {"id": record.id, "record": record, "cells": {}, "precisions": {}, "suffixes": {}}
        for col in columns:
            field_name = col["name"]
            path = field_name
            if col["field_type"] in _RELATIONAL_TYPES:
                base = field_name.split(".")[0].split("__")[0]
                related = model_fields.get(base, {}).get("related_model")
                name_field = registry.get(related, {}).get("name_field", "name") if related else "name"
                path = f"{field_name}__{name_field}"
            row["cells"][field_name] = _get_field_value(record, path)

            # Decimal places and unit, resolved per RECORD — two rows of the same list
            # can carry different units, so neither can be decided per column. This path
            # holds live records rather than serialized dicts, so both resolve through
            # _get_field_value; the detail/lines paths resolve the same specs off
            # serialized data.
            info = model_fields.get(field_name.split(".")[0].split("__")[0], {})
            if col["field_type"] == "Float":
                row["precisions"][field_name] = precision_digits(
                    info.get("precision"), lambda p: _get_field_value(record, p)
                )
            suffix_path = _suffix_spec(info, col["properties"])
            if suffix_path:
                label_path = _suffix_label_path(suffix_path, model_fields, registry)
                row["suffixes"][field_name] = _unit_text(_get_field_value(record, label_path))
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


def _resolve_precision(precision_spec, data: dict) -> int:
    """Portal-boundary precision → decimal-place count.

    Delegates to the engine's canonical `precision_digits`, resolving any field-path
    spec (e.g. "uom__rounding") against this record's serialized `data`. Keeping the
    disambiguation in the engine means the portal never sniffs `precision`'s type and
    a rounding STEP is correctly converted to digits (0.01 → 2), not shown verbatim.
    """
    return precision_digits(precision_spec, lambda path: _value_from_serialized(data, path))


def _resolve_suffix(suffix_spec, data: dict) -> str:
    """Portal-boundary unit → the text printed after a value ("16 Units", "2.5 kg").

    The unit is declared once on the model as `suffix_field`, a path to the record's own
    unit ("uom", "uom__name"), and is resolved per-record because each line carries its
    own. A relation serializes to a dict, so its label is `display_name` — the same
    resolution the rest of the product applies to a suffix path.

    Returned WITH its separating space ("16 Units"), because a suffix resolved from a
    field is a word nobody got to type a space in front of. A suffix an author typed in a
    view is rendered exactly as typed ("85%", "12 lessons"), so the templates concatenate
    and never decide spacing themselves — the rule the whole product follows.
    """
    if not isinstance(suffix_spec, str) or not suffix_spec:
        return ""
    value = _value_from_serialized(data, suffix_spec)
    if isinstance(value, dict):
        value = value.get("display_name") or value.get("name")
    elif isinstance(value, int) and not isinstance(value, bool):
        # A relation the reader may not open serializes as its bare id. An id is never a
        # unit — printing it told a customer "3.00 7" — so the number goes out unadorned.
        return ""
    return _unit_text(value)


def _unit_text(value) -> str:
    """A resolved unit label → the text printed after the number, space included.

    The ONE place the separator is decided. The list path (live records) and the
    detail/lines path (serialized data) resolve the unit differently, and when each
    spelled the result itself the list dropped the space and printed "16Units".
    """
    return f" {value}" if value not in (None, "") else ""


# The field properties whose value is a PATH the display needs alongside the field:
# its decimal places ("uom__rounding"), its currency, its unit. A portal surface that
# fetches only the fields a view names gets none of these, and nothing raises — the
# number simply prints at a default precision with no unit.
_FORMATTING_PATH_PROPS = ("precision", "currency_field", "prefix_field", "suffix_field")


def formatting_dependency_paths(model_name: str, field_names) -> set:
    """Every path the given fields need to FORMAT, beyond their own values."""
    env = env_ctx.get()
    model_fields = env.model_registry.get(model_name, {}).get("fields", {})
    paths = set()
    for name in field_names:
        if not isinstance(name, str):
            continue
        info = model_fields.get(name.replace(".", "__").split("__")[0]) or {}
        for prop in _FORMATTING_PATH_PROPS:
            dep = info.get(prop)
            # `precision` is also a plain int (a digit count) — only a str is a path.
            if isinstance(dep, str) and dep:
                paths.add(dep.replace(".", "__"))
    return paths


def _suffix_label_path(suffix_path: str, model_fields: dict, registry: dict) -> str:
    """Extend a bare relation suffix path to the field that renders as text.

    `suffix_field="uom"` names the relation, not a label — resolving it natively yields
    a record. Walk to the related model's name field so the unit prints as "Units"
    rather than a repr. A path that already names a leaf ("uom__name") is left alone.
    """
    parts = suffix_path.replace(".", "__").split("__")
    info = model_fields.get(parts[0], {})
    if len(parts) == 1 and info.get("type") in _RELATIONAL_TYPES:
        related = info.get("related_model")
        name_field = registry.get(related, {}).get("name_field", "name") if related else "name"
        return f"{parts[0]}__{name_field}"
    return suffix_path


def _suffix_spec(field_info: dict, properties: dict):
    """The model's `suffix_field`, unless this view opted the field out.

    `suffix_field: false` in the view means "this surface already shows the unit in a
    column of its own, so the number must not repeat it" — the same opt-out the rest of
    the product honours.
    """
    if properties.get("suffix_field") is False:
        return None
    return field_info.get("suffix_field")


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
                # A link button navigates to a URL instead of invoking a method. The
                # `url` may embed {field} tokens resolved off this record (e.g.
                # "/courses/{course__slug}"), so a document can link into its own
                # web experience.
                link = properties.get("url")
                if link and "{" in link:
                    link = _FIELD_TOKEN.sub(
                        lambda m: str(_value_from_serialized(data, m.group(1)) or ""), link
                    )
                # Collect action for sidebar
                action = {
                    "label": properties.get("label"),
                    "icon": properties.get("icon"),
                    "method": properties.get("method"),
                    # The hero is DECLARED, exactly as in the app's header: `primary: true`,
                    # or a Q that matches this record. One spelling for both surfaces.
                    "primary": _is_primary(properties.get("primary"), record),
                    "confirm": properties.get("confirm"),
                    "link": link,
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

                # For Float fields, resolve precision (static int, or a related field
                # path like "uom__rounding") via the shared resolver.
                if field_info.get("type") == "Float":
                    processed["precision"] = _resolve_precision(field_info.get("precision"), data)

                # The unit that belongs beside the number ("16 Units"). Declared on the
                # model, so this covers every portal document — not only the ones whose
                # view happened to spell a static suffix out.
                processed["suffix"] = _resolve_suffix(_suffix_spec(field_info, properties), data)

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
                            if not total_name:
                                continue
                            value = _value_from_serialized(data, total_name)
                            # A "breakdown" total expands a JSON list field (e.g.
                            # tax_breakdown) into one row per entry — this is how
                            # split taxes like CGST/SGST render individually.
                            if total.get("breakdown"):
                                processed_totals.append(
                                    {
                                        "name": total_name,
                                        "widget": total.get("widget", "Monetary"),
                                        "fw": total.get("fw"),
                                        "breakdown": value if isinstance(value, list) else [],
                                    }
                                )
                                continue
                            processed_totals.append(
                                {
                                    "name": total_name,
                                    "label": total.get("label", total_name.replace("_", " ").title()),
                                    "value": value,
                                    "widget": total.get("widget", "Text"),
                                    "fw": total.get("fw"),
                                    # An optional line (a discount that wasn't given) is
                                    # omitted rather than printed as zero; a deduction is
                                    # shown negative so the column adds up.
                                    "hide_if_zero": bool(total.get("hide_if_zero")),
                                    "negate": bool(total.get("negate")),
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
        return {"columns": [], "rows": [], "row_actions": False, "title": title, "icon": icon}

    # Get the lines model
    first_line = lines[0] if lines else None
    if not first_line:
        return {"columns": [], "rows": [], "row_actions": False, "title": title, "icon": icon}

    model_name = first_line.__class__.__name__
    registry_entry = env.model_registry.get(model_name, {})
    model_fields = registry_entry.get("fields", {})

    # If a view is specified, use it for column definitions
    columns = []
    # A row's own buttons: each `actionButton` in the lines view is drawn on every row its
    # `visible:` holds for, linking to its `url` with the row's {field} tokens filled in.
    row_buttons = []
    if view_identifier:
        UiView = get_model("UiView")
        # Framework metadata, read elevated — the same rule the navigation follows when it
        # loads PortalAction/ModelRegistry/UiView: a view definition is identical for every
        # user and is not the customer's data, so it is read under elevate() rather than
        # granting a portal user blanket read on the app's view catalog (which the generic
        # API would then expose). The LINE RECORDS below are the customer's and stay under
        # their own ACL + record rules — only the column definitions come from here.
        # Which view to use is chosen by the PortalAction, never by the visitor.
        with elevate():
            view = await UiView.filter(identifier=view_identifier).first()
        if view and view.arch:
            root = view.arch[0] if view.arch else {}
            content = root.get("content", [])
            # Row buttons sit at the arch root beside the columns' container, as every view's
            # buttons do.
            row_buttons = [
                node.get("properties", {}) for node in view.arch[1:]
                if isinstance(node, dict) and node.get("type") == "actionButton"
                and node.get("properties", {}).get("url")
            ]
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
                col["field_type"] = field_info.get("type")
                if field_info.get("type") == "Float":
                    col["precision"] = field_info.get("precision")
                col["suffix_field"] = _suffix_spec(field_info, properties)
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
                col["field_type"] = field_info.get("type")
                if field_info.get("type") == "Float":
                    col["precision"] = field_info.get("precision")
                col["suffix_field"] = _suffix_spec(field_info, {})
                columns.append(col)

    # Resolve line values the same way the detail record is resolved: prefetch
    # the ROOT relations the columns / precision paths reference (deep-nesting
    # aware), then serialize() — so values and relation-based precision (e.g.
    # "uom__rounding") come out correct, by the framework, no getattr hand-rolling.
    from fullfinity.engine.utils import serialize

    line_paths = set()
    for col in columns:
        for spec in (col["name"], col.get("precision"), col.get("suffix_field")):
            if isinstance(spec, str) and spec:
                line_paths.add(spec.replace(".", "__"))

    # Section/note lines carry no product, quantity or price — rendering them through
    # the product columns prints a "1.00 / $0.00 / $0.00" row that reads as a free item.
    # Fetch the line-type discriminator (when the lines model has one) so the template
    # can render them as the headings and annotations they are, exactly as the PDF does.
    has_display_type = "display_type" in model_fields
    if has_display_type:
        line_paths.add("display_type")
    # What a row button's condition and link read, resolved like any column.
    for button in row_buttons:
        line_paths.update(extract_fields_from_q_expression(button.get("visible")))
        line_paths.update(m.group(1).replace(".", "__") for m in _FIELD_TOKEN.finditer(button["url"]))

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
        row = {"record": line, "cells": {}, "precisions": {}, "suffixes": {}}
        # "Product" (or a lines model with no line types at all) is an ordinary row;
        # anything else is a layout line the template renders full-width.
        row["display_type"] = (
            _value_from_serialized(sdata, "display_type") if has_display_type else None
        ) or "Product"
        for col in columns:
            col_name = col["name"]
            row["cells"][col_name] = _value_from_serialized(sdata, col_name)
            # Resolve precision per-line (e.g., each line might have different UOM),
            # via the same shared resolver the scalar-field path uses.
            if col.get("precision") is not None:
                row["precisions"][col_name] = _resolve_precision(col["precision"], sdata)
            if col.get("suffix_field"):
                row["suffixes"][col_name] = _resolve_suffix(col["suffix_field"], sdata)
        row["actions"] = [
            _row_action(button, sdata) for button in row_buttons
            if row["display_type"] == "Product" and _row_visible(button.get("visible"), sdata)
        ]
        rows.append(row)

    return {"columns": columns, "rows": rows, "row_actions": bool(row_buttons),
            "title": title, "icon": icon}


def _row_visible(expr, sdata: dict) -> bool:
    """A row button's `visible:` against that row — the engine's one Q reader, fed the row's
    serialized values. Fails closed, as a document's own buttons do."""
    if not expr or not isinstance(expr, str) or "Q(" not in expr:
        return True
    try:
        return evaluate_parsed_q(parse_q_expression(expr),
                                 lambda path: _value_from_serialized(sdata, path))
    except Exception:
        return False


def _row_action(button: dict, sdata: dict) -> dict:
    """One row's button: its link with the row's {field} tokens filled in. `method` is the line's
    own action the link stands for — the page draws it only for someone who may run that action
    on the document, and the route it links to asks the same."""
    return {
        "label": button.get("label"),
        "icon": button.get("icon"),
        "method": button.get("method"),
        "link": _FIELD_TOKEN.sub(
            lambda m: str(_value_from_serialized(sdata, m.group(1)) or ""), button["url"]),
    }
