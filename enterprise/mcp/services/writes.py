# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Creating, changing and acting — the half of MCP that leaves a mark.

Every one of these goes through the SAME function the browser goes through. That is the
whole design of this file, and it is worth saying why, because calling the ORM directly
would be shorter and would look equivalent:

  * `create_record`/`update_record` in the API layer strip fields nobody may write, expand
    relation command notation, replay a repeated `_client_uuid` instead of acting twice, and
    detect a concurrent edit against the version the caller last saw.
  * `delete_record` refuses a record with an approval pending, and distinguishes "no such
    record" from "belongs to a company you cannot see".
  * `execute_method` picks per-record versus whole-set dispatch from the method's own
    signature, refuses private methods, resolves a filter-shaped selection into ids, and
    runs the approval gate per record.

Reimplementing any of that here would mean two answers to one question, and the copy would
be the one that goes stale. An assistant retrying a call is also far likelier than a person
double-clicking a button, which makes the idempotency it inherits more valuable here than
where it was written.

Nothing in this file elevates. A tool call carries exactly the authority of the account
whose key was presented.
"""
import inspect

from fullfinity.engine.api import api as data_api
from fullfinity.engine.base import *
from fullfinity.engine.client_callable import client_callable_names
from fullfinity.engine.typed_confirmation import typed_confirmation_of
from fullfinity.engine.fields import field_label, field_labels
from fullfinity.engine.models import is_recordset_method
from fullfinity.engine.Q import Q

from . import results

class _BodyRequest:
    """Just enough of a request for the API functions to read a body from.

    They take a `Request` only to `await request.json()`. Constructing a real one would mean
    fabricating a scope, a receive channel and a client — none of which they look at — so
    this stands in for the one method they use, and any future use of a real attribute fails
    loudly here rather than silently doing the wrong thing.
    """

    def __init__(self, body: dict):
        self._body = body

    async def json(self):
        return self._body


def _writable_fields(model: str):
    """The registry, and the subset of it a write may name."""
    from fullfinity.engine.assistant.tools import _known_model

    return _known_model(model)


_SINGLE_RELATIONS = ("ManyToOne", "OneToOne")
_COLLECTIONS = ("OneToMany", "ManyToMany")


def _check_values(model: str, registry, values: dict, *, operation: str) -> None:
    """Refuse a write the model could not have meant, and say what would work.

    This runs before the API layer because the API layer's job is to be safe, not to be
    teachable: it drops an unwritable field silently, which is right for a form that could
    not have sent one and wrong for an assistant that guessed the name and needs to hear so.

    The choice check is the one that earns its place. Selection values are the words a person
    reads — "Draft", "As of Date" — and a model writing from memory produces "draft" every
    time. Stored as-is that is a state nothing matches; refused with the list, it is corrected
    on the next call.
    """
    unknown = [name for name in values if name not in registry]
    if unknown:
        raise UserError(t(
            "{model} has no field “{field}”. Call describe_model to see what it does have.",
            model=model, field=unknown[0],
        ))

    # What the API layer would drop without a word. Asked of the API's OWN stripper, on a
    # copy, so this cannot disagree with what the write actually keeps: an assistant that
    # sets a computed total, or the order's own number, is told so — rather than being told
    # "updated" about a change that was never applied.
    kept = dict(values)
    data_api._strip_uneditable_fields(get_model(model), kept, operation=operation)
    dropped = [name for name in values if name not in kept]
    if dropped:
        raise UserError(t(
            "Worked out or managed by the system, so not set directly: {fields}. "
            "Leave out what describe_model marks readonly.",
            fields=summarize_list(field_labels(get_model(model), dropped)),
        ))

    model_class = get_model(model)
    for name, value in values.items():
        info = registry[name]
        label = field_label(model_class, name)
        choices = info.get("choices")
        if choices and value is not None and value not in choices:
            raise UserError(t(
                "“{value}” is not one of the values {label} accepts. Use exactly one of: "
                "{options}.",
                value=value,
                label=label,
                options=", ".join(choices),
            ))

        target = info.get("related_model")
        if info["type"] in _SINGLE_RELATIONS and value is not None and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            # A guess like {"id": 85} or the customer's name reached the ORM as a raw
            # AttributeError / ValueError, which the assistant could not learn from.
            raise UserError(t(
                "{label} takes the id of a {target} record — a number such as 12, not an "
                "object or a name. Find it with search_records on {target}.",
                label=label, target=target,
            ))

        # Lines created or edited inside this write are writes too, to another model: the
        # same checks apply to their values, or a guess one level down fails as a crash.
        if info["type"] in _COLLECTIONS and isinstance(value, list) and target:
            for command in value:
                if not (isinstance(command, (list, tuple)) and command):
                    continue
                nested = None
                if command[0] == "create" and len(command) > 1:
                    nested, nested_operation = command[1], "create"
                elif command[0] == "edit" and len(command) > 2:
                    nested, nested_operation = command[2], "update"
                if isinstance(nested, dict):
                    _check_values(target, _writable_fields(target), nested,
                                  operation=nested_operation)


async def create_record(model: str, values: dict) -> dict:
    """Create one record and return it as it was stored."""
    registry = _writable_fields(model)
    _check_values(model, registry, values or {}, operation="create")
    created = await data_api.create_record(model, dict(values or {}))
    return {"model": model, "created": created}


async def update_record(model: str, record_id: int, values: dict) -> dict:
    """Change one record. Only the fields named are touched."""
    registry = _writable_fields(model)
    _check_values(model, registry, values or {}, operation="update")
    if not values:
        raise UserError(t("Say which fields to change."))
    updated = await data_api.update_record(model, int(record_id), dict(values))
    return {"model": model, "updated": updated}


async def delete_record(model: str, record_ids: list) -> dict:
    """Delete records by id. Ids only — never a filter."""
    _writable_fields(model)
    if not record_ids:
        raise UserError(t("Say which records to delete, by id."))

    deleted, refused = [], []
    for record_id in record_ids:
        try:
            await data_api.delete_record(model, int(record_id))
            deleted.append(int(record_id))
        except FullfinityError as e:
            refused.append({"id": int(record_id), "reason": str(e)})

    # Reported rather than raised: a partial delete is the normal outcome at any scale, and
    # an exception would say nothing about the ones that went through.
    return {
        "model": model,
        "deleted": deleted,
        "refused": refused,
        "message": t(
            "Deleted {done} of {asked}.", done=len(deleted), asked=len(record_ids),
        ),
    }


async def list_actions(model: str) -> dict:
    """What can be DONE with this model — its buttons, and its printable documents.

    Two things a schema cannot show. Confirming an order, posting an invoice and cancelling
    a transfer are not field writes; they are methods with consequences that reach other
    apps entirely, and the method's own docstring is the honest description of what happens.
    """
    registry = _writable_fields(model)   # first: it refuses an unknown model readably
    model_class = get_model(model)

    # A field's calculate/setter is a method by name, and it is machinery rather than
    # something to press. Read from the registry: the composed field objects are ORM
    # internals, and the registry is the supported way to ask what a model declares.
    machinery = {
        info.get(link) for info in registry.values() for link in ("calculate", "setter")
    } - {None}

    # Only what the endpoint would actually run for this account — the same answer
    # `run_action` gets from `/api/execute`, so an assistant is never offered a button that
    # is then refused (and is never shown a helper that is not a button at all).
    actions = []
    for name in sorted(await client_callable_names(model_class, model)):
        if name in machinery:
            continue
        # The name comes from the declared set, so the lookup is unavoidably dynamic.
        attribute = getattr(model_class, name)
        doc = (inspect.getdoc(attribute) or "").strip()
        actions.append({
            "action": name,
            # The first paragraph: the rest of a docstring is written for whoever maintains
            # the method, not for whoever is deciding whether to press it.
            "about": doc.split("\n\n")[0] if doc else None,
            # Whether it wants a selection, and how it treats one. Read from the signature
            # by the same helper the dispatcher uses, so the two cannot disagree.
            "applies_to": "the whole selection at once" if is_recordset_method(model_class, name)
                          else "each record in turn",
        })

    reports = []
    ReportAction = get_model("ReportAction")
    for report in await ReportAction.filter(Q(model__name=model)).all():
        reports.append({"report": report.name, "id": report.id})

    return {"model": model, "actions": actions, "reports": reports}


async def run_action(model: str, action: str, record_ids: list = None,
                     inputs: dict = None) -> dict:
    """Press a button, as the account this connection authenticated as.

    The outcome is translated rather than passed through — most importantly, a method that
    answers with a wizard has NOT run, and says so.
    """
    _writable_fields(model)   # an unknown model is refused readably, not as an engine error

    # Asked here so a wrong name is answered with the right ones. Seen live: `action_post`
    # on an invoice, whose button is `post` — the endpoint's refusal reached the assistant
    # as "could not be completed", which teaches nothing. The set is the endpoint's own
    # (the same one list_actions offers), and naming all of it is the answer: it is bounded
    # by code, not by data.
    callable_here = sorted(await client_callable_names(get_model(model), model))
    if action not in callable_here:
        raise UserError(t(
            "{model} has no action “{action}” this account can run. Its actions: {actions}.",
            model=model, action=action, actions=", ".join(callable_here) or t("none"),
        ))

    # An action that cannot be undone runs only after a PERSON types its confirmation
    # (`@Model.type_to_confirm`). An assistant cannot type on someone's behalf, and the
    # endpoint would only answer with the challenge — so say so plainly instead.
    if typed_confirmation_of(get_model(model), action) is not None:
        raise UserError(t(
            "“{action}” cannot be undone, so it runs only after a person types a confirmation "
            "in the app. Ask them to run it there.",
            action=action,
        ))

    body = {
        "ids": list(record_ids) if record_ids else None,
        "request_body": {"inputs": inputs or {}, "context": {}},
    }
    if record_ids:
        body["request_body"]["context"] = {
            "active_ids": [int(i) for i in record_ids],
            "active_model": model,
        }

    outcome = await data_api.execute_method(model, action, _BodyRequest(body))

    # A report action is answered with the document itself rather than a descriptor — the
    # endpoint renders it inline to save a round trip, so what comes back is a Response.
    if not isinstance(outcome, dict):
        return {
            "status": "done",
            "message": t("This produced a document. Ask for it with render_report."),
        }

    answer = results.translate(outcome.get("result"), model=model, method=action)
    if answer["status"] == "needs_input":
        answer = await results.with_opening_values(answer, outcome.get("result"))
    return answer


async def render_report(model: str, report: str, record_ids: list) -> dict:
    """Produce a document for some records, as bytes the assistant can hand over.

    Named rather than numbered: an id means nothing to a model reading `list_actions`, and
    the name is what a person asked for ("send me the invoice").
    """
    from fullfinity.engine.reports import generate_pdf_bytes

    if not record_ids:
        raise UserError(t("Say which records to produce the document for."))

    ReportAction = get_model("ReportAction")
    action = await ReportAction.filter(Q(model__name=model) & Q(name=report)).first()
    if not action:
        available = await ReportAction.filter(Q(model__name=model)).all()
        raise UserError(t(
            "There is no “{report}” for {model}. Available: {options}.",
            report=report, model=model,
            options=summarize_list([r.name for r in available]) or t("none"),
        ))

    content, filename, media_type = await generate_pdf_bytes(
        report_id=action.id,
        model=model,
        instance_ids=[int(i) for i in record_ids],
    )
    return {
        "filename": filename,
        "mime_type": media_type,
        "content": content,
    }
