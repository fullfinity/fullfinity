# SPDX-License-Identifier: Apache-2.0
"""A portal `visible:` condition that cannot be evaluated means NOT visible — and not allowed.

The same evaluator draws a portal button and guards the action behind it (the signature route
re-checks it server-side). It used to answer True on any error, and True for any lookup it did
not know — a relation path included — so whenever a condition failed to evaluate, the button
showed and the guard let the action through: a portal user could sign or accept a document the
condition was meant to refuse.

Run with:
    ./fullfinity-server -c config.yaml test --module portal -k VisibilityFailsClosed
"""

from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.modules.portal.routes.portal import PortalController
from fullfinity.modules.portal.utils.view_renderer import evaluate_node_visibility


class PortalVisibilityFailsClosedTest(TestCase):
    async def test_a_condition_that_holds_is_visible(self):
        record = SimpleNamespace(state="Sent")
        self.assertTrue(evaluate_node_visibility("Q(state__eq='Sent')", record))
        self.assertFalse(evaluate_node_visibility("Q(state__eq='Draft')", record))

    async def test_an_expression_that_cannot_be_evaluated_is_not_visible(self):
        record = SimpleNamespace(state="Sent")
        self.assertFalse(evaluate_node_visibility("Q(state__eq=)", record))

    async def test_an_unknown_lookup_is_not_a_match(self):
        """A relation path arrives as field `order`, lookup `state` — not something this
        evaluator walks. It used to return True: the condition silently passed."""
        record = SimpleNamespace(order=SimpleNamespace(state="Draft"))
        self.assertFalse(evaluate_node_visibility("Q(order__state__eq='Sent')", record))

    async def test_a_relation_path_is_followed(self):
        """The portal now reads conditions with the engine's own evaluator, which walks a path."""
        record = SimpleNamespace(order=SimpleNamespace(state="Sent"))
        self.assertTrue(evaluate_node_visibility("Q(order__state__eq='Sent')", record))

    async def test_a_misspelt_field_is_not_visible_even_with_neq(self):
        """The old evaluator read an unknown field as None, so `__neq` quietly PASSED."""
        record = SimpleNamespace(state="Paid")
        self.assertFalse(evaluate_node_visibility("Q(sate__neq='Paid')", record))

    async def test_the_signature_guard_refuses_when_its_condition_cannot_be_evaluated(self):
        controller = PortalController.__new__(PortalController)
        arch = [{"type": "actionButton",
                 "properties": {"method": "action_accept_and_sign", "visible": "Q(order__sate__eq='Sent')"}}]
        doc_config = {"detail_view": SimpleNamespace(arch=arch)}
        record = SimpleNamespace(order=SimpleNamespace(state="Draft"))
        self.assertFalse(controller._signature_action_offered(doc_config, record, "action_accept_and_sign"))
