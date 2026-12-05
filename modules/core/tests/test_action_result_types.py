# SPDX-License-Identifier: Apache-2.0
"""Guard: an action's return payload is a shape the client actually acts on.

The client dispatches a method's result on its `type`, and its default branch shows a
green "All done!" toast and reloads. So a payload with a type nothing handles does not
fail — it reports success and silently does nothing. That is how the invoice's Payment
History "view" action came to answer a click with "View Document / All done!" while never
opening the document: it returned a `{"type": "action", "action": "<identifier>", "res_id":
...}` descriptor, a shape invented in this codebase that no client case ever matched.

To navigate, return a resolved action — `await get_action(identifier=..., record_id=...)`
or `get_action(model=..., record_id=...)`, which yields a `window_action`. To just say
something, return `{"type": "notify", "message": ..., "color": "green"}`.

The handled set is read out of the client's own dispatcher rather than restated here, so
adding a case there is all it takes to allow a new shape.

Scope: literal `return {"type": "..."}` inside an `action_*` method. A payload assembled
in a variable or produced by a helper is not seen — this raises the floor on the common
shape, it is not a proof.
"""

import ast
import pathlib
import re

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

CLIENT_DISPATCHER = pathlib.Path("app/src/utils/actionResultHandler.jsx")

# Handled by the wizard modal before a result ever reaches the shared dispatcher.
WIZARD_HANDLED = {"wizard_update"}

# The portal is a second, independent client: server-rendered pages whose islands read
# these payloads themselves (see `online_payment/static/src/js/payment_form.js` and
# `portal/templates/portal_detail.jinja`). Its vocabulary is its own, so these methods are
# exempt — they are never invoked from the backend app. Format: "<path>:<method>".
#
# A method that merely REPORTS needs no exemption any more: the portal route accepts
# `notify` (mapping its colour onto a level), so one payload satisfies both clients. Only a
# genuinely portal-specific shape — a payment handoff — belongs here now.
PORTAL_CHANNEL = {
    "fullfinity/modules/online_payment/models/financial_document_ext.py:action_pay_online",
    "fullfinity/modules/sale_online_payment/models/sale_order_sale_online_payment.py:action_accept_and_pay",
    "fullfinity/modules/sale_online_payment/models/sale_order_sale_online_payment.py:action_pay_online",
}


def _client_handled_types():
    """The `type` values the client dispatches on, read from its own switch."""
    source = CLIENT_DISPATCHER.read_text()
    return set(re.findall(r"case '([a-z_]+)':", source)) | WIZARD_HANDLED


def _scan_action_returns():
    """Every literal `return {"type": "<x>"}` in an `action_*` method, on disk."""
    found = []
    for root in SCAN_ROOTS:
        root_path = pathlib.Path(root)
        if not root_path.is_dir():
            continue
        for path in root_path.rglob("*.py"):
            if "/tests/" in str(path):
                continue
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not node.name.startswith("action_"):
                    continue
                for sub in ast.walk(node):
                    if not isinstance(sub, ast.Return) or not isinstance(sub.value, ast.Dict):
                        continue
                    for key, value in zip(sub.value.keys, sub.value.values):
                        if (
                            isinstance(key, ast.Constant)
                            and key.value == "type"
                            and isinstance(value, ast.Constant)
                            and isinstance(value.value, str)
                        ):
                            found.append((f"{path}:{node.name}", value.value))
    return found


