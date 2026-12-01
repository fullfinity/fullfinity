# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Turning what an action returns into something an assistant can act on.

A button's return value is an instruction to a screen — open this wizard, show this toast,
reload that list. Handed to an assistant verbatim it is a JSON blob with no obvious meaning,
and the most important case is silently the worst: a method that returns a wizard has not
finished, it has asked a question, and an assistant that reads `{"type": "wizard"}` as
success will report the job done and move on.

So every shape is translated into two things: prose the assistant can repeat to a person,
and, where the action is not actually over, what it still needs.
"""
from fullfinity.engine.base import *


def _wizard_fields(model_name: str) -> list[dict]:
    """What a wizard is asking for, as fields rather than a screen.

    Read from the registry rather than the wizard's view: the view is a layout, and an
    assistant needs the questions, not where they sit on a form.
    """
    from fullfinity.engine.middleware import get_registry

    from fullfinity.engine.api.api import _strip_uneditable_fields

    try:
        registry = get_registry(model_name)
    except (ORMError, ConfigurationError):
        return []

    # A question is a field an answer can be written to. Asked of the write API's own
    # stripper, so the list is exactly what `inputs` can carry: bookkeeping columns
    # (created/updated stamps, the identifier), ids, computes and read-only fields used to be
    # listed as questions, and an assistant asked the person for a "Created Date".
    answerable = {name: None for name in registry}
    _strip_uneditable_fields(get_model(model_name), answerable, operation="update")

    fields = []
    for name, info in registry.items():
        if name not in answerable or name == "display_name":
            continue
        entry = {
            "field": name,
            "label": info.get("description") or name,
            "type": info["type"],
            "required": bool(info.get("required")),
        }
        if info.get("choices"):
            entry["choices"] = info["choices"]
        if info.get("related_model"):
            entry["relates_to"] = info["related_model"]
        if info.get("hint"):
            entry["about"] = info["hint"]
        fields.append(entry)
    return fields


def translate(result, *, model: str, method: str) -> dict:
    """One action's outcome, as an assistant should read it.

    Always returns `{"status": …}`. `done` means the action completed. `needs_input` means
    it asked a question and nothing has happened yet — the distinction the assistant has to
    get right, and the reason this function exists.
    """
    if result is None:
        # The overwhelmingly common case: a method that did its work and returned nothing.
        # Silence is success here, and saying so plainly is better than an empty object the
        # assistant has to interpret.
        return {"status": "done", "message": t("{method} completed.", method=method)}

    if not isinstance(result, dict):
        return {"status": "done", "result": result}

    kind = result.get("type")

    if kind == "notify":
        # `color` is the outcome the frontend reads; orange and red are the action telling
        # you it did less than you asked, which an assistant must not report as success.
        color = result.get("color") or "blue"
        return {
            "status": "done" if color in ("green", "blue") else "partial",
            "message": " — ".join(p for p in (result.get("title"), result.get("message")) if p),
            "severity": {"green": "success", "blue": "info",
                         "orange": "warning", "red": "error"}.get(color, "info"),
        }

    if kind in ("wizard", "wizard_update"):
        wizard_model = result.get("model") or ""
        return {
            "status": "needs_input",
            "message": t(
                "This did not run yet — it needs more information first: {title}",
                title=result.get("title") or wizard_model,
            ),
            "asks_for": {
                "model": wizard_model,
                "fields": _wizard_fields(wizard_model) if wizard_model else [],
                # What the opening action already supplied (the order a discount is for).
                # It travels to a form as context the assistant never sees, so without it
                # the assistant had to work out a value the action had already decided.
                "prefilled": {
                    key[len("default_"):]: value
                    for key, value in (result.get("ctx") or {}).items()
                    if key.startswith("default_")
                },
            },
            # Said explicitly because the shape of the recovery is not obvious: the answers
            # go to the WIZARD's own action, not back to the method that raised it.
            "how_to_answer": t(
                "Gather these, then call run_action on “{model}” — its action from "
                "list_actions — with the prefilled values and the answers as inputs. "
                "Prefilled values are what the form would open with; confirm any the "
                "person may want to change.",
                model=wizard_model,
            ),
        }

    if kind == "report":
        # The bytes are handled by the caller, which has the Response. Here we only name it.
        return {"status": "done", "message": t("A document was produced."), "document": True}

    if kind in ("url", "file_download"):
        return {
            "status": "done",
            "message": result.get("message") or t("This opens a link."),
            "url": result.get("url"),
        }

    if kind in ("close", "reload"):
        return {"status": "done", "message": t("{method} completed.", method=method)}

    if kind == "send_message":
        return {"status": "done", "message": t("A message was prepared for sending.")}

    if kind == "window_action":
        # A "view related" button is how an action tells you WHICH records it is about — the
        # delivery an order created, the bills a purchase raised. The payload names them by
        # `record_id` (one) or `global_filter` (several); this read a key nothing produces,
        # so every such answer said "a list of Transfer records" and never which.
        opened = result.get("model") or model
        record_id = result.get("record_id")
        if isinstance(record_id, int):
            return {
                "status": "done",
                "message": t(
                    "This opens {model} {record_id}. Read it with get_record.",
                    model=opened, record_id=record_id,
                ),
                "opens": {"model": opened, "record_id": record_id},
            }
        found = result.get("global_filter")
        found = str(found) if found else None
        return {
            "status": "done",
            "message": t(
                "This opens a list of {model} records. Search them with this filter.",
                model=opened,
            ) if found else t("This opens a list of {model} records.", model=opened),
            "opens": {"model": opened, "filter": found},
        }

    # An unrecognised shape is still an outcome. Passing it through beats inventing a
    # meaning for it, and the assistant can usually read a plain dict.
    return {"status": "done", "result": result}


async def with_opening_values(answer: dict, result: dict) -> dict:
    """Add what the wizard OPENS with to a `needs_input` answer's `prefilled`.

    A wizard's form is not empty when a person sees it: Record Payment opens with the amount
    still owed, today's date and the default payment method, worked out by the wizard
    itself. The context carries only what the opening action passed (the invoice), so an
    assistant was asked for an amount and a journal the form already knew — and had to
    guess them. Built by the same function the app opens a wizard with, so the two answers
    cannot differ. A relation is given as its id, ready to send back, with its name beside.
    """
    from fullfinity.engine.action_builder import transient_initial_values

    asks_for = answer["asks_for"]
    if not asks_for["model"]:
        return answer

    opening = await transient_initial_values(
        get_model(asks_for["model"]), (result or {}).get("ctx") or {},
    )
    prefilled = asks_for["prefilled"]
    names = {}
    for field in asks_for["fields"]:
        name = field["field"]
        value = opening.get(name)
        if name in prefilled or value in (None, "", []):
            continue
        if isinstance(value, dict) and "id" in value:
            names[name] = value.get("display_name")
            value = value["id"]
        elif isinstance(value, list) and all(isinstance(v, dict) and "id" in v for v in value):
            names[name] = [v.get("display_name") for v in value]
            value = _rows_as_commands(field.get("relates_to"), value)
        prefilled[name] = value
    if names:
        asks_for["prefilled_names"] = names
    return answer


def _saved(row) -> bool:
    return isinstance(row, dict) and isinstance(row.get("id"), int) and row["id"] > 0


def _rows_as_commands(child_model: str | None, rows: list) -> list:
    """A collection the wizard opened with, as the command list an answer sends back.

    Rows already stored are linked by id. Rows that exist only in the open form — the
    component lines a produce wizard proposes — have temporary ids that mean nothing on the
    next call; linking them was refused deep inside the action. They travel as `create`
    commands carrying their own values, which is what the form posts.
    """
    if all(_saved(row) for row in rows):
        return [["set", [row["id"] for row in rows]]]
    return [["create", _row_values(child_model, row)] for row in rows]


def _row_values(child_model: str | None, row: dict) -> dict:
    """One unsaved row's answerable values: relations as ids, unsaved references dropped."""
    from fullfinity.engine.api.api import _strip_uneditable_fields

    values = {}
    for key, value in row.items():
        if value is None or value == "" or key in ("id", "display_name"):
            continue
        if isinstance(value, dict):
            if not _saved(value):
                continue   # the unsaved wizard this row belongs to — the create links it
            value = value["id"]
        elif isinstance(value, list):
            if not value or not all(_saved(v) for v in value):
                continue
            value = [["set", [v["id"] for v in value]]]
        values[key] = value
    if child_model:
        _strip_uneditable_fields(get_model(child_model), values, operation="create")
    return values
