# SPDX-License-Identifier: Apache-2.0
"""Every role, every screen it can reach, every button it is shown — pressed and rolled back.

What a person sees is decided in many places at once: menu groups, model ACLs, record rules,
view composition, `visible:` rules on buttons, a method's own checks. Each is tested on its
own; nothing tested that they AGREE — that a menu a role is given opens, that its list loads,
that its records open, and that a button put in front of the role does something other than
crash or refuse. Disagreement there is silent until a customer clicks.

For each security group, as a user holding it (plus the ordinary internal user type every
staff login has):

1. the navigation menu the app would draw for them;
2. every leaf menu's action, its List/Kanban rows, and a blank New form wherever the role
   may create — and the same for every `settingsLink` on the settings form the role's menus
   reach, since reference data (stages, types, plans, teams) has no menu of its own;
3. its Form on one record per state the screen holds — the values of the state bar the form
   draws (an invoice's Draft/Posted/Cancelled × its payment status);
4. every `actionButton` on each of those Forms whose `visible:` rule holds for the record —
   pressed through `/api/execute` as the client presses it, inside a savepoint that is
   always undone. A button that opens a dialog (Register Payment) has the dialog opened
   and each of its buttons pressed with the values it opens with — a user accepting it
   unchanged. A required field that opens empty is answered as a user would answer it —
   the first choice, the first record its picker offers, a word, one, today; a dialog with
   a field no such answer fits is counted, not pressed, as the app will not submit it
   either;
5. and the WORKFLOW from there: when a press moves the record into a state this screen has
   not been opened in (Post turns a Draft into Posted), the Form is opened again in that
   state and its buttons pressed in turn, still inside the press's savepoint — up to
   `_WALK_DEPTH` presses deep. Most buttons exist only in some states, so this is what
   reaches them without anyone writing a record in each state.

A record a BRIDGE module's demo data creates is opened too, whatever its state. A bridge does
its work on records that look like any other (an order is a Quote whether or not it sells an
event ticket), so "one record per state" would open the first quote and never the one whose
confirmation runs the bridge — which is how "a salesperson cannot confirm a ticket order"
passed the crawl. The bridge's demo is its worked example; the crawl presses its buttons.

The List/Kanban's own buttons are pressed too: each row action (`inlineButton`, a `button`
column) on the first row it is offered for, and each toolbar action on the rows shown —
ticked together, then one at a time if the action declines the mix. So are the row buttons of
the line tables a Form embeds (an order's lines, a manufacturing order's work orders, a
payslip's lines) and the row actions of its linked-records panels (an invoice's outstanding
credits → Apply Credit): each on the first line it is shown for, followed into the parent's
next state like the Form's own buttons.

The Form's quick links (`linkButton`s that call a method) are pressed too, and whatever a
press OPENS — the list behind a quick link, the record a button jumps to — is loaded as the
role, as the app loads it: a link to records the role may not read is a finding.

Two checks on what a role is SHOWN, not only on what works when pressed:

- **The main action.** A button marked `primary` (Confirm, Post, Validate) is what the record
  is waiting for. A role that may edit the record and is not shown it — while a user who sees
  everything is — has lost it to something nobody declared: a `visible:` rule reading a field
  the role cannot read, a calculated flag. A finding. A button that NAMES its `groups` is
  hidden on purpose (an approval only a manager gives); those are listed in the report instead.
- **`_MUST_SEE`** — the buttons the money and fulfilment screens cannot work without (record a
  payment, issue a credit note, invoice an order, validate a delivery), each of which the role
  must be shown on some record it opens. The main-action rule covers every app; this covers
  the secondary buttons that matter most.

`ROLE_CRAWL_REPORT=<path>` also lists the buttons each role is denied by `groups` on records it
may edit — for a person to confirm each is deliberate — and, per model, the states no record reached: no button
leads there and no demo record is in it (a payment arriving, a date passing), so the
buttons of those states were never pressed. `ROLE_CRAWL_VERBOSE=1` prints every business
refusal — to see why a state was not reached.
The empty-screen check runs only on a full install (`testing.FULL_INSTALL`): on `--module a,b`
the demo data that fills a screen may come from a module that was not installed.

A finding is a crash anywhere, an "access denied" on a screen or button the role was given, or
an error a press LOGGED with its traceback and carried on past — code that catches its own
failure returns normally, so the button looks fine while the step it owed did not happen.
A business refusal (`UserError`, `ValidationError`) is a button doing its job.

Run with:
    ./fullfinity-server -c config.yaml test --module <apps> -k RoleCrawl --verbose
"""
import json
import logging
import os
import re
import traceback
from pathlib import Path
from urllib.parse import quote

import yaml

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.api.api import (
    QueryPayload,
    _get_wizard_metadata,
    build_record_payload,
    describe_record_result,
    execute_method,
    perform_ui_effect,
    record_in_action_result,
    run_model_query,
)
from fullfinity.engine.base import elevate, get_model, serialize
from fullfinity.engine.fields import (
    Char, Date, Datetime, Float, Integer, ManyToMany, ManyToOne, Monetary, Selection, Text,
)
from fullfinity.engine.q_expression_utils import eval_client_q
from fullfinity.engine.exceptions import AccessError, AccessRuleError, UserError, ValidationError
from fullfinity.engine.q_expression_utils import evaluate_parsed_q, parse_q_expression
from fullfinity.engine.context import env_ctx
from fullfinity.engine.numbering import take_owed_numbers
from fullfinity.engine.savepoint import savepoint
from fullfinity.engine.typed_confirmation import TYPED_CONFIRMATION_HEADER, TYPED_CONFIRMATION_STATUS
from fullfinity.engine import testing
from fullfinity.engine.testing import TestCase

# Roles that are not staff: they never see the back office, so they have no menu to crawl.
_NOT_STAFF = frozenset({"core_portal", "core_public"})
_LIST_TYPES = ("List", "Kanban")
# Buttons that install or remove MODULES. Their work is not confined to the database — the
# running process recomposes its models — so a savepoint cannot undo them, and pressing one
# leaves the rest of the crawl querying columns that were rolled back. They are covered by the
# module lifecycle tests instead.
_MODULE_OPERATION_MODELS = frozenset({"Module", "Integration", "WebsiteTheme"})
_LIST_LIMIT = 5
# Buttons behind a settings-form link that the crawl found refusing a role the link is shown
# to, when it began following those links. Each is a real finding waiting on a decision about
# who may do it, so it is a BACKLOG: it may only shrink. Keyed (link action, Model.method);
# an entry no longer hit on a full install is reported, so a fixed one leaves the list.
_SETTINGS_LINK_BACKLOG = frozenset()
# ROLE_CRAWL_VERBOSE=1 prints every business refusal — to see why a state was not reached.
_VERBOSE = bool(os.environ.get("ROLE_CRAWL_VERBOSE"))
# How many rows a screen is sampled from when picking one per state, and how many states
# (combinations of the state bar's values) are opened per screen.
_STATE_SAMPLE = 500
_STATES_PER_SCREEN = 10
# How many presses deep a workflow is followed from a record (Draft → Post → Register
# Payment → …). Each step only continues into a state the screen has not been opened in.
_WALK_DEPTH = 4
# How many dialogs deep a press is followed (a dialog whose button opens another).
_DIALOG_DEPTH = 2

