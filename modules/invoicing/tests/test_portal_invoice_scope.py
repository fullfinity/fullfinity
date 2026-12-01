# SPDX-License-Identifier: Apache-2.0
"""
Portal visibility scope for financial documents.

A portal (customer) user must see only their own *finalized* invoices/credit
notes — never a Draft. Draft documents have no journal entry and are still
editable, so exposing them to the customer is a leak. The gate lives on the
`financial_document_portal_rule` / `financial_document_line_portal_rule`
RecordRules (ORM layer), so it holds for every query path, not just the portal
list view. These tests evaluate the ACTUAL shipped rule strings, so a regression
that drops the state condition (or breaks the Q expression) fails here.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, elevate, Q
from fullfinity.engine.q_expression_utils import eval_q


class TestPortalInvoiceStateScope(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        FinancialDocument = get_model("FinancialDocument")
        User = get_model("User")

        with elevate():
            # Borrow company/journal/currency from any demo invoice so we don't have
            # to stand up the whole accounting chart just to create a document.
            template = (
                await FinancialDocument.filter(type="Customer Invoice")
                .prefetch_related("company", "journal", "currency")
                .first()
            )
            assert template is not None, (
                "no demo FinancialDocument to borrow company/journal/currency from — "
                "test DB should have demo=true"
            )

            # User.create() auto-creates its own linked Contact, so use THAT contact
            # as the document owner — that's what makes Q(contact__user__id__eq=uid) resolve.
            cls.portal_user = await User.create(
                name="portal-scope-tester",
                email="portal-scope@test.fullfinity",
                state="Activated",
            )
            await cls.portal_user.fetch_related("contact")
            cls.contact = cls.portal_user.contact

            cls.docs = {}
            for state in ("Draft", "Posted", "Cancelled"):
                doc = await FinancialDocument.create(
                    type="Customer Invoice",
                    contact=cls.contact.id,
                    company=template.company.id,
                    journal=template.journal.id,
                    currency=template.currency.id,
                )
                # Its line is added while it is still a draft — a posted document takes
                # no new lines.
                await get_model("FinancialDocumentLine").create(
                    financial_document=doc.id,
                    display_type="Note",
                    description=f"line for {state}",
                )
                # Set the state directly: this test only cares that the record rule
                # filters on the state VALUE, not that a real journal entry exists.
                # `state` is in the model's controlled-edit exclusions, so this is allowed.
                await FinancialDocument.filter(id=doc.id).update(state=state)
                cls.docs[state] = doc.id

    async def _filtered_ids(self, rule_identifier, model_name, id_field):
        RecordRule = get_model("RecordRule")
        rule = await RecordRule.filter(identifier=rule_identifier).first()
        self.assertIsNotNone(rule, f"{rule_identifier} not loaded")
        eval_ctx = {"__builtins__": {}, "Q": Q, "uid": self.portal_user.id}
        rule_q = eval_q(f"({rule.rule})", eval_ctx)
        Model = get_model(model_name)
        with elevate():
            rows = await Model.filter(rule_q).filter(**{f"{id_field}__in": list(self.docs.values())}).all()
        return {getattr(r, id_field) for r in rows}

    async def test_document_rule_hides_draft(self):
        visible = await self._filtered_ids(
            "financial_document_portal_rule", "FinancialDocument", "id"
        )
        self.assertIn(self.docs["Posted"], visible, "Posted invoice must be visible in the portal")
        self.assertIn(self.docs["Cancelled"], visible, "Cancelled invoice must be visible in the portal")
        self.assertNotIn(self.docs["Draft"], visible, "Draft invoice must NOT be visible in the portal")

    async def test_line_rule_hides_draft_document_lines(self):
        """The line-level rule mirrors the state gate so a portal user can't read a
        Draft document's lines directly (the parent rule does not cascade to children)."""
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        RecordRule = get_model("RecordRule")
        rule = await RecordRule.filter(identifier="financial_document_line_portal_rule").first()
        self.assertIsNotNone(rule, "financial_document_line_portal_rule not loaded")
        eval_ctx = {"__builtins__": {}, "Q": Q, "uid": self.portal_user.id}
        rule_q = eval_q(f"({rule.rule})", eval_ctx)
        with elevate():
            lines = (
                await FinancialDocumentLine.filter(rule_q)
                .filter(financial_document__id__in=list(self.docs.values()))
                .prefetch_related("financial_document")
                .all()
            )
        visible_doc_ids = {l.financial_document.id for l in lines}
        self.assertIn(self.docs["Posted"], visible_doc_ids)
        self.assertIn(self.docs["Cancelled"], visible_doc_ids)
        self.assertNotIn(
            self.docs["Draft"], visible_doc_ids, "Draft document's lines must NOT be visible in the portal"
        )
