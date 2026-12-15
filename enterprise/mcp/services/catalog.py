# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What an assistant is offered, and what it is allowed to be offered.

**Why this is a fixed list.** A workspace holds hundreds of models, each with create, read,
update, delete, its own methods and its own documents — thousands of operations. Published
as a tool apiece that is a list no assistant can hold in its head and no client will render.
So the surface is small and constant, and the workspace is reached by DISCOVERY: ask what
kinds of record exist, ask what one looks like, then read or act on it by name. The same
answer the API reference arrived at for the same reason — one index, one thing loaded at a
time — reached here because the constraint is the same.

**Why the list is not the same for everyone.** A tool the caller's account could never use
is worse than a missing one: the assistant tries it, is refused, and reports to the person
waiting that the system is broken. So the catalogue is filtered by what the account actually
holds — an account with no create right anywhere is never shown `create_record`. This is
what makes a read-only connection expressible without inventing permissions for it: it is an
ordinary service account granted only reads, and the tool list simply follows.
"""
from fullfinity.engine.assistant import tools as assistant_tools
from fullfinity.engine.base import *

from . import reads, writes

# What an operation costs, in the vocabulary MCP clients read to decide what to auto-approve
# and what to put in front of a person first. Getting these right is the only say the server
# has in that decision, since approval happens on the client.
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False,
              "idempotentHint": True, "openWorldHint": False}
_WRITES = {"readOnlyHint": False, "destructiveHint": False,
           "idempotentHint": False, "openWorldHint": False}
_DESTROYS = {"readOnlyHint": False, "destructiveHint": True,
             "idempotentHint": False, "openWorldHint": False}

_MODEL_ARG = {"type": "string", "description": "A model name from list_models."}
_FILTER_ARG = {
    "type": "string",
    "description": (
        "A Q expression, e.g. Q(state='Confirmed') & Q(total__gt=5000). Combine with "
        "& and |. Lookups are field__op: gt, gte, lt, lte, in, nin, icontains, startswith. "
        "`uid` is this account's user id and `cid` its company. Values of a choice field are "
        "the exact words describe_model lists, capitals included."
    ),
}


# How a write names a related record. Said in the tool descriptions because nothing else
# tells an assistant: describe_model reports `lines` as a OneToMany of SaleOrderLine, and a
# reasonable guess (a plain list of line objects) is refused.
_RELATION_HELP = (
    "A ManyToOne field takes the related record's id (a number). A OneToMany or ManyToMany "
    "field takes a list of commands: [\"create\", {values}] adds a new related record "
    "(its values follow that model's describe_model), [\"edit\", id, {values}] changes one, "
    "[\"link\", [ids]] attaches existing records, [\"unlink\", [ids]] detaches them, "
    "[\"delete\", [ids]] removes them, [\"set\", [ids]] replaces the whole list, and "
    "[\"clear\"] empties it."
)


def _tool(name, title, description, properties, required=(), annotations=_READ_ONLY,
          needs=None):
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {"title": title, **annotations},
        # Stripped before the catalogue is served — see `available()`.
        "_needs": needs,
    }


TOOLS = [
    _tool(
        "whoami", "Who am I",
        "Which account this connection acts as, which company it acts for, and what it may "
        "do. Call this first: every count and total below is scoped to this account's "
        "access and this account's company, and nothing in a result says so.",
        {},
    ),
    _tool(
        "list_models", "List record types",
        "The kinds of record this workspace holds. Start here when you do not know what "
        "exists — a workspace only has the apps it has installed.",
        {},
    ),
    _tool(
        "describe_model", "Describe a record type",
        "The fields of one kind of record — name, type, label, the exact values any choice "
        "field accepts, and whether this account may create, change or delete it. Read this "
        "before filtering, grouping or writing.",
        {"model": _MODEL_ARG}, ["model"],
    ),
    _tool(
        "search_records", "Search records",
        "Records matching a filter, as this account is allowed to see them. Use it to "
        "establish facts you will state. For a count or a total use aggregate_records "
        "instead — this returns at most fifty rows and adding them up yourself is wrong on "
        "the fifty-first.",
        {
            "model": _MODEL_ARG,
            "filter": _FILTER_ARG,
            "fields": {"type": "array", "items": {"type": "string"},
                       "description": "Field names to return. Omit for all of them."},
            "order_by": {"type": "string", "description": "e.g. \"date DESC\""},
            "limit": {"type": "integer", "description": "Up to 50."},
        },
        ["model"],
    ),
    _tool(
        "get_record", "Read one record",
        "One record by its id. Not finding it may mean it does not exist, or that this "
        "account may not see it — the two are deliberately indistinguishable.",
        {"model": _MODEL_ARG, "record_id": {"type": "integer"},
         "fields": {"type": "array", "items": {"type": "string"}}},
        ["model", "record_id"],
    ),
    _tool(
        "aggregate_records", "Count and total",
        "Counts, sums and averages computed by the database and grouped however you ask. "
        "This is how to answer 'how many', 'how much' and 'by month' — correctly, over "
        "every matching record rather than the first page.",
        {
            "model": _MODEL_ARG,
            "filter": _FILTER_ARG,
            "group_by": {
                "type": "array", "items": {"type": "string"},
                "description": (
                    "Field names. Add ':month' (or day, week, quarter, year) to a date to "
                    "bucket it — \"date:month\". Omit to total everything at once."
                ),
            },
            "measures": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "operation": {"type": "string",
                                      "enum": ["count", "sum", "avg", "min", "max"]},
                        "field": {"type": "string",
                                  "description": "Required for everything except count."},
                    },
                    "required": ["operation"],
                    "additionalProperties": False,
                },
                "description": "Defaults to a plain count.",
            },
            "limit": {"type": "integer", "description": "Maximum groups to return."},
        },
        ["model"],
    ),
    _tool(
        "find_capability", "Find the right app",
        "Where a topic lives in this system: which apps cover it, whether they are installed, "
        "which settings govern it and what each is set to (a setting this account may not see "
        "is named with who can, never its value). Use it when a question is not about records "
        "— 'how do we handle landed costs' may be answered by an app that has not been added "
        "yet, and 'why can't I post this' by a lock date. Pass company_id for a question about "
        "a record that has a company: settings differ per company.",
        {"topic": {"type": "string"},
         "company_id": {"type": "integer",
                        "description": "The company of the record the question is about."}},
        ["topic"],
    ),
    _tool(
        "search_help", "Read the help center",
        "The help center's articles on a topic, with their text: how to DO something in the "
        "product, step by step, checked against its real screens. Use it for 'how do I…' "
        "questions, with find_capability, and take the steps and the button and menu names "
        "(marked **like this**) from the article rather than working them out from the "
        "records. `topic` is a few English words naming the feature or action. Never put a "
        "name, number, amount or email in it: the search runs on fullfinity.com.",
        {"topic": {"type": "string"}}, ["topic"],
        {"readOnlyHint": True, "destructiveHint": False,
         "idempotentHint": True, "openWorldHint": True},
    ),
    _tool(
        "list_actions", "List actions and documents",
        "What can be DONE with a kind of record — the buttons a person would press, and the "
        "documents it can produce. Confirming, posting and cancelling are not field writes, "
        "so they do not appear in describe_model.",
        {"model": _MODEL_ARG}, ["model"],
    ),
    _tool(
        "render_report", "Produce a document",
        "Render one of a record type's documents for some records, and return the file.",
        {"model": _MODEL_ARG,
         "report": {"type": "string", "description": "A report name from list_actions."},
         "record_ids": {"type": "array", "items": {"type": "integer"}}},
        ["model", "report", "record_ids"],
    ),
    _tool(
        "create_record", "Create a record",
        "Create one record. Field names and choice values must be exactly what "
        "describe_model reports; leave out fields it marks readonly. " + _RELATION_HELP +
        " Example — an order with two lines in one call: {\"contact\": 85, \"lines\": "
        "[[\"create\", {\"product_variant\": 1, \"quantity\": 3}], [\"create\", "
        "{\"product_variant\": 4, \"quantity\": 1}]]}.",
        {"model": _MODEL_ARG,
         "values": {"type": "object", "description": "Field name to value.",
                    "additionalProperties": True}},
        ["model", "values"], _WRITES, needs="create",
    ),
    _tool(
        "update_record", "Change a record",
        "Change one record. Only the fields named are touched; everything else is left "
        "alone. " + _RELATION_HELP + " Example — add a line to an order and change "
        "another's quantity: {\"lines\": [[\"create\", {\"product_variant\": 1, "
        "\"quantity\": 2}], [\"edit\", 17, {\"quantity\": 5}]]}.",
        {"model": _MODEL_ARG, "record_id": {"type": "integer"},
         "values": {"type": "object", "additionalProperties": True}},
        ["model", "record_id", "values"], _WRITES, needs="update",
    ),
    _tool(
        "delete_record", "Delete records",
        "Delete records by id. There is no undo. Ids only — a filter is deliberately not "
        "accepted here.",
        {"model": _MODEL_ARG,
         "record_ids": {"type": "array", "items": {"type": "integer"}}},
        ["model", "record_ids"], _DESTROYS, needs="delete",
    ),
    _tool(
        "run_action", "Run an action",
        "Press one of the buttons list_actions reports. An action can reach well beyond the "
        "record it is called on — confirming an order may raise a delivery, a purchase and an "
        "invoice. If the answer says it needs input, nothing has happened yet.",
        {"model": _MODEL_ARG,
         "action": {"type": "string", "description": "An action name from list_actions."},
         "record_ids": {"type": "array", "items": {"type": "integer"},
                        "description": "Omit only for an action that needs no selection."},
         "inputs": {"type": "object", "additionalProperties": True,
                    "description": "Answers to a wizard this action asked for earlier."}},
        ["model", "action"],
        {"readOnlyHint": False, "destructiveHint": False,
         "idempotentHint": False, "openWorldHint": True},
        needs="update",
    ),
]

DISPATCH = {
    "whoami": reads.whoami,
    "list_models": assistant_tools.list_models,
    "describe_model": reads.describe_model,
    "search_records": assistant_tools.query_records,
    "get_record": assistant_tools.get_record,
    "aggregate_records": reads.aggregate_records,
    "find_capability": assistant_tools.find_capability,
    "search_help": assistant_tools.search_help,
    "list_actions": writes.list_actions,
    "render_report": writes.render_report,
    "create_record": writes.create_record,
    "update_record": writes.update_record,
    "delete_record": writes.delete_record,
    "run_action": writes.run_action,
}

# Which model a tool's first argument names, so activity can be logged against it without
# every handler having to report it.
_MODEL_ARG_NAME = "model"


async def available() -> list[dict]:
    """The catalogue this account should see, with the internal keys removed.

    One capability probe for the whole list rather than one per tool: the answer is the same
    for all of them and it walks the model registry to reach it.
    """
    held = await reads._capability_summary()
    return [
        {key: value for key, value in tool.items() if not key.startswith("_")}
        for tool in TOOLS
        if tool["_needs"] is None or held.get(tool["_needs"])
    ]


def handler(name: str):
    """The function behind a tool name, or None."""
    return DISPATCH.get(name)


# The JSON Schema keywords `argument_problem` enforces. The tool schemas are written here, by
# us, in this subset — and `test_catalog` pins that no schema uses a keyword outside it, so a
# constraint added to a schema cannot be advertised to clients and then silently not checked.
SCHEMA_KEYWORDS = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "enum", "description",
})

_JSON_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    # bool is an int in Python and never one in JSON.
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
}


def _schema_problem(schema: dict, value, path: str):
    expected = schema.get("type")
    if expected and not _JSON_TYPES[expected](value):
        return f"{path} must be {'an' if expected[0] in 'aeiou' else 'a'} {expected}."
    if "enum" in schema and value not in schema["enum"]:
        return f"{path} must be one of: {', '.join(map(str, schema['enum']))}."
    if expected == "array" and "items" in schema:
        for index, item in enumerate(value):
            problem = _schema_problem(schema["items"], item, f"{path}[{index}]")
            if problem:
                return problem
    if expected == "object":
        properties = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                return f"{path} is missing “{key}”."
        for key, item in value.items():
            if key in properties:
                problem = _schema_problem(properties[key], item, f"{path}.{key}")
                if problem:
                    return problem
            elif schema.get("additionalProperties") is False:
                return f"{path} takes no “{key}”. It takes: {', '.join(properties) or 'nothing'}."
    return None


def argument_problem(name: str, arguments: dict):
    """What is wrong with these arguments for this tool, as a sentence — or None.

    The server advertises an `inputSchema` per tool; a client is not obliged to honour it,
    and an assistant composing arguments gets them wrong routinely (a measure as the string
    "amount_total:sum" instead of `{operation, field}`). Unchecked, such a call fails deep
    inside the handler and is reported as a system failure the assistant cannot learn from.
    Checked here, it is told which argument is wrong and what shape it takes.
    """
    for tool in TOOLS:
        if tool["name"] == name:
            return _schema_problem(tool["inputSchema"], arguments, "arguments")
    return None


def needs(name: str):
    """The operation a tool requires, or None if it only reads.

    Two checks are built on this, and they answer different questions. The catalogue asks
    whether this connection can do the operation ANYWHERE — a reading connection is offered
    no way to write at all. The per-call check asks whether it can do it to the model it
    just named, which is the question that actually protects a record.

    Both are needed because neither alone is honest. Every internal account can create a
    message, an attachment and an activity — that is what working in the product means — so
    a catalogue gate on its own would offer `create_record` to an account that may not
    create a single business record. And a per-call check on its own would advertise writing
    to a connection deliberately granted none.
    """
    for tool in TOOLS:
        if tool["name"] == name:
            return tool["_needs"]
    return None