# What each role must be SHOWN, on at least one record of the screens it is given: the buttons
# the money and fulfilment screens cannot work without. A button here that a change hides from
# the role — a `groups` added, a `visible:` rule tightened, a field it reads gated — fails the
# crawl, where it would otherwise disappear without an error anywhere. Checked only for the
# roles crawled (a `--module` run without the app skips its entries).
_MUST_SEE = {
    "invoicing_user": {
        # Post, Record Payment, Send, Credit Note / Refund, Reset to Draft
        "FinancialDocument": ("post", "action_record_payment", "action_send_invoice",
                              "action_create_reversal", "reset"),
    },
    "sales_user_group": {
        "SaleOrder": ("action_confirm", "action_send", "action_create_invoice"),
    },
    "inventory_user_group": {
        # Validate (a receipt is received, a delivery shipped), Return
        "Transfer": ("action_validate", "action_create_return"),
        "ScrapOrder": ("action_validate",),
    },
}

# Screens a fresh demo install legitimately shows EMPTY to every role — the business has to do
# something before a row exists. Everything else must have demo data: a screen with no rows is
# a screen the crawl opened and tested nothing on (its rows' calculated fields, its Form, its
# buttons), and the one a person trying the demo sees as broken. Shipped as: Scrap Orders
# failed for every role once one order was scrapped, and no crawl had ever drawn a row of it.
# menu action identifier -> why it is empty.
_EMPTY_OK = {
    "bank_feed_connection_action": "a connection is the customer's own bank login",
    "identity_provider_action": "single sign-on is the customer's own identity provider",
    "inventory_dead_stock_action": "stock counts as dead after sitting unmoved for 180 days",
    "website_redirect_action": "a redirect is made when a published page's address changes",
    "currency_revaluation_action": "a revaluation is made when a period is closed",
    "payment_batch_action": "a batch is made from posted vendor payments paid by bank file",
    "bank_account_action": "bank accounts are entered per vendor, and for the company's own bank",
    "background_job_action": "a job is queued by work that runs in the background, never by install",
    "dev_custom_models_action": "a custom model is one an administrator defines; demo data would "
                                "create a real table in every demo database",
}

# Main actions hidden from a role that may edit the record, for a reason `groups` cannot state —
# the record decides, not the role (only the employee's own manager approves their leave).
# (model, method) -> why.
_MAIN_ACTION_EXEMPT = {}


class _Request:
    """What a controller reads off a request: its JSON body."""

    def __init__(self, body=None):
        self._body = body or {}
        self.query_params = {}
        self.headers = {}
        self.cookies = {}

    async def json(self):
        return self._body


def _repo_path(filename):
    """`fullfinity/engine/x.py` / `custom/app/y.py` — the path from the repo root."""
    for root in ("/fullfinity/", "/custom/"):
        if root in filename:
            return root.strip("/") + "/" + filename.split(root, 1)[1]
    return filename


# The test harness refuses a real client for an outside service (an AI model, a carrier) and
# says so with this. A button that calls out is not crawlable here — it is counted, not failed.
_OUTSIDE_CALL = "A test constructed a real"


def _forget_owed_numbers(env):
    """A press that was refused rolled its writes back; whatever it owed is owed by nothing."""
    env._pending_numbers.clear()
    env._numbering_copies.clear()
    env._after_numbering.clear()


