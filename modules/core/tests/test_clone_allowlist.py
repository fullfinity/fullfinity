# SPDX-License-Identifier: Apache-2.0
"""Guard: cloning a child collection is opt-in, and the opt-in list is pinned.

`Model.clone()` bulk-creates a copy of every child of a cloneable OneToMany, so
`OneToMany`/`OneToOne` default to `clone=False` and only genuine composition sets
`clone=True`. The dev footgun is adding `clone=True` to a relation that isn't composition
— a duplicate then silently manufactures real business documents (invoices, subscriptions,
manufacturing orders). That's invisible in review unless someone is looking for it.

So the allowlist is pinned here: adding a `clone=True` fails this test first, which forces
a reviewer to confirm the children really are owned parts with no independent life. Same
shape as the enterprise-gating guard.

Source-scanned rather than registry-scanned so it covers every module on disk, not just
the ones installed in this run.
"""

import ast
import pathlib

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Relations whose children are owned parts: document lines, config sub-rows, template
# content. Format: "<path>:<field>". Keep sorted.
CLONEABLE_ALLOWLIST = {
    # A plan's equivalent server sizes: rows of the plan's own shape, meaningless off it.
    "custom/deploy/models/deploy_plan.py:sizes",
    # ORM self-test fixtures. Both are owned parts with no independent life — the zoo
    # declares them precisely to prove that Duplicate DESCENDS a cloneable relation and
    # does NOT descend the referring one beside it (OrmHub.observers).
    "fullfinity/modules/orm_selftest/models/relations.py:spokes",
    "fullfinity/modules/orm_selftest/models/computes.py:lines",
    # Owned parts, like `spokes` above — declared cloneable so the zoo covers Duplicate
    # descending a relation whose child names its reverse differently.
    "fullfinity/modules/orm_selftest/models/relations.py:attachments",
    "fullfinity/enterprise/accounting/models/commission.py:rules",
    "fullfinity/enterprise/accounting/models/financial_report_def.py:lines",
    "fullfinity/enterprise/accounting_budget/models/budget.py:lines",
    "fullfinity/enterprise/accounting_consolidation/models/consolidation_group.py:account_maps",
    "fullfinity/enterprise/accounting_consolidation/models/consolidation_group.py:entities",
    "fullfinity/enterprise/documents/models/document_tag.py:tags",
    "fullfinity/enterprise/esignature/models/signature_request.py:fields",
    "fullfinity/enterprise/esignature/models/signature_request.py:roles",
    "fullfinity/enterprise/field_service/models/field_service_order.py:lines",
    "fullfinity/enterprise/marketing/models/automation.py:steps",
    "fullfinity/enterprise/mrp_plm/models/engineering_change_order.py:lines",
    "fullfinity/enterprise/purchase_tender/models/tender.py:lines",
    # A subscription product's price per billing period: rows of the product's own price
    # list, meaningless off it. A duplicate product sells at the same prices.
    "fullfinity/enterprise/subscriptions/models/product_subscription.py:recurring_prices",
    "fullfinity/enterprise/subscriptions/models/recurring_plan.py:lines",
    "fullfinity/enterprise/subscriptions/models/subscription.py:lines",
    "fullfinity/modules/barcode/models/barcode_rule_set.py:rules",
    # A board's SHAPE is what duplicating one is for — start something similar without
    # copying the work. Columns and labels belong to the board and mean nothing off it; the
    # cards are deliberately NOT cloned, so Duplicate gives an empty board with the same
    # workflow rather than a second copy of every live item.
    "fullfinity/modules/boards/models/board.py:columns",
    "fullfinity/modules/boards/models/board.py:labels",
    "fullfinity/modules/campaign/models/campaign.py:ab_variants",
    "fullfinity/modules/core/models/automation.py:actions",
    "fullfinity/modules/cost_center/models/dimension.py:dimension_values",
    "fullfinity/modules/crm/models/activity_plan.py:lines",
    "fullfinity/modules/ecommerce/models/product_ecommerce.py:additional_images",
    "fullfinity/modules/ecommerce/models/product_variant_ecommerce.py:additional_images",
    "fullfinity/modules/ecommerce/models/wishlist.py:items",
    "fullfinity/modules/elearning/models/course.py:lessons",  # on CourseSection, not Course
    "fullfinity/modules/elearning/models/course.py:sections",
    "fullfinity/modules/events/models/event.py:rooms",
    "fullfinity/modules/events/models/event.py:speakers",
    "fullfinity/modules/events/models/event.py:tickets",
    "fullfinity/modules/events/models/event.py:tracks",
    "fullfinity/modules/hr/models/employee.py:skills",
    "fullfinity/modules/hr/models/evaluation_template.py:items",
    "fullfinity/modules/hr/models/skill.py:levels",
    "fullfinity/modules/hr_appraisal/models/appraisal.py:answers",
    "fullfinity/modules/hr_contract/models/contract.py:salary_lines",
    "fullfinity/modules/hr_contract/models/salary_structure.py:components",
    "fullfinity/modules/hr_expense/models/expense_report.py:expense_lines",
    "fullfinity/modules/hr_timeoff/models/accrual_plan.py:levels",
    "fullfinity/modules/hr_payroll/models/payslip.py:inputs",
    "fullfinity/modules/hr_payroll/models/payslip.py:lines",
    "fullfinity/modules/hr_payroll/models/tax_bracket.py:brackets",
    "fullfinity/modules/hr_recruitment/models/interview_scorecard.py:answers",
    "fullfinity/modules/inventory/models/bom.py:lines",
    "fullfinity/modules/inventory/models/route.py:steps",
    # Demand rows, owned by their transfer (CASCADE, no life outside it) — NOT the
    # operation lines beside them, which are reservations against real stock and stay
    # uncloned. Every link back to the order that raised the demand carries clone=False.
    "fullfinity/modules/inventory/models/transfer.py:plans",
    "fullfinity/modules/invoicing/models/financial_document.py:lines",
    "fullfinity/modules/invoicing/models/journal_entry.py:lines",
    "fullfinity/modules/invoicing/models/payment_term.py:lines",
    "fullfinity/modules/invoicing/models/recurring_entry.py:lines",
    "fullfinity/modules/invoicing/models/tax.py:distribution_lines",
    "fullfinity/modules/invoicing/models/tax_rule.py:account_mappings",
    "fullfinity/modules/invoicing/models/tax_rule.py:tax_mappings",
    "fullfinity/modules/landed_cost/models/landed_cost.py:cost_lines",
    # A plan's units are its configuration: duplicating a routine to make a similar one keeps
    # the equipment it covers (each unit's schedule is a sub-row, not a document).
    "fullfinity/modules/maintenance/models/maintenance_plan.py:lines",
    "fullfinity/modules/mrp/models/bom_mrp.py:operations",
    "fullfinity/modules/pos/models/pos_sale.py:lines",
    "fullfinity/modules/product/models/product.py:attribute_lines",
    "fullfinity/modules/product/models/product.py:configuration_rules",
    "fullfinity/modules/product/models/product_attribute.py:values",
    "fullfinity/modules/projects/models/project.py:milestones",
    "fullfinity/modules/purchase/models/product_purchase.py:vendor_pricelists",
    "fullfinity/modules/purchase/models/product_variant_purchase.py:vendor_pricelists",
    "fullfinity/modules/purchase/models/purchase_agreement.py:lines",
    "fullfinity/modules/purchase/models/purchase_order.py:lines",
    "fullfinity/modules/purchase/models/purchase_requisition.py:lines",
    "fullfinity/modules/purchase/models/purchase_return.py:lines",
    "fullfinity/modules/rental/models/product_rental.py:rental_pricings",
    "fullfinity/modules/rental/models/rental_order.py:lines",
    "fullfinity/modules/repair/models/repair_order.py:lines",
    "fullfinity/modules/sales/models/pricelist.py:items",
    "fullfinity/modules/sales/models/quote_template.py:lines",
    "fullfinity/modules/sales/models/sale_order.py:lines",
    "fullfinity/modules/sales/models/sale_return.py:lines",
    "fullfinity/modules/sales/models/wizards/product_configurator.py:config_lines",
    "fullfinity/modules/sales/models/wizards/return_wizard.py:lines",
    "fullfinity/modules/shipping/models/shipping_method.py:price_rules",
    "fullfinity/modules/surveys/models/survey.py:questions",
    "fullfinity/modules/surveys/models/survey_question.py:choices",
    "fullfinity/modules/surveys/models/survey_question.py:matrix_rows",
}


