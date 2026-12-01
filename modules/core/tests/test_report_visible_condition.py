# SPDX-License-Identifier: Apache-2.0
"""A report's `visible` condition — which records it applies to.

One predicate with two effects, and both are tested here because either alone is a bug: a
menu that offers a document the renderer refuses, or a renderer that prints a document the
menu already hid. See engine/report_visibility.py.
"""

import uuid

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import ValidationError
from fullfinity.engine.context import get_model
from fullfinity.engine.report_visibility import visible_record_ids, visible_reports
from fullfinity.engine.testing import TestCase

BODY = '<div data-anchor="vc_root"><h1 data-anchor="vc_title">{{ name }}</h1></div>'


async def _report(identifier, *, visible=None):
    """A Contact report, optionally conditional. Contact is used because every install has it
    and it carries a plain scalar (`is_customer`) a condition can key on without fixtures."""
    suffix = uuid.uuid4().hex[:8]
    template = (
        await get_model("ReportTemplate").create(
            identifier=f"{identifier}_tpl_{suffix}",
            name=f"VC {identifier}",
            content=BODY,
            template_type="Report",
            module="core",
        )
    )[0]
    return (
        await get_model("ReportAction").create(
            name=f"VC {identifier}",
            identifier=f"{identifier}_{suffix}",
            template=template.id,
            model=(await get_model("ModelRegistry").filter(name="Contact").first()).id,
            report_type="HTML",
            visible=visible,
            module="core",
        )
    )[0]


class ReportVisibleConditionTest(TestCase):
    async def test_a_condition_that_is_not_a_q_expression_is_refused_at_save(self):
        """Loud here is what buys the right to be quiet at print time: both runtime callers
        treat an unparsable condition as 'offer the report', which is only safe because a
        malformed one cannot reach them."""
        with self.assertRaises(ValidationError):
            await _report("vc_broken", visible="state == 'Done'")   # Python, not a Q-expression

    async def test_the_form_menu_drops_a_report_the_record_fails(self):
        customer = (await get_model("Contact").create(name=f"VC Cust {uuid.uuid4().hex[:6]}", is_customer=True))[0]
        person = (await get_model("Contact").create(name=f"VC Person {uuid.uuid4().hex[:6]}", is_customer=False))[0]
        report = await _report("vc_customers_only", visible="Q(is_customer=True)")

        offered = await get_action(model="Contact", record_id=customer.id)
        self.assertIn(report.id, [r["id"] for r in offered["reports"]], "the record satisfies the condition")

        withheld = await get_action(model="Contact", record_id=person.id)
        self.assertNotIn(report.id, [r["id"] for r in withheld["reports"]], "the record fails it")

    async def test_an_unconditional_report_is_always_offered(self):
        person = (await get_model("Contact").create(name=f"VC Plain {uuid.uuid4().hex[:6]}", is_customer=False))[0]
        report = await _report("vc_plain")
        payload = await get_action(model="Contact", record_id=person.id)
        self.assertIn(report.id, [r["id"] for r in payload["reports"]])

    async def test_a_list_keeps_every_report_because_a_selection_has_no_single_answer(self):
        """A mixed selection cannot answer a per-record predicate, so the MENU stays whole and
        the records are narrowed at print time instead (the next test)."""
        report = await _report("vc_list", visible="Q(is_customer=True)")
        payload = await get_action(model="Contact")     # no record_id — the list screen
        self.assertIn(report.id, [r["id"] for r in payload["reports"]])

    async def test_a_bulk_print_narrows_to_the_records_the_report_applies_to(self):
        customers = [
            (await get_model("Contact").create(name=f"VC Bulk Cust {i} {uuid.uuid4().hex[:6]}", is_customer=True))[0]
            for i in range(2)
        ]
        people = [
            (await get_model("Contact").create(name=f"VC Bulk P {i} {uuid.uuid4().hex[:6]}", is_customer=False))[0]
            for i in range(3)
        ]
        selection = [c.id for c in customers] + [p.id for p in people]

        admitted = await visible_record_ids("Contact", "Q(is_customer=True)", selection)
        self.assertEqual(admitted, [c.id for c in customers], "the three people must not be printed")

    async def test_a_condition_may_walk_a_relation(self):
        """The whole reason evaluation is a QUERY rather than an in-memory walk: a condition
        crossing a relation resolves through the same query builder as any other filter."""
        country = await get_model("Country").filter().first()
        if not country:
            self.skipTest("no Country rows in this install")
        here = (await get_model("Contact").create(name=f"VC Rel {uuid.uuid4().hex[:6]}", country=country.id))[0]
        away = (await get_model("Contact").create(name=f"VC Rel None {uuid.uuid4().hex[:6]}"))[0]

        admitted = await visible_record_ids("Contact", f"Q(country__name='{country.name}')", [here.id, away.id])
        self.assertEqual(admitted, [here.id])

    async def test_an_unsaved_record_is_offered_everything(self):
        """There is no record to test, so nothing is withheld — the print endpoint applies the
        same predicate to whatever records it is actually handed."""
        report = await _report("vc_new", visible="Q(is_customer=True)")
        kept = await visible_reports([report], "Contact", "new")
        self.assertEqual([r.id for r in kept], [report.id])