class _LoggedErrors(logging.Handler):
    """Every error logged WITH a traceback while one button is pressed.

    A press that raises is a finding, but code that catches its own failure, logs it and
    carries on returns normally — the button looks fine while the step it owed quietly did not
    happen. Confirming an auto-charging subscription as a manager without payment rights
    logged "Payment-failed email … failed" and the customer was never told; the crawl saw a
    successful press. So what a press LOGS counts as much as what it raises."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.records = []

    def emit(self, record):
        if record.exc_info and record.exc_info[1] is not None:
            self.records.append(record)


class _Undo(Exception):
    """Raised inside a savepoint to undo a button press that succeeded."""


def _settings_links(arch):
    """`(action identifier, label)` for every `settingsLink` in a composed Configuration form.

    Reference data — stages, types, plans, teams — is reached ONLY through these links (an
    app has no Setup submenu), so a screen behind one is a screen like any menu's."""
    out = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "settingsLink":
                props = node.get("properties") or {}
                if props.get("action"):
                    out.append((props["action"], props.get("label") or props["action"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(arch)
    return out


def _leaf_actions(menus, trail=()):
    """Each menu that opens something, with the labels of the menus above it."""
    for item in menus:
        path = trail + (item.get("label") or "?",)
        if item.get("action"):
            yield item, " › ".join(path)
        yield from _leaf_actions(item.get("links") or [], path)



def _buttons(arch, held):
    """(method, visible) for each actionButton a Form draws for a user holding `held` — the
    app hides a button whose `groups` the user lacks, so the crawl does not press it.

    The ROOT of the arch only: that is where a Form's buttons live. Deeper nodes include
    embedded views of OTHER models (a BOM form's documents), whose buttons belong to them."""
    for node in (arch if isinstance(arch, list) else [arch]):
        if not isinstance(node, dict):
            continue
        if str(node.get("type", "")).lower() != "actionbutton":
            continue
        props = node.get("properties") or {}
        groups = props.get("groups")
        if groups and not held.intersection(groups):
            continue
        method = props.get("method") or node.get("method")
        if isinstance(method, str) and method:
            yield method, props.get("visible", node.get("visible"))


def _list_buttons(arch, held):
    """(kind, method, visible, instance) for each button a List/Kanban draws for `held`:
    toolbar `actionButton`s at the root run on the ticked rows ("selection"); `inlineButton`
    (a row's ⋮ menu) and `button` (a button column) inside `content` run on one row ("row").
    Nested field nodes are not descended into — an embedded view's buttons are its own."""
    def allowed(props):
        groups = props.get("groups")
        return not groups or held.intersection(groups)

    def walk_content(nodes):
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            kind = str(node.get("type", "")).lower()
            props = node.get("properties") or {}
            if kind in ("inlinebutton", "button"):
                method = props.get("method") or node.get("method")
                if isinstance(method, str) and method and allowed(props):
                    yield "row", method, props.get("visible", node.get("visible")), None
            elif kind != "field":
                yield from walk_content(node.get("content"))

    for node in (arch if isinstance(arch, list) else [arch]):
        if not isinstance(node, dict):
            continue
        kind = str(node.get("type", "")).lower()
        props = node.get("properties") or {}
        if kind == "actionbutton":
            method = props.get("method") or node.get("method")
            if isinstance(method, str) and method and allowed(props):
                yield "selection", method, props.get("visible", node.get("visible")), props.get("instance")
        else:
            yield from walk_content(node.get("content"))


def _embedded_lists(arch):
    """(field name, line model, composed List view) for each line table a Form embeds — a
    `field` whose composition attached a List view of another model. Not descended into: a
    line table's own embedded tables are a level the Form does not draw rows of."""
    def walk(node):
        if isinstance(node, list):
            for item in node:
                yield from walk(item)
            return
        if not isinstance(node, dict):
            return
        props = node.get("properties") or {}
        if str(node.get("type", "")).lower() == "field" and node.get("name"):
            listing = next((v for v in props.get("views") or []
                            if isinstance(v, dict) and v.get("type") == "List"), None)
            if listing is not None and props.get("model"):
                yield node["name"], props["model"], listing
            return
        for child in node.values():
            if isinstance(child, (list, dict)):
                yield from walk(child)

    yield from walk(arch)


def _link_buttons(arch, held):
    """(method, visible) for each quick link a Form draws for `held` — a `linkButton` that calls
    a method (the rest only display a figure). At the root of the arch, where they live."""
    for node in (arch if isinstance(arch, list) else [arch]):
        if not isinstance(node, dict) or str(node.get("type", "")).lower() != "linkbutton":
            continue
        props = node.get("properties") or {}
        groups = props.get("groups")
        if groups and not held.intersection(groups):
            continue
        method = props.get("method")
        if isinstance(method, str) and method:
            yield method, props.get("visible")


def _every_button(arch):
    """(method, properties) for every actionButton at the root of a Form, whoever it is for."""
    for node in (arch if isinstance(arch, list) else [arch]):
        if not isinstance(node, dict) or str(node.get("type", "")).lower() != "actionbutton":
            continue
        props = node.get("properties") or {}
        method = props.get("method") or node.get("method")
        if isinstance(method, str) and method:
            yield method, {**props, "visible": props.get("visible", node.get("visible"))}


def _opens_screen(result):
    """Whether a press's result is a screen the app navigates to (a window action)."""
    return (isinstance(result, dict) and isinstance(result.get("model"), str)
            and isinstance(result.get("views"), list) and result.get("type") != "wizard")


def _data_method(action, listing):
    """The method a computed screen draws its rows from (`data_method`), or None for a screen
    of records. The app calls it instead of querying, so the crawl must too: querying the
    screen's model (often transient, often with no read grant) is a request the app never sends."""
    ctx = action.get("ctx") or {}
    method = ctx.get("data_method")
    if not method and listing is not None:
        arch = listing.get("arch")
        method = arch.get("data_method") if isinstance(arch, dict) else None
    return method if isinstance(method, str) and method else None


def _data_method_params(model, method, ctx):
    """The action context, as the view sends it: the method's keyword arguments. Only those it
    accepts, unless it takes any (`**_`)."""
    import inspect

    function = inspect.getattr_static(get_model(model), method, None)
    function = getattr(function, "__func__", function)
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return {}
    params = dict(ctx or {})
    params.pop("data_method", None)
    if any(p.kind is p.VAR_KEYWORD for p in signature.parameters.values()):
        return params
    return {k: v for k, v in params.items() if k in signature.parameters}


def _row_actions(arch, held):
    """(field name, method, visible) for each `rowActions` entry a Form's linked-records panel
    draws (an invoice's outstanding credits → Apply Credit). The panel runs it on the PARENT
    record, naming the row it was pressed on."""
    def walk(node):
        if isinstance(node, list):
            for item in node:
                yield from walk(item)
            return
        if not isinstance(node, dict):
            return
        props = node.get("properties") or {}
        if str(node.get("type", "")).lower() == "field" and node.get("name"):
            groups = props.get("groups")
            if groups and not held.intersection(groups):
                return
            for entry in props.get("rowActions") or []:
                if isinstance(entry, dict) and isinstance(entry.get("method"), str):
                    yield node["name"], entry["method"], entry.get("visible")
            return
        for child in node.values():
            if isinstance(child, (list, dict)):
                yield from walk(child)

    yield from walk(arch)


def _dialog_buttons(arch, held):
    """(method, visible) for each button a dialog draws: its `footer` buttons and any
    root-level actionButtons. A footer entry without a method (Cancel) closes the dialog."""
    yield from _buttons(arch, held)
    for node in (arch if isinstance(arch, list) else [arch]):
        if not isinstance(node, dict) or str(node.get("type", "")).lower() != "footer":
            continue
        entries = node.get("buttons") or (node.get("properties") or {}).get("buttons") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            groups = entry.get("groups")
            if groups and not held.intersection(groups):
                continue
            method = entry.get("method")
            if isinstance(method, str) and method:
                yield method, entry.get("visible")


def _field_nodes(arch):
    """Every `field` node of an arch, by name — where a view states its own picker scope."""
    found = {}

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if node.get("type") == "field" and node.get("name"):
                found.setdefault(node["name"], node)
            for child in node.values():
                if isinstance(child, (list, dict)):
                    walk(child)

    walk(arch)
    return found


async def _answer(model, name, node, inputs):
    """What a user would type into a required field left blank: the first choice, the first
    record the picker offers (scoped exactly as the picker is), a word, one, today. None when
    there is no honest answer — a picker offering nothing, a field shaped like nothing a user
    types."""
    from datetime import date, datetime, timezone

    field = model.get_fields().get(name)
    if field is None:
        return None
    if isinstance(field, Selection):
        return field.choices[0] if field.choices else None
    if isinstance(field, (ManyToOne, ManyToMany)):
        scope = ((node or {}).get("properties") or {}).get("filter") or field.filter
        filters = None
        if isinstance(scope, str) and scope:
            names = {}
            for key, value in inputs.items():
                names[key] = value.get("id") if isinstance(value, dict) else value
            try:
                filters = eval_client_q(scope, {**names, "self": type("Record", (), names)})
            except Exception:
                return None
        options = await get_model(field.related_model).name_search(term="", limit=1, filters=filters)
        if not options:
            return None
        picked = (await serialize(options))[0]
        return picked if isinstance(field, ManyToOne) else [picked]
    if isinstance(field, (Integer, Float, Monetary)):
        return 1
    if isinstance(field, Datetime):
        return datetime.now(timezone.utc).isoformat()
    if isinstance(field, Date):
        return date.today().isoformat()
    if isinstance(field, (Char, Text)):
        return "Role crawl"
    return None


def _shown(visible, record):
    """Whether a `visible:` rule holds for the serialized record, as the client decides it.
    None when the rule cannot be read here (a path the record does not carry)."""
    if visible is None or visible is True:
        return True
    if visible is False:
        return False
    if not isinstance(visible, str):
        return True
    try:
        parsed = parse_q_expression(visible)

        def value(path):
            current = record
            for part in path.split("__"):
                if isinstance(current, dict):
                    if part not in current:
                        raise KeyError(path)
                    current = current[part]
                else:
                    raise KeyError(path)
            if isinstance(current, dict) and "id" in current:
                return current["id"]
            return current

        return bool(evaluate_parsed_q(parsed, value))
    except Exception:
        return None


def _state_fields(arch, model_class):
    """The stored Selection fields a Form's state bar shows — what decides which of its
    buttons appear. A state bar on a computed, unstored field cannot be filtered on and is
    left out; so is a Boolean ribbon (archived), whose other value is rarely a workflow."""
    fields = model_class.get_fields()
    names = []
    for node in (arch if isinstance(arch, list) else [arch]):
        if not isinstance(node, dict) or str(node.get("type", "")).lower() != "statusbar":
            continue
        name = node.get("name")
        field = fields.get(name) if isinstance(name, str) else None
        if field is None or type(field).__name__ != "Selection" or not field.store:
            continue
        if name not in names:
            names.append(name)
    return names


def _state_of(row, state_fields):
    return tuple(
        (v.get("id") if isinstance(v, dict) else v)
        for v in (row.get(f) for f in state_fields)
    )


def _status(exc):
    if isinstance(exc, HTTPException):
        return exc.status_code
    return None


class TestRoleCrawl(TestCase):
    async def test_every_role_every_screen_every_button(self):
        from fullfinity.modules.core.routes.main import MainController

        groups = await get_model("Group").filter().order_by("identifier ASC").all()
        roles = [g.identifier for g in groups if g.identifier and g.identifier not in _NOT_STAFF]
        # ROLE_CRAWL_ROLES=a,b crawls just those — for following up one finding.
        only = {r for r in os.environ.get("ROLE_CRAWL_ROLES", "").split(",") if r}
        if only:
            roles = [r for r in roles if r in only]

        self._bridge_examples = await self._bridge_demo_identifiers()
        findings = []
        screens = {}
        stats = {"roles": 0, "screens": 0, "rows": 0, "forms": 0, "presses": 0, "new_forms": 0,
                 "dialogs": 0, "dialogs_filled": 0, "dialogs_needing_input": 0, "list_presses": 0,
                 "line_presses": 0, "refusals": 0,
                 "outside_calls": 0, "unread_rules": 0, "quick_links": 0, "opened": 0,
                 "main_actions_compared": 0, "own_records": 0, "settings_links": 0}
        # model -> state field -> values a record was opened in (by any role)
        self._states_reached = {}
        # menu action identifier -> the most rows any role was shown on its list
        self._screen_rows = {}
        # (role, model, method) for every button a role was shown on some record
        self._shown_buttons = set()
        # (role, model) -> {(method, groups)}: buttons `groups` denied a role that may edit
        self._group_hidden = {}

        backlog_hit = set()

        def found(role, where, exc):
            link = re.match(r"settings link '.*?' \(([\w]+)\) — .*?(\w+\.\w+) on ", where)
            if link and (link.group(1), link.group(2)) in _SETTINGS_LINK_BACKLOG:
                backlog_hit.add((link.group(1), link.group(2)))
                return
            if isinstance(exc, str):
                findings.append(f"[{role}] {where} — {exc}")
                return
            detail = f"{type(exc).__name__}: {exc}"
            # Where it happened, in our code: the last frames under the repo, not the library's.
            frames = [f for f in traceback.extract_tb(exc.__traceback__)
                      if "/fullfinity/" in f.filename or "/custom/" in f.filename]
            detail += "".join(f"\n    at {_repo_path(f.filename)}:{f.lineno} {f.name}" for f in frames[-8:])
            findings.append(f"[{role}] {where} — {detail}")

        for role in roles:
            stats["roles"] += 1
            async with self.act_as_role(role):
                # The role's own records are handed to it for its crawl, then taken back.
                try:
                    async with savepoint():
                        await self._give_own_records(stats)
                        await self._crawl_role(role, MainController, screens, stats, found)
                        raise _Undo()
                except _Undo:
                    pass

        for role, models in _MUST_SEE.items():
            if role not in roles:
                continue
            for model, methods in models.items():
                # A role can exist without the app these buttons belong to: CRM declares the
                # Sales user group too, so a run installing CRM alone has no sale order to show.
                if model not in self.env.model_registry:
                    continue
                for method in methods:
                    if (role, model, method) not in self._shown_buttons:
                        found(role, f"must-see button {model}.{method}",
                              "never shown on any record the role opened (see _MUST_SEE)")

        if not only and testing.FULL_INSTALL:
            for entry in sorted(_SETTINGS_LINK_BACKLOG - backlog_hit):
                found("every role", f"_SETTINGS_LINK_BACKLOG {entry}",
                      "no longer refused anyone — remove it from the backlog")

        # A narrowed run sees fewer rows than the roles that hold them.
        # Only on the whole product: a scoped install lacks the demo data other modules seed.
        if not only and testing.FULL_INSTALL:
            for screen in sorted(s for s, n in self._screen_rows.items() if n == 0):
                if screen not in _EMPTY_OK:
                    found("every role", f"screen '{screen}'",
                          "opened empty for every role — nothing on it was tested. Give it demo "
                          "data, or list it in _EMPTY_OK with why it is empty on a fresh install")

        # Who sees what, for a person to review: ROLE_CRAWL_REPORT=<path> writes it as Markdown.
        out = os.environ.get("ROLE_CRAWL_REPORT")
        if out:
            with open(out, "w", encoding="utf-8") as fh:
                fh.write("# Screens each role is offered\n\nGenerated by the role crawl on a fresh "
                         "install. A role here is a user holding that group plus the ordinary "
                         "staff user type.\n")
                for role in sorted(screens):
                    fh.write(f"\n## {role} ({len(screens[role])})\n\n")
                    fh.writelines(f"- {path}\n" for path in sorted(screens[role]))
                fh.write(self._group_hidden_report())
                fh.write(await self._unreached_states_report())
        report = json.dumps(stats)
        print(f"\nROLE CRAWL {report}\n" + "\n".join(findings))
        self.assertEqual(findings, [], f"{len(findings)} finding(s); crawl {report}")

    async def _crawl_role(self, role, MainController, screens, stats, found):
        try:
            menus = await MainController().load_navmenu(_Request())
        except Exception as exc:
            found(role, "navigation menu", exc)
            return
        seen_actions = set()
        settings_form = None
        screens[role] = [path for _menu, path in _leaf_actions(menus)]
        for menu, _path in _leaf_actions(menus):
            action_id = menu["action"]
            if action_id in seen_actions:
                continue
            seen_actions.add(action_id)
            where = f"menu '{menu.get('label')}' ({menu.get('action_identifier')})"
            try:
                action = await get_action(action_id)
            except Exception as exc:
                found(role, where, exc)
                continue
            stats["screens"] += 1
            if action.get("model") == "Configuration" and settings_form is None:
                settings_form = action
            await self._crawl_action(role, where, action, stats, found,
                                     menu.get("action_identifier") or str(action_id))

        # The settings form's Setup links, as this role is shown them (the form drops a
        # link whose model the role cannot read). Only for a role whose menus reach the
        # form — a link on a screen it is never offered is no screen of its own.
        if settings_form is None:
            return
        seen_links = set()
        for view in settings_form.get("views") or []:
            for identifier, label in _settings_links(view.get("arch")):
                if identifier in seen_links:
                    continue
                seen_links.add(identifier)
                where = f"settings link '{label}' ({identifier})"
                screens[role].append(f"Settings › {label}")
                try:
                    action = await get_action(identifier=identifier)
                except Exception as exc:
                    found(role, where, exc)
                    continue
                if not action or not action.get("model"):
                    found(role, where, "the link names an action that opens nothing")
                    continue
                stats["settings_links"] += 1
                await self._crawl_action(role, where, action, stats, found)

    async def _give_own_records(self, stats):
        """Make the acting role's user the owner of a spread of records wherever its record
        rules limit it to its OWN (a salesperson sees the orders they are the salesperson of).

        A person in that job has records of their own; the crawl's user is new and has none,
        so every screen behind such a rule opened empty and none of its buttons was ever
        pressed or checked. Only rules that name the user directly (`Q(user__id__eq=uid)`,
        `Q(organizer=uid)`) are satisfied this way; one reached through another record (an
        employee, a team) would need that record to exist for the user, and is left alone.
        Inside the role's savepoint: undone with the rest of its crawl."""
        import re

        env = self.env
        uid = env.user_id
        held = list((env.user_registry.get(uid) or {}).get("group_names", []))
        own = re.compile(r"^\s*Q\((\w+?)(?:__id)?(?:__eq)?=uid\)\s*$")
        with elevate():
            rules = await get_model("RecordRule").filter(
                read_perm=True, groups__identifier__in=held).all()
            done = set()
            for rule in rules:
                match = own.match(rule.rule or "")
                if match is None or (rule.model, match.group(1)) in done:
                    continue
                done.add((rule.model, match.group(1)))
                if rule.model not in env.model_registry:
                    continue
                model = get_model(rule.model)
                field = model.get_fields().get(match.group(1))
                if not isinstance(field, ManyToOne) or field.related_model != "User":
                    continue
                columns = ["id"] + (["state"] if isinstance(model.get_fields().get("state"), Selection) else [])
                rows = await model.filter().order_by("id ASC").limit(_STATE_SAMPLE).values(*columns).all()
                picked, per_state = [], {}
                for row in rows:
                    key = row.get("state")
                    if per_state.get(key, 0) >= 3:
                        continue
                    per_state[key] = per_state.get(key, 0) + 1
                    picked.append(row["id"])
                picked = picked[:30]
                # A bridge's worked example is the role's too — opened whatever its state (see
                # _bridge_example_ids), so it has to be one the role can see.
                examples = sorted(self._bridge_examples.get(rule.model, ()))
                if examples:
                    picked += [r["id"] for r in await model.filter(identifier__in=examples).values("id").all()
                               if r["id"] not in picked]
                for record_id in picked:
                    try:
                        async with savepoint():
                            await model.filter(id=record_id).update(**{match.group(1): uid})
                        stats["own_records"] += 1
                    except Exception:
                        pass  # a record its own rules will not hand over; others will do

    async def _open_new_form(self, role, where, model, action, form, stats, found):
        """Open a blank New form, as the app does for a role that may create here: the
        record's defaults through `/api/ui-effect/<model>` with `init_mode`, against the
        action's context. A crash in a model's defaults, or in an engine path that only a
        record with nothing in it takes, shows up here and nowhere else."""
        model_class = get_model(model)
        if (action.get("model_meta") or {}).get("transient") or not model_class.probe_access("create"):
            return
        body = {
            "init_mode": True,
            "vals": {},
            "field_name": None,
            "ctx": action.get("ctx") or {},
            "fields": list(form.get("fields") or []),
        }
        try:
            async with savepoint():
                await perform_ui_effect(_Request(body), model)
                raise _Undo()
        except _Undo:
            stats["new_forms"] += 1
        except Exception as exc:
            found(role, f"{where} — New {model}", exc)

    async def _crawl_action(self, role, where, action, stats, found, screen=None):
        model = action.get("model")
        views = action.get("views") or []
        if not model or not views or action.get("client_action"):
            return
        form = next((v for v in views if v.get("type") == "Form"), None)
        listing = next((v for v in views if v.get("type") in _LIST_TYPES), None)

        record_ids = []
        method = _data_method(action, listing)
        if method is not None:
            # A computed screen: its rows come from the method, in its own shape.
            try:
                async with savepoint():
                    await execute_method(model, method, request=_Request({
                        "ids": [], "request_body": _data_method_params(model, method, action.get("ctx"))}))
            except Exception as exc:
                found(role, f"{where} — {method} of {model}", exc)
            return
        if listing is not None:
            payload = QueryPayload(
                fields=list(listing.get("fields") or ["id"]),
                filter_str=action.get("global_filter") or None,
                limit=_LIST_LIMIT,
            )
            try:
                async with savepoint():
                    result = await run_model_query(model, payload)
                body = json.loads(bytes(result.body)) if hasattr(result, "body") else result
                rows = body.get("data") if isinstance(body, dict) else body
                rows = rows or []
                stats["rows"] += len(rows)
                rows = [r for r in rows if isinstance(r, dict) and r.get("id")]
                if screen:
                    self._screen_rows[screen] = max(self._screen_rows.get(screen, 0), len(rows))
                if rows:
                    record_ids = [(rows[0].get("id"), None)]
            except Exception as exc:
                rows = []
                found(role, f"{where} — {listing.get('type')} of {model}", exc)
            if rows and model not in _MODULE_OPERATION_MODELS:
                await self._press_list_buttons(role, where, model, listing, rows, stats, found)

        if form is not None:
            await self._open_new_form(role, where, model, action, form, stats, found)
        if form is None or not record_ids:
            return
        if model in _MODULE_OPERATION_MODELS:
            return
        state_fields = _state_fields(form.get("arch"), get_model(model))
        if state_fields:
            record_ids = await self._one_per_state(model, action, state_fields) or record_ids
        seen = set()
        for record_id, _state in record_ids:
            await self._crawl_record(role, where, model, form, record_id, f"#{record_id}",
                                     stats, found, state_fields, seen, 0)
        # A bridge's example gets a walk of its own: it shares its states with the records
        # above (a ticket quote is a Quote), so the shared `seen` would skip it unopened.
        picked = {record_id for record_id, _state in record_ids}
        for record_id in await self._bridge_example_ids(model, action):
            if record_id not in picked:
                await self._crawl_record(role, where, model, form, record_id, f"#{record_id}",
                                         stats, found, state_fields, set(), 0)

    async def _press_list_buttons(self, role, where, model, listing, rows, stats, found):
        """Press the buttons a List/Kanban offers: each row action on the first row it is
        offered for (its `visible` is per row), each toolbar action on the rows shown —
        dialogs followed, everything undone."""
        env = self.env
        held = set((env.user_registry.get(env.user_id) or {}).get("group_names", []))
        kind_name = listing.get("type")

        async def no_walk(_after):
            return None

        pressed = set()
        for kind, method, visible, instance in _list_buttons(listing.get("arch"), held):
            if (kind, method) in pressed:
                continue
            if kind == "row":
                row = next((r for r in rows if _shown(visible, r)), None)
                if row is None:
                    continue
                aims = [({"ids": [row["id"]]}, f"row #{row['id']}")]
            elif _shown(visible, {}) is False:
                continue
            elif instance is False:
                aims = [({}, "no selection")]
            else:
                # The rows shown, ticked together; refused (a mix the action rightly
                # declines — drafts among posted invoices), then each row alone, so the
                # action's real path is reached on a row it accepts.
                aims = [({"ids": [r["id"] for r in rows]}, f"{len(rows)} ticked rows")]
                if len(rows) > 1:
                    aims += [({"ids": [r["id"]]}, f"ticked row #{r['id']}") for r in rows]
            pressed.add((kind, method))
            for body, aim in aims:
                stats["list_presses"] += 1
                outcome = await self._press(
                    role, f"{where} — {kind_name} {kind} button {model}.{method} on {aim}",
                    model, method, body, method, no_walk, held, stats, found, 0,
                )
                if outcome != "refused":
                    break

    async def _bridge_demo_identifiers(self):
        """model -> the identifiers an installed bridge module's demo data creates."""
        from fullfinity.engine import affected_modules

        with elevate():
            installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
        repo_root = str(Path(__file__).resolve().parents[4])
        examples = {}
        for module in affected_modules.discover(repo_root).values():
            if not module.bridge or module.identifier not in installed:
                continue
            for path in sorted(Path(repo_root, module.path, "demo").glob("*.y*ml")):
                for entry in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
                    if isinstance(entry, dict) and entry.get("data_type") and entry.get("identifier"):
                        examples.setdefault(entry["data_type"], set()).add(entry["identifier"])
        return examples

    async def _bridge_example_ids(self, model, action):
        """The bridge demo records of `model` this screen shows the role."""
        identifiers = sorted(self._bridge_examples.get(model, ()))
        if not identifiers:
            return []
        wanted = f"Q(identifier__in={identifiers!r})"
        global_filter = action.get("global_filter")
        rows = await self._state_rows(model, [], f"({global_filter}) & {wanted}" if global_filter else wanted)
        return [row["id"] for row in rows if isinstance(row, dict) and row.get("id")]

    async def _one_per_state(self, model, action, state_fields):
        """The first record (as the role sees the screen) in each combination of the state
        bar's values — the records whose Forms show different buttons.

        Archived records too, as the screen's Archived filter lists them: a state a record
        is archived on reaching (a superseded bill of materials) is otherwise one no record
        is ever opened in, and its buttons are never pressed."""
        global_filter = action.get("global_filter") or None
        rows = await self._state_rows(model, state_fields, global_filter)
        if "active" in get_model(model).get_fields():
            archived = "Q(active=False)" if not global_filter else f"({global_filter}) & Q(active=False)"
            rows += await self._state_rows(model, state_fields, archived)
        candidates, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            state = _state_of(row, state_fields)
            if state in seen:
                continue
            seen.add(state)
            candidates.append((row.get("id"), state))
        # Every VALUE first, then combinations: with two state bars (a lead's stage and its
        # score band) the first few combinations are all one stage's, and a value only a
        # later record holds was never opened, however many records were in it.
        picked, values = [], set()
        for record_id, state in candidates:
            fresh = {(i, v) for i, v in enumerate(state)} - values
            if fresh:
                picked.append((record_id, state))
                values |= fresh
        for candidate in candidates:
            if len(picked) >= _STATES_PER_SCREEN:
                break
            if candidate not in picked:
                picked.append(candidate)
        return picked

    async def _state_rows(self, model, state_fields, filter_str):
        payload = QueryPayload(
            fields=["id"] + state_fields,
            filter_str=filter_str,
            limit=_STATE_SAMPLE,
            order_by=["id ASC"],
        )
        async with savepoint():
            result = await run_model_query(model, payload)
        body = json.loads(bytes(result.body)) if hasattr(result, "body") else result
        return list((body.get("data") if isinstance(body, dict) else body) or [])

    def _group_hidden_report(self):
        """Per role, the buttons its `groups` keep from it on records it may edit — each one a
        deliberate decision (an approval only a manager gives) or a mistake. For a person."""
        out = ["\n## Buttons kept from a role that may edit the record\n\n"
               "Hidden by the button's `groups`. Each should be deliberate.\n"]
        kept = {}
        for (role, model), buttons in self._group_hidden.items():
            for method, groups in buttons:
                kept.setdefault((model, method, groups), set()).add(role)
        for (model, method, groups), roles in sorted(kept.items()):
            out.append(f"- {model}.{method} — for {', '.join(groups)}; kept from "
                       f"{', '.join(sorted(roles))}")
        if len(out) == 1:
            out.append("\nNone.")
        return "\n".join(out) + "\n"

    async def _unreached_states_report(self):
        """Per model, the state-bar values no record was opened in — neither a demo record
        nor any button press reached them, so the buttons they show were never pressed."""
        lines = []
        for model in sorted(self._states_reached):
            fields = get_model(model).get_fields()
            for name, values in sorted(self._states_reached[model].items()):
                missing = [c for c in fields[name].choices if c not in values]
                if missing:
                    lines.append(f"- {model}.{name}: {', '.join(missing)}")
        if not lines:
            return "\n## States with no record\n\nNone — every state was opened.\n"
        return ("\n## States with no record\n\nNo demo record is in these states and no button "
                "press led to them, so the buttons they show were never pressed.\n\n"
                + "\n".join(lines) + "\n")

    async def _crawl_record(self, role, where, model, form, record_id, label, stats, found,
                            state_fields, seen, depth):
        """Open the Form on a record and press each button it shows; a press that moves the
        record into a state `seen` lacks is followed into it (see the module docstring)."""
        try:
            async with savepoint():
                record = await build_record_payload(model, record_id, list(form.get("fields") or []))
        except Exception as exc:
            found(role, f"{where} — Form of {model} {label}", exc)
            return
        if not isinstance(record, dict):
            record = getattr(record, "body", None) and json.loads(bytes(record.body)) or {}
        if state_fields:
            state = _state_of(record, state_fields)
            if state in seen:
                return
            seen.add(state)
            reached = self._states_reached.setdefault(model, {f: set() for f in state_fields})
            for name, value in zip(state_fields, state):
                reached.setdefault(name, set()).add(value)
            label += f" ({' / '.join(str(v) for v in state)})"
        stats["forms"] += 1

        env = self.env
        held = set((env.user_registry.get(env.user_id) or {}).get("group_names", []))
        async def walk(after):
            if state_fields and depth < _WALK_DEPTH:
                await self._crawl_record(role, where, model, form, record_id,
                                         f"{label} → {after}", stats, found,
                                         state_fields, seen, depth + 1)

        async def stay(_after):
            return None

        await self._check_shown(role, where, model, form, record_id, record, label, held,
                                stats, found)

        pressed = set()
        for method, visible in _buttons(form.get("arch"), held):
            if method in pressed:
                continue
            shown = _shown(visible, record)
            if shown is None:
                stats["unread_rules"] += 1
                continue
            if not shown:
                continue
            pressed.add(method)
            await self._press(
                role, f"{where} — button {model}.{method} on {label}", model, method,
                {"ids": [record_id]}, method, walk, held, stats, found, 0,
            )

        # The quick links: each pressed, and the screen it opens loaded as the role.
        for method, visible in _link_buttons(form.get("arch"), held):
            if ("quick link", method) in pressed or _shown(visible, record) is not True:
                continue
            pressed.add(("quick link", method))
            stats["quick_links"] += 1
            await self._press(
                role, f"{where} — quick link {model}.{method} on {label}", model, method,
                {"ids": [record_id]}, method, stay, held, stats, found, 0,
            )

        # The linked-records panels' row actions, on the first row each is shown for.
        for field_name, method, visible in _row_actions(form.get("arch"), held):
            if ("row action", field_name, method, visible) in pressed:
                continue
            items = record.get(field_name) or []
            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except ValueError:
                    items = []
            item = next((i for i in items if isinstance(i, dict) and _shown(visible, i)), None)
            if item is None:
                continue
            pressed.add(("row action", field_name, method, visible))
            stats["line_presses"] += 1
            await self._press(
                role, f"{where} — row action {model}.{method} on {field_name} item "
                f"{item.get('id')} of {label}", model, method,
                {"ids": [record_id], "request_body": {"item_id": item.get("id"), "item": item}},
                f"{field_name} → {method}", walk, held, stats, found, 0,
            )

        # The line tables' row buttons — each on the first line it is shown for, pressed on
        # that line as the table presses it; what it does to the parent is walked like a
        # Form button's.
        for field_name, line_model, listing in _embedded_lists(form.get("arch")):
            if line_model in _MODULE_OPERATION_MODELS:
                continue
            lines = [r for r in (record.get(field_name) or []) if isinstance(r, dict) and r.get("id")]
            if not lines:
                continue
            for kind, method, visible, _instance in _list_buttons(listing.get("arch"), held):
                if kind != "row" or (line_model, method) in pressed:
                    continue
                line = next((r for r in lines if _shown(visible, r)), None)
                if line is None:
                    continue
                pressed.add((line_model, method))
                stats["line_presses"] += 1
                await self._press(
                    role, f"{where} — line button {line_model}.{method} on line #{line['id']} "
                    f"of {model} {label}", line_model, method, {"ids": [line["id"]]},
                    f"{field_name} → {method}", walk, held, stats, found, 0,
                )

    async def _check_shown(self, role, where, model, form, record_id, record, label, held,
                           stats, found):
        """Note which of the Form's buttons this role is shown on this record, and hold the
        main action to its rule: a role that may edit the record is shown it wherever a user
        who sees everything is — unless the button names the `groups` it is for."""
        editable = None  # asked only when needed: may this role edit this record?
        everything = None  # the same record as a user who sees everything is served it
        for method, props in _every_button(form.get("arch")):
            groups = props.get("groups")
            if groups and not held.intersection(groups):
                if editable is None:
                    editable = get_model(model).probe_access("update") and record.get("_updatable") is not False
                if editable:
                    self._group_hidden.setdefault((role, model), set()).add((method, tuple(groups)))
                continue
            shown = _shown(props.get("visible"), record)
            if shown:
                self._shown_buttons.add((role, model, method))
                continue
            primary = props.get("primary")
            if not primary or (model, method) in _MAIN_ACTION_EXEMPT:
                continue
            if editable is None:
                editable = get_model(model).probe_access("update") and record.get("_updatable") is not False
            if not editable:
                continue
            if everything is None:
                try:
                    async with savepoint():
                        with elevate():
                            everything = await build_record_payload(
                                model, record_id, list(form.get("fields") or []))
                except Exception:
                    everything = {}
                if not isinstance(everything, dict):
                    everything = getattr(everything, "body", None) and json.loads(bytes(everything.body)) or {}
            stats["main_actions_compared"] += 1
            if _shown(props.get("visible"), everything) and (
                    primary is True or _shown(primary, everything)):
                reason = ("its visible rule cannot be read from what this role is served"
                          if shown is None else "its visible rule is false for this role")
                found(role, f"{where} — main action {model}.{method} on {label}",
                      f"hidden from a role that may edit the record, though shown to a user "
                      f"who sees everything: {reason}. Name the group it is for, or fix the rule.")

    async def _open_screen(self, role, where, action, stats, found):
        """Load what a press opened, as the role, the way the app loads it: the first rows of
        its list, and the record when it names one."""
        model = action["model"]
        views = action["views"]
        listing = next((v for v in views if isinstance(v, dict) and v.get("type") in _LIST_TYPES), None)
        form = next((v for v in views if isinstance(v, dict) and v.get("type") == "Form"), None)
        record_id = action.get("record_id")
        stats["opened"] += 1
        method = _data_method(action, listing)
        try:
            if method is not None:
                await execute_method(model, method, request=_Request({
                    "ids": [], "request_body": _data_method_params(model, method, action.get("ctx"))}))
            elif listing is not None and not isinstance(record_id, int):
                payload = QueryPayload(
                    fields=list(listing.get("fields") or ["id"]),
                    filter_str=action.get("global_filter") or None,
                    limit=_LIST_LIMIT,
                )
                async with savepoint():
                    await run_model_query(model, payload)
            if form is not None and isinstance(record_id, int):
                async with savepoint():
                    await build_record_payload(model, record_id, list(form.get("fields") or []))
        except Exception as exc:
            found(role, f"{where} → opens {model}", exc)

    async def _press(self, role, where, model, method, body, step, walk, held, stats, found,
                     dialogs):
        """Press one button inside a savepoint that is always undone. If it opens a dialog
        (a `wizard` result), the dialog is opened and each of its buttons pressed with the
        values it opens with — what a user accepting it unchanged sends; otherwise `walk`
        follows the record into whatever state the press left it in. Returns "done",
        "refused" (a business refusal) or "failed" (a finding, or an outside call)."""
        stats["presses"] += 1
        env = env_ctx.get()
        logged = _LoggedErrors()
        logging.getLogger().addHandler(logged)
        raised = None
        try:
            async with savepoint():
                # As a request runs it: document numbers are taken at the end (just before the
                # commit), not where the code asks — so a press that copies a number it has not
                # been issued yet, or cannot be numbered at all, is a finding here as it would be
                # in the app (engine/numbering.py).
                env.defer_numbering = True
                try:
                    response = await execute_method(model, method, request=_Request(body))
                    # A `@Model.type_to_confirm` method answers first with the challenge naming
                    # what to type. A person types it and presses again, so the crawl does too —
                    # otherwise every destructive button would count as pressed without running.
                    if isinstance(response, JSONResponse) and response.status_code == TYPED_CONFIRMATION_STATUS:
                        phrase = json.loads(bytes(response.body))["phrase"]
                        typed = _Request(body)
                        typed.headers = {TYPED_CONFIRMATION_HEADER: quote(phrase)}
                        response = await execute_method(model, method, request=typed)
                    await take_owed_numbers(env)
                finally:
                    env.defer_numbering = False
                result = response.get("result") if isinstance(response, dict) else None
                # A record handed back to the browser is no action: the client says "All
                # done!" and the record it meant to open never opens. Silent in the app.
                returned = record_in_action_result(result)
                if returned is not None:
                    found(role, where, describe_record_result(model, method, returned))
                if isinstance(result, dict) and result.get("type") == "wizard" and result.get("model"):
                    stats["dialogs"] += 1
                    if dialogs < _DIALOG_DEPTH:
                        await self._accept_dialog(role, where, result, step, walk, held, stats,
                                                  found, dialogs + 1)
                else:
                    if _opens_screen(result):
                        await self._open_screen(role, where, result, stats, found)
                    await walk(step)
                raise _Undo()
        except _Undo:
            return "done"
        except AccessRuleError as exc:
            # The engine's ACL (model access or a record rule) refused the press: the role was
            # shown a button it may not use. A finding, though it is an AccessError — caught
            # before the business-refusal branch below for exactly that reason.
            raised = exc
            found(role, where, exc)
        except (UserError, ValidationError, AccessError) as exc:
            raised = exc
            # A business refusal — the button doing its job. AccessError here is the
            # METHOD's own decision about this record ("only the employee or their
            # manager"), which no role can express; the engine's ACL refusal is an
            # AccessRuleError, caught above, and still counts.
            stats["refusals"] += 1
            if _VERBOSE:
                frames = [f for f in traceback.extract_tb(exc.__traceback__)
                          if "/fullfinity/" in f.filename or "/custom/" in f.filename]
                print(f"REFUSED [{role}] {where} — {type(exc).__name__}: {exc}" + "".join(
                    f"\n    at {_repo_path(f.filename)}:{f.lineno} {f.name}" for f in frames[-6:]))
            return "refused"
        except HTTPException as exc:
            raised = exc
            if exc.status_code in (400, 409, 422):
                return "refused"
            found(role, where, exc)
        except Exception as exc:
            raised = exc
            if isinstance(exc, AssertionError) and str(exc).startswith(_OUTSIDE_CALL):
                stats["outside_calls"] += 1
            else:
                found(role, where, exc)
        finally:
            logging.getLogger().removeHandler(logged)
            _forget_owed_numbers(env)
            for record in logged.records:
                exc = record.exc_info[1]
                if exc is raised or isinstance(exc, _Undo):
                    continue  # the press's own outcome, already counted above
                if isinstance(exc, AssertionError) and str(exc).startswith(_OUTSIDE_CALL):
                    stats["outside_calls"] += 1
                    continue
                found(role, f"{where} — logged \"{record.getMessage()}\"", exc)
        return "failed"

    async def _accept_dialog(self, role, where, result, step, walk, held, stats, found, dialogs):
        """Open the dialog a button returned — its composed view and the values it opens
        with, from the same builder the client is served — and press each of its buttons."""
        wizard_model = result["model"]
        ctx = dict(result.get("ctx") or {})
        try:
            meta = await _get_wizard_metadata(wizard_model, ctx)
        except Exception as exc:
            found(role, f"{where} — opening dialog {wizard_model}", exc)
            return
        inputs = meta.get("defaults") or {}
        arch = (meta.get("view") or {}).get("arch")
        # The dialog refuses to submit while a required field is empty — so a user must
        # type something first, and pressing it with the blanks would test a request the
        # app never sends. Counted, not pressed: these are the dialogs that need real input.
        # Answered the way a user would (see `_answer`); a field with no honest answer leaves
        # the dialog counted, not pressed.
        registry = meta.get("fields") or {}
        on_view = {f.split("__", 1)[0] for f in ((meta.get("view") or {}).get("fields") or [])}
        blank = [name for name in sorted(on_view)
                 if (registry.get(name) or {}).get("required") is True
                 and inputs.get(name) in (None, "", [], {})]
        if blank:
            nodes = _field_nodes(arch)
            inputs = dict(inputs)
            try:
                async with savepoint():
                    for name in blank:
                        answer = await _answer(get_model(wizard_model), name, nodes.get(name), inputs)
                        if answer is None:
                            raise _Undo()
                        inputs[name] = answer
                    raise _Undo()
            except _Undo:
                pass
            if any(inputs.get(name) in (None, "", [], {}) for name in blank):
                stats["dialogs_needing_input"] += 1
                if _VERBOSE:
                    print(f"NEEDS INPUT [{role}] {where} → {wizard_model}: "
                          + ", ".join(n for n in blank if inputs.get(n) in (None, "", [], {})))
                return
            stats["dialogs_filled"] += 1
        for wizard_method, visible in _dialog_buttons(arch, held):
            if not _shown(visible, inputs):
                continue
            await self._press(
                role, f"{where} → dialog {wizard_model}.{wizard_method}", wizard_model,
                wizard_method, {"request_body": {"inputs": inputs, "context": ctx}},
                f"{step} → {wizard_method}", walk, held, stats, found, dialogs,
            )