def _scan_cloneable_relations():
    """Every `<field> = OneToMany|OneToOne(..., clone=True)` on disk, as '<path>:<field>'."""
    found = set()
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
                if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                    continue
                func = node.value.func
                kind = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if kind not in ("OneToMany", "OneToOne"):
                    continue
                for kw in node.value.keywords:
                    if kw.arg == "clone" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        target = node.targets[0]
                        if isinstance(target, ast.Name):
                            found.add(f"{path}:{target.id}")
    return found


class TestCloneAllowlist(TestCase):
    async def test_cloneable_relations_are_pinned(self):
        found = _scan_cloneable_relations()

        added = sorted(found - CLONEABLE_ALLOWLIST)
        self.assertEqual(
            added,
            [],
            f"New clone=True relations are not on the allowlist: {added}. Cloning a relation "
            f"copies every child record, so confirm these are genuine composition (owned "
            f"parts with no independent life — document lines, config sub-rows) and NOT "
            f"business documents that merely reference the parent. Then add them to "
            f"CLONEABLE_ALLOWLIST in this file.",
        )

        removed = sorted(CLONEABLE_ALLOWLIST - found)
        self.assertEqual(
            removed,
            [],
            f"These relations are on the allowlist but no longer declare clone=True: "
            f"{removed}. If that was deliberate, drop them from CLONEABLE_ALLOWLIST — but "
            f"check first that duplicating the parent isn't now silently losing its lines.",
        )
