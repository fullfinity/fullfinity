# SPDX-License-Identifier: Apache-2.0
"""An inbound webhook whose automation failed does not tell the sender "ok".

run_webhook_rule logs the failure and returns False; the route used to ignore that and answer
{"status": "ok"}. The actions now run under a savepoint — a failed run leaves nothing behind —
so the route answers 500 and the sender may retry without anything being applied twice.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_inbound_webhook_reports_failure
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Request:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()
        self.headers = {"X-Fullfinity-Signature": "t=1,v1=x"}

    async def body(self):
        return self._body


class _OneRule:
    def __init__(self, rule):
        self.rule = rule

    async def first(self):
        return self.rule


class TestInboundWebhookReportsFailure(TestCase):
    async def _call(self, rule_succeeds):
        from fullfinity.modules.core.routes.webhook_in import InboundWebhookController

        rule = SimpleNamespace(id=1, webhook_secret="s")

        async def run(rule, payload):
            return rule_succeeds

        with patch.object(get_model("AutomationRule"), "filter", lambda *a, **k: _OneRule(rule)), \
                patch("fullfinity.engine.automation_dispatch.verify_webhook_signature", lambda *a: True), \
                patch("fullfinity.engine.automation_dispatch.run_webhook_rule", run):
            response = await InboundWebhookController().handle_inbound(_Request({"a": 1}), "db", "tok")
        return response.status_code, json.loads(response.body)

    async def test_a_failed_automation_is_reported_as_failed(self):
        status, body = await self._call(rule_succeeds=False)
        self.assertEqual(body["status"], "error")
        self.assertEqual(status, 500)

    async def test_a_successful_automation_is_ok(self):
        status, body = await self._call(rule_succeeds=True)
        self.assertEqual((status, body["status"]), (200, "ok"))


class TestWebhookActionsAreAtomic(TestCase):
    async def test_a_failed_run_leaves_nothing_behind_and_is_logged(self):
        from fullfinity.engine import automation_dispatch

        model = await get_model("ModelRegistry").filter(name="Contact").first()
        rule = await get_model("AutomationRule").create(
            name="Inbound", model=model.id, trigger="On Webhook", active=True)

        async def create_then_fail(*args, **kwargs):
            await get_model("Contact").create(name="Written Before The Failure")
            raise RuntimeError("the second action failed")

        with patch.object(automation_dispatch, "_execute_tree", create_then_fail):
            ok = await automation_dispatch.run_webhook_rule(rule, {"a": 1})

        self.assertFalse(ok)
        self.assertFalse(
            await get_model("Contact").filter(name="Written Before The Failure").exists(),
            "the first action's write survived the failed run — a retry would apply it twice")
        logs = await get_model("AutomationLog").filter(automation=rule.id).all()
        self.assertEqual([l.result for l in logs], ["Error"])