class TestActionResultTypes(TestCase):
    async def test_client_dispatcher_is_readable(self):
        """The oracle must actually parse — otherwise the guard below passes vacuously."""
        self.assertTrue(CLIENT_DISPATCHER.is_file(), f"{CLIENT_DISPATCHER} moved — update this guard.")
        handled = _client_handled_types()
        for expected in ("window_action", "notify", "wizard", "close"):
            self.assertIn(expected, handled, "the dispatcher's switch no longer parses as expected")

    async def test_every_action_return_type_is_handled(self):
        handled = _client_handled_types()
        offenders = sorted(
            {
                f"{where} -> {result_type}"
                for where, result_type in _scan_action_returns()
                if result_type not in handled and where not in PORTAL_CHANNEL
            }
        )
        self.assertEqual(
            offenders,
            [],
            "These actions return a payload the client has no case for, so a click on them "
            "ends in a blank success toast and nothing happens. Return a resolved action "
            "(get_action(...)) to navigate, or {'type': 'notify', ...} to report. If the "
            "method is only ever called from the portal, add it to PORTAL_CHANNEL with a "
            "note.\n  " + "\n  ".join(offenders),
        )

    async def test_portal_channel_list_has_no_stale_entries(self):
        """A method that stopped returning an unhandled type must leave the exemption list."""
        unhandled = {
            where
            for where, result_type in _scan_action_returns()
            if result_type not in _client_handled_types()
        }
        stale = sorted(PORTAL_CHANNEL - unhandled)
        self.assertEqual(stale, [], f"PORTAL_CHANNEL entries no longer needed: {stale}")


def _scan_notify_literals():
    """Every literal `{"type": "notify", ...}` dict on disk (any function, any helper),
    with the constant keys it names. A dict built with `**spread` is skipped — its keys
    are not all visible."""
    found = []
    for root in SCAN_ROOTS:
        root_path = pathlib.Path(root)
        if not root_path.is_dir():
            continue
        for path in root_path.rglob("*.py"):
            if "/tests/" in str(path):
                continue
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Dict) or any(k is None for k in node.keys):
                    continue
                keys = {
                    k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)
                }
                kind = keys.get("type")
                if isinstance(kind, ast.Constant) and kind.value == "notify":
                    found.append((f"{path}:{node.lineno}", set(keys)))
    return found


class TestNotifyResultShape(TestCase):
    async def test_a_notify_result_carries_its_text_at_the_top_level(self):
        """The client reads `message`, `title` and `color` off the notify result itself.
        Text nested under a `notification` key (or a `notification_type`) is read by
        nothing: the user gets an empty blue toast and is never told what happened."""
        offenders = sorted(
            where
            for where, keys in _scan_notify_literals()
            if not ({"message", "title"} & keys) or ({"notification", "notification_type"} & keys)
        )
        self.assertEqual(
            offenders,
            [],
            "These notify results put no text where the client reads it, so they render "
            "as an empty blue toast. Write {'type': 'notify', 'color': 'green', "
            "'message': ...}.\n  " + "\n  ".join(offenders),
        )


class TestRecordInActionResult(TestCase):
    """A RECORD returned to the browser is the other silent shape: it is encoded as its
    values, carries no `type`, and the dispatcher's default says "All done!" — the record the
    button meant to open never opens (`Transfer.action_create_return` returning the new
    return, fullfinity/fullfinity#1). The role crawl fails any button that does it through
    `record_in_action_result`; this pins what that function recognises."""

    async def test_records_recordsets_and_queries_are_found_anywhere_in_a_result(self):
        from fullfinity.engine.api.api import describe_record_result, record_in_action_result
        from fullfinity.engine.base import get_model

        Contact = get_model("Contact")
        created = await Contact.create(name="Returned Record")
        record = created[0]

        for shape in (
            created,                               # what create() returns
            record,                                # one record
            Contact.filter(id=record.id),          # an unevaluated query
            {"type": "notify", "record": record},  # nested in an action
            [{"rows": [record]}],
        ):
            self.assertIsNotNone(record_in_action_result(shape), repr(type(shape)))

        message = describe_record_result("Contact", "action_x", created)
        self.assertIn("Contact.action_x", message)
        self.assertIn("(Contact)", message)

    async def test_actions_and_plain_data_are_not(self):
        from fullfinity.engine.action_builder import get_action
        from fullfinity.engine.api.api import record_in_action_result
        from fullfinity.engine.base import get_model

        record = (await get_model("Contact").create(name="Opened Record"))[0]
        for shape in (
            None,
            True,
            {"type": "notify", "message": "Done.", "color": "green"},
            {"type": "wizard", "model": "X", "ctx": {"active_id": record.id}},
            await get_action(model="Contact", record_id=record.id),
        ):
            self.assertIsNone(record_in_action_result(shape), repr(shape)[:80])
