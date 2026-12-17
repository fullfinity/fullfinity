# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
mrp_plm tests — BOM versioning, the find_bom effectivity override, and ECO apply.

The load-bearing test is the find_bom regression: with no PLM data present the
resolver must behave exactly like the base resolver (Risk #1 in the scope).

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_plm
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import UserError, get_model



class _ApiInvoker:
    """Invoke a transient BFF method the way /api/execute does — an in-memory
    instance passed positionally — so a cls-vs-self signature mismatch fails the
    test (a direct class-level call would silently tolerate a classmethod)."""

    def __init__(self, model_name):
        self._model_name = model_name

    def __getattr__(self, method):
        async def call(*args, **kwargs):
            model = get_model(self._model_name)
            instance = await model.new({})
            return await getattr(model, method)(instance, *args, **kwargs)
        return call


class TestMrpPlm(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        WorkCenter = get_model("WorkCenter")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.Bom = get_model("Bom")
        self.BomLine = get_model("BomLine")
        self.BomOperation = get_model("BomOperation")
        self.ECO = get_model("EngineeringChangeOrder")
        self.EcoLine = get_model("EcoLine")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="PLM Co", currency=self.currency)

        async def make_product(name):
            p = await Product.create(name=name, track_inventory=True, company=self.company)
            v = await ProductVariant.filter(product=p, active=True).first()
            return p, v

        self.finished, self.finished_v = await make_product("PLM Finished")
        self.comp_a, self.comp_a_v = await make_product("PLM Component A")
        self.comp_b, self.comp_b_v = await make_product("PLM Component B")
        self.comp_c, self.comp_c_v = await make_product("PLM Component C")

        self.work_center = await WorkCenter.create(
            name="PLM Station", capacity=1.0, cost_per_hour=40.0, time_efficiency=100.0,
            company=self.company, currency=self.currency,
        )

    async def _bom_with_lines(self):
        bom = await self.Bom.create(product=self.finished, quantity=1.0)
        bom = bom[0]
        line_a = await self.BomLine.create(bom=bom, component_variant=self.comp_a_v, quantity=2.0, sequence=10)
        line_b = await self.BomLine.create(bom=bom, component_variant=self.comp_b_v, quantity=1.0, sequence=20)
        op1 = await self.BomOperation.create(
            bom=bom, name="Assemble", sequence=10, work_center=self.work_center, duration_per_unit=2.0,
        )
        return bom, line_a[0], line_b[0], op1[0]

    # ----- find_bom regression: behave exactly like base when no PLM data -----

    async def test_find_bom_single_unchanged(self):
        bom = (await self.Bom.create(product=self.finished, quantity=1.0))[0]
        found = await self.Bom.find_bom(product=self.finished)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, bom.id)

    async def test_find_bom_variant_preferred_over_template(self):
        template = (await self.Bom.create(product=self.finished, quantity=1.0))[0]
        variant_bom = (await self.Bom.create(
            product=self.finished, product_variant=self.finished_v, quantity=1.0,
        ))[0]
        found = await self.Bom.find_bom(product=self.finished, product_variant=self.finished_v)
        self.assertEqual(found.id, variant_bom.id)
        # With no variant requested, the template-level BOM resolves.
        found_template = await self.Bom.find_bom(product=self.finished)
        self.assertEqual(found_template.id, template.id)

    async def test_find_bom_lowest_sequence_when_tied(self):
        first = (await self.Bom.create(product=self.finished, quantity=1.0, sequence=10))[0]
        await self.Bom.create(product=self.finished, quantity=1.0, sequence=20)
        found = await self.Bom.find_bom(product=self.finished)
        self.assertEqual(found.id, first.id)

    # ----- effectivity + revision selection -----

    async def test_find_bom_skips_superseded(self):
        old = (await self.Bom.create(product=self.finished, quantity=1.0,
                                     version=1, revision_state="Superseded"))[0]
        new = (await self.Bom.create(product=self.finished, quantity=1.0,
                                     version=2, revision_state="Active"))[0]
        found = await self.Bom.find_bom(product=self.finished)
        self.assertEqual(found.id, new.id)

    async def test_find_bom_respects_effectivity_date(self):
        today = date.today()
        future = today + timedelta(days=30)
        current = (await self.Bom.create(product=self.finished, quantity=1.0, version=1))[0]
        upcoming = (await self.Bom.create(product=self.finished, quantity=1.0,
                                          version=2, effective_from=future))[0]
        # Today, the future revision is not yet effective → the current one resolves.
        found_today = await self.Bom.find_bom(product=self.finished)
        self.assertEqual(found_today.id, current.id)
        # On/after the effective date, the higher revision wins.
        found_future = await self.Bom.find_bom(product=self.finished, on_date=future)
        self.assertEqual(found_future.id, upcoming.id)

    # ----- ECO apply -----

    async def test_a_change_to_a_replaced_revision_is_refused(self):
        """Two changes drafted against one revision: applying the second after the first
        cut a new revision from the superseded one — a second live branch of the bill."""
        bom, line_a, _line_b, _op1 = await self._bom_with_lines()
        first = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=first, target="Component", change_action="Update", bom_line=line_a, quantity=5.0)
        second = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=second, target="Component", change_action="Update", bom_line=line_a, quantity=7.0)

        await first.action_apply()
        second = await self.ECO.filter(id=second.id).first()
        with self.assertRaises(UserError):
            await second.action_apply()
        live = await self.Bom.filter(product=self.finished).all()
        self.assertEqual([b.version for b in live], [2], "one live revision, from the first change")

    async def test_eco_apply_clones_and_supersedes(self):
        bom, line_a, line_b, op1 = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        # Update A→5, remove B, add C qty 3, add a Paint operation.
        await self.EcoLine.create(eco=eco, target="Component", change_action="Update", bom_line=line_a, quantity=5.0)
        await self.EcoLine.create(eco=eco, target="Component", change_action="Remove", bom_line=line_b)
        await self.EcoLine.create(eco=eco, target="Component", change_action="Add",
                                  component_variant=self.comp_c_v, quantity=3.0)
        await self.EcoLine.create(eco=eco, target="Operation", change_action="Add",
                                  operation_name="Paint", work_center=self.work_center, duration_per_unit=4.0)

        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(eco.state, "Applied")
        self.assertIsNotNone(eco.new_bom_id)

        new_bom = await self.Bom.filter(id=eco.new_bom_id).first()
        self.assertEqual(new_bom.version, 2)
        self.assertEqual(new_bom.revision_state, "Active")
        self.assertEqual(new_bom.previous_version_id, bom.id)

        # include_archived: applying an ECO retires the revision it supersedes.
        old = await self.Bom.filter(id=bom.id).include_archived().first()
        self.assertEqual(old.revision_state, "Superseded")
        self.assertFalse(old.active)

        new_lines = await self.BomLine.filter(bom=new_bom.id).prefetch_related("component_variant").all()
        by_variant = {l.component_variant_id: l.quantity for l in new_lines}
        self.assertEqual(by_variant.get(self.comp_a_v.id), 5.0)   # updated
        self.assertNotIn(self.comp_b_v.id, by_variant)            # removed
        self.assertEqual(by_variant.get(self.comp_c_v.id), 3.0)   # added

        new_ops = await self.BomOperation.filter(bom=new_bom.id).all()
        self.assertEqual({o.name for o in new_ops}, {"Assemble", "Paint"})

        # Resolution now prefers the new active revision over the superseded one.
        found = await self.Bom.find_bom(product=self.finished)
        self.assertEqual(found.id, new_bom.id)

    async def test_a_revision_carries_each_line_whole(self):
        """The revision builds the same thing: which operation consumes a line, whether it is
        a by-product and its cost share, which variants it is for and what it matches on.
        Only the component and quantity used to be copied, so every applied change quietly
        unhooked components from their operations and turned by-products into inputs."""
        from fullfinity.modules.inventory.tests._variant_fixtures import (
            make_attribute, make_product, variant_with,
        )

        finish, f = await make_attribute("PLM Finish", ["Ash", "Walnut"])
        desk = await make_product("PLM Desk", [(finish, [f["Ash"], f["Walnut"]])], track_inventory=True)
        top = await make_product("PLM Top", [(finish, [f["Ash"], f["Walnut"]])], track_inventory=True)
        bom = (await self.Bom.create(product=desk.id, quantity=1.0))[0]
        op = (await self.BomOperation.create(bom=bom, name="Glue", work_center=self.work_center))[0]
        await self.BomLine.create(
            bom=bom, component_variant=(await variant_with(top, f["Ash"])).id, quantity=1.0,
            operation=op.id, matched_attributes=[["link", [finish.id]]],
        )
        await self.BomLine.create(
            bom=bom, component_variant=self.comp_a_v.id, quantity=1.0, is_byproduct=True,
            cost_share=15.0, variant_values=[["link", [f["Walnut"].id]]],
        )
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=eco, target="Component", change_action="Add",
                                  component_variant=self.comp_c_v, quantity=1.0)
        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        new_lines = await self.BomLine.filter(bom=eco.new_bom_id).prefetch_related(
            "operation", "variant_values", "matched_attributes"
        ).all()
        top_line = next(l for l in new_lines if l.matched_attributes)
        self.assertEqual(top_line.operation.name, "Glue")
        self.assertEqual(top_line.operation.bom_id, eco.new_bom_id)
        self.assertEqual([a.id for a in top_line.matched_attributes], [finish.id])
        byproduct = next(l for l in new_lines if l.is_byproduct)
        self.assertEqual(byproduct.cost_share, 15.0)
        self.assertEqual([v.id for v in byproduct.variant_values], [f["Walnut"].id])

    async def test_a_revision_carries_the_bill_and_its_operations_whole(self):
        """A revision is the previous bill with only the change applied. It used to be rebuilt
        from a list of fields, so an applied change dropped the bill's subcontractor and
        reference, and each operation's Blocked By, alternative machines and instructions —
        on a change that only altered one quantity. Blocked By must point at the REVISION's
        own operations, not the superseded bill's."""
        import base64

        Contact = get_model("Contact")
        WorkCenter = get_model("WorkCenter")
        vendor = (await Contact.create(name="PLM Subcontractor"))[0]
        spare = (await WorkCenter.create(
            name="PLM Spare Station", capacity=1.0, cost_per_hour=40.0, time_efficiency=100.0,
            company=self.company, currency=self.currency,
        ))[0]
        bom, line_a, _line_b, op1 = await self._bom_with_lines()
        await bom.update(subcontractor=vendor.id, reference="EU Assembly")
        pdf = f"spec.pdf;application/pdf;base64,{base64.b64encode(b'%PDF-1.4 spec').decode()}"
        op2 = (await self.BomOperation.create(
            bom=bom, name="Paint", sequence=20, work_center=self.work_center,
            duration_per_unit=1.0, blocked_by=[["link", [op1.id]]],
            alternative_work_centers=[["link", [spare.id]]],
            worksheet="<p>Two coats</p>", worksheet_document=pdf,
        ))[0]

        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=eco, target="Component", change_action="Update",
                                  bom_line=line_a, quantity=7.0)
        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        new_bom = await self.Bom.filter(id=eco.new_bom_id).first()
        self.assertEqual(new_bom.subcontractor_id, vendor.id)
        self.assertEqual(new_bom.reference, "EU Assembly")
        self.assertEqual(new_bom.version, 2)

        ops = {o.name: o for o in await self.BomOperation.filter(bom=new_bom.id).prefetch_related(
            "blocked_by", "alternative_work_centers").all()}
        paint, assemble = ops["Paint"], ops["Assemble"]
        self.assertNotEqual(paint.id, op2.id)
        self.assertEqual([o.id for o in paint.blocked_by], [assemble.id])
        self.assertEqual([w.id for w in paint.alternative_work_centers], [spare.id])
        self.assertEqual(paint.worksheet, "<p>Two coats</p>")
        self.assertIsNotNone(paint.worksheet_document)

        # The superseded bill keeps its own routing.
        old_paint = await self.BomOperation.filter(id=op2.id).prefetch_related("blocked_by").first()
        self.assertEqual([o.id for o in old_paint.blocked_by], [op1.id])

        lines = await self.BomLine.filter(bom=new_bom.id).all()
        self.assertEqual({l.component_variant_id: l.quantity for l in lines},
                         {self.comp_a_v.id: 7.0, self.comp_b_v.id: 1.0})

    async def test_removing_an_operation_unhooks_its_lines_on_the_revision_only(self):
        bom, line_a, _line_b, op1 = await self._bom_with_lines()
        await line_a.update(operation=op1.id)
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=eco, target="Operation", change_action="Remove", bom_operation=op1)
        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(await self.BomOperation.filter(bom=eco.new_bom_id).count(), 0)
        copied = await self.BomLine.filter(bom=eco.new_bom_id, component_variant=self.comp_a_v.id).first()
        self.assertIsNone(copied.operation_id)
        original = await self.BomLine.filter(id=line_a.id).first()
        self.assertEqual(original.operation_id, op1.id)

    async def test_future_effective_date_keeps_the_current_revision_in_force(self):
        """An ECO applied with next month's effective date must not change what is built
        today. Retiring the prior revision on apply left only the not-yet-effective one,
        which the resolver fell back to — so today's orders used next month's bill."""
        today = date.today()
        effective = today + timedelta(days=30)
        bom, line_a, _b, _op = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company, effective_date=effective))[0]
        await self.EcoLine.create(eco=eco, target="Component", change_action="Update",
                                  bom_line=line_a, quantity=5.0)
        await eco.action_apply()
        eco = await self.ECO.filter(id=eco.id).first()

        old = await self.Bom.filter(id=bom.id).first()
        self.assertTrue(old.active)
        self.assertEqual(old.revision_state, "Active")
        self.assertEqual(old.effective_to, effective)

        self.assertEqual((await self.Bom.find_bom(product=self.finished)).id, bom.id)
        self.assertEqual(
            (await self.Bom.find_bom(product=self.finished, on_date=effective)).id, eco.new_bom_id
        )

        # Before the date passes, the daily job leaves it alone...
        await self.Bom.retire_lapsed_revisions()
        self.assertTrue((await self.Bom.filter(id=bom.id).first()).active)
        # ...and once it has lapsed, retires it the way an immediate apply does.
        await old.update(effective_to=today - timedelta(days=1))
        await self.Bom.retire_lapsed_revisions()
        old = await self.Bom.filter(id=bom.id).include_archived().first()
        self.assertEqual(old.revision_state, "Superseded")
        self.assertFalse(old.active)

    async def test_retire_job_leaves_a_standalone_end_date_alone(self):
        """An end date set by hand on a bill nothing replaced is not a lapsed revision."""
        bom = (await self.Bom.create(product=self.finished, quantity=1.0,
                                     effective_to=date.today() - timedelta(days=3)))[0]
        await self.Bom.retire_lapsed_revisions()
        bom = await self.Bom.filter(id=bom.id).first()
        self.assertTrue(bom.active)
        self.assertEqual(bom.revision_state, "Active")

    async def test_eco_diff_payload(self):
        bom, line_a, line_b, op1 = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=eco, target="Component", change_action="Remove", bom_line=line_b)
        await self.EcoLine.create(eco=eco, target="Component", change_action="Add",
                                  component_variant=self.comp_c_v, quantity=3.0)

        diff = await _ApiInvoker("EcoDiffData").ui_diff(eco.id)
        statuses = {row["name"]: row["status"] for row in diff["components"]}
        self.assertEqual(statuses.get("PLM Component B"), "Removed")
        self.assertEqual(statuses.get("PLM Component C"), "Added")
        self.assertEqual(statuses.get("PLM Component A"), "Unchanged")
        self.assertEqual(diff["old_version"], 1)
        self.assertEqual(diff["new_version"], 2)

    # ----- phase 2: engineering documents -----

    async def test_documents_released_on_apply(self):
        bom, *_ = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        ED = get_model("EngineeringDocument")
        doc = (await ED.create(company=self.company, name="Drawing A", document_type="Drawing", eco=eco, revision_state="Draft"))[0]

        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        doc = await ED.filter(id=doc.id).first()
        self.assertEqual(doc.revision_state, "Active")
        self.assertEqual(doc.bom_id, eco.new_bom_id)
        self.assertEqual(doc.bom_version, 2)

    async def test_document_supersede_chain_on_apply(self):
        bom, *_ = await self._bom_with_lines()
        ED = get_model("EngineeringDocument")
        v1 = (await ED.create(company=self.company, name="Spec", document_type="Specification", revision_state="Active", version=1, bom=bom))[0]
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await ED.create(company=self.company, name="Spec", document_type="Specification", revision_state="Draft",
                        version=2, previous_version=v1, eco=eco)

        await eco.action_apply()

        v1 = await ED.filter(id=v1.id).first()
        self.assertEqual(v1.revision_state, "Superseded")

    async def test_document_release_supersedes_previous(self):
        ED = get_model("EngineeringDocument")
        v1 = (await ED.create(company=self.company, name="WI", document_type="Work Instruction", revision_state="Active", version=1))[0]
        v2 = (await ED.create(company=self.company, name="WI", document_type="Work Instruction", revision_state="Draft",
                              version=2, previous_version=v1))[0]

        await v2.action_release()

        v1 = await ED.filter(id=v1.id).first()
        v2 = await ED.filter(id=v2.id).first()
        self.assertEqual(v2.revision_state, "Active")
        self.assertEqual(v1.revision_state, "Superseded")

    async def test_diff_includes_documents(self):
        bom, *_ = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        ED = get_model("EngineeringDocument")
        await ED.create(company=self.company, name="New Drawing", document_type="Drawing", eco=eco, revision_state="Draft")

        diff = await _ApiInvoker("EcoDiffData").ui_diff(eco.id)
        self.assertEqual(len(diff["documents"]), 1)
        self.assertEqual(diff["documents"][0]["status"], "Add")

    # ----- line completeness: an ECO can never silently apply nothing -----

    async def test_incomplete_line_is_refused_at_write(self):
        """The bug this guards: `action_apply` skips a line whose subject is unset,
        so an ECO could reach Applied — cutting a new revision and superseding the
        current one — while carrying none of the entered changes."""
        from fullfinity.engine.exceptions import ValidationError

        bom, *_ = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]

        # Add a component without naming one.
        with self.assertRaises(ValidationError):
            await self.EcoLine.create(eco=eco, target="Component", change_action="Add", quantity=1.0)
        # Remove a component without naming the line to remove.
        with self.assertRaises(ValidationError):
            await self.EcoLine.create(eco=eco, target="Component", change_action="Remove")
        # Add an operation with no work center.
        with self.assertRaises(ValidationError):
            await self.EcoLine.create(eco=eco, target="Operation", change_action="Add",
                                      operation_name="Paint")
        # A zero quantity places nothing on the new revision.
        with self.assertRaises(ValidationError):
            await self.EcoLine.create(eco=eco, target="Component", change_action="Add",
                                      component_variant=self.comp_c_v, quantity=0.0)

    async def test_line_must_target_the_ecos_own_bom(self):
        """A line pointing at another BOM's line matched nothing on apply and was
        dropped in silence."""
        from fullfinity.engine.exceptions import ValidationError

        bom, line_a, _line_b, _op = await self._bom_with_lines()
        other_bom = (await self.Bom.create(product=self.comp_a, quantity=1.0))[0]
        eco = (await self.ECO.create(bom=other_bom, company=self.company))[0]

        with self.assertRaises(ValidationError):
            await self.EcoLine.create(eco=eco, target="Component", change_action="Remove",
                                      bom_line=line_a)

    async def test_apply_refuses_a_stale_reference(self):
        """The referenced line was deleted from the BOM after the ECO was drafted."""
        bom, line_a, line_b, _op = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=eco, target="Component", change_action="Remove", bom_line=line_b)

        await line_b.delete()

        from fullfinity.engine.exceptions import UserError
        with self.assertRaises(UserError):
            await eco.action_apply()

        # And nothing was committed — the source BOM is untouched.
        bom = await self.Bom.filter(id=bom.id).first()
        self.assertEqual(bom.revision_state, "Active")

    async def test_apply_refuses_an_empty_eco(self):
        from fullfinity.engine.exceptions import UserError

        bom, *_ = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        with self.assertRaises(UserError):
            await eco.action_apply()

    # ----- change_type is derived, so it can never contradict the lines -----

    async def test_change_type_follows_the_lines(self):
        bom, line_a, line_b, op1 = await self._bom_with_lines()

        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        self.assertEqual(eco.change_type, "Other")            # nothing entered yet

        # Components only, quantities only → "Quantity".
        await self.EcoLine.create(eco=eco, target="Component", change_action="Update",
                                  bom_line=line_a, quantity=5.0)
        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(eco.change_type, "Quantity")

        # Adding a component changes the shape of the BOM → "Component".
        await self.EcoLine.create(eco=eco, target="Component", change_action="Add",
                                  component_variant=self.comp_c_v, quantity=1.0)
        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(eco.change_type, "Component")

        # An operation line alongside components → "Mixed", not the stale "Component".
        await self.EcoLine.create(eco=eco, target="Operation", change_action="Remove",
                                  bom_operation=op1)
        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(eco.change_type, "Mixed")

    async def test_change_type_operations_only(self):
        bom, _a, _b, op1 = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        await self.EcoLine.create(eco=eco, target="Operation", change_action="Remove",
                                  bom_operation=op1)
        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(eco.change_type, "Operation")

    # ----- a submitted ECO is frozen: the approval must mean something -----

    async def _draft_eco_with_a_change(self):
        bom, line_a, _b, _op = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, company=self.company))[0]
        line = (await self.EcoLine.create(eco=eco, target="Component", change_action="Update",
                                          bom_line=line_a, quantity=5.0))[0]
        return bom, eco, line

    async def test_draft_eco_is_editable(self):
        _bom, eco, line = await self._draft_eco_with_a_change()
        await eco.update(effective_date=date.today())
        await line.update(quantity=9.0)
        line = await self.EcoLine.filter(id=line.id).first()
        self.assertEqual(line.quantity, 9.0)

    async def test_submitted_eco_is_frozen(self):
        """Reviewers judge a specific set of changes; editing under them would make the
        review meaningless."""
        from fullfinity.engine.exceptions import FullfinityError

        _bom, eco, line = await self._draft_eco_with_a_change()
        await eco.action_submit()

        eco = await self.ECO.filter(id=eco.id).first()
        line = await self.EcoLine.filter(id=line.id).first()
        async with self.act_as_role("plm_user_group"):
            type(self).env.active_company_ids = [self.company.id]
            with self.assertRaises(FullfinityError):
                await eco.update(effective_date=date.today())
            with self.assertRaises(FullfinityError):
                await line.update(quantity=99.0)

    async def test_approved_eco_is_frozen(self):
        """The worst case: editing after sign-off means the revision that gets cut is not
        the one anybody approved."""
        from fullfinity.engine.exceptions import FullfinityError

        _bom, eco, line = await self._draft_eco_with_a_change()
        await eco.action_submit()
        await eco.action_approve()

        line = await self.EcoLine.filter(id=line.id).first()
        async with self.act_as_role("plm_user_group"):
            type(self).env.active_company_ids = [self.company.id]
            with self.assertRaises(FullfinityError):
                await line.update(quantity=99.0)
            with self.assertRaises(FullfinityError):
                await self.EcoLine.create(eco=eco, target="Component", change_action="Add",
                                          component_variant=self.comp_c_v, quantity=1.0)

    async def test_reset_to_draft_reopens_editing(self):
        """The freeze must not be a dead end — changing your mind stays possible, it just
        has to withdraw the proposal from review first."""
        _bom, eco, line = await self._draft_eco_with_a_change()
        await eco.action_submit()
        await eco.action_approve()

        await eco.action_draft()

        line = await self.EcoLine.filter(id=line.id).first()
        async with self.act_as_role("plm_user_group"):
            type(self).env.active_company_ids = [self.company.id]
            await line.update(quantity=42.0)
        line = await self.EcoLine.filter(id=line.id).first()
        self.assertEqual(line.quantity, 42.0)

    async def test_apply_still_works_from_the_frozen_approved_state(self):
        """The freeze must not block the ECO's own lifecycle: action_apply runs from
        Approved and has to record the revision it produced."""
        _bom, eco, _line = await self._draft_eco_with_a_change()
        await eco.action_submit()
        await eco.action_approve()

        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        self.assertEqual(eco.state, "Applied")
        self.assertIsNotNone(eco.new_bom_id)

    async def test_superseded_revision_is_archived(self):
        """A superseded revision is retired, not just labelled. Otherwise every applied
        ECO leaves another row for the same product in the BOM list and the reader has to
        work out which one is live."""
        _bom, eco, _line = await self._draft_eco_with_a_change()
        src_id = eco.bom_id
        await eco.action_submit()
        await eco.action_approve()
        await eco.action_apply()

        # It is gone from the default queryset — which IS the point: that same filter is
        # what keeps it out of the BOM list.
        self.assertIsNone(await self.Bom.filter(id=src_id).first())

        # But archiving is not deletion: the revision is still readable, so manufacturing
        # orders built on it still resolve their components.
        old = await self.Bom.filter(id=src_id).include_archived().first()
        self.assertIsNotNone(old)
        self.assertEqual(old.revision_state, "Superseded")
        self.assertFalse(old.active)

        # And the new revision is the live one.
        eco = await self.ECO.filter(id=eco.id).first()
        new = await self.Bom.filter(id=eco.new_bom_id).first()
        self.assertTrue(new.active)
        self.assertEqual(new.revision_state, "Active")

    async def test_resolution_still_finds_the_new_revision_after_archiving(self):
        """Archiving the old revision must not break find_bom — it resolves active,
        non-superseded revisions, so the newest one must still win."""
        _bom, eco, _line = await self._draft_eco_with_a_change()
        await eco.action_submit()
        await eco.action_approve()
        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        found = await self.Bom.find_bom(product=self.finished)
        self.assertIsNotNone(found, "resolution must not come back empty")
        self.assertEqual(found.id, eco.new_bom_id)

    # ----- BoM identity and duplication -----

    async def test_reference_distinguishes_boms_for_one_product(self):
        """A product can carry several BoMs; without a reference every one of them shows
        the same display name in every list, picker and message line."""
        plain = (await self.Bom.create(product=self.finished, quantity=1.0))[0]
        retail = (await self.Bom.create(product=self.finished, quantity=1.0,
                                        reference="Retail Kit"))[0]
        await plain.get_display_name()
        await retail.get_display_name()
        self.assertNotEqual(plain.display_name, retail.display_name)
        self.assertIn("Retail Kit", retail.display_name)

    async def test_effectivity_window_cannot_end_before_it_starts(self):
        """An inverted window matches no date at all, and nothing downstream complains —
        the BoM just silently stops resolving."""
        from fullfinity.engine.exceptions import ValidationError

        today = date.today()
        with self.assertRaises(ValidationError):
            await self.Bom.create(product=self.finished, quantity=1.0,
                                  effective_from=today, effective_to=today - timedelta(days=1))

        # The same window on an existing record is refused too, not just at create.
        bom = (await self.Bom.create(product=self.finished, quantity=1.0,
                                     effective_from=today))[0]
        with self.assertRaises(ValidationError):
            await bom.update(effective_to=today - timedelta(days=5))

        # A window that starts and ends on the same day is legitimate.
        await bom.update(effective_to=today)

    async def test_clone_does_not_inherit_the_revision_chain(self):
        """Duplicating a superseded revision was producing a superseded duplicate —
        archived on arrival, and claiming an ancestry it has nothing to do with."""
        _bom, eco, _line = await self._draft_eco_with_a_change()
        src_id = eco.bom_id
        await eco.action_submit()
        await eco.action_approve()
        await eco.action_apply()

        superseded = await self.Bom.filter(id=src_id).include_archived().first()
        self.assertEqual(superseded.revision_state, "Superseded")

        # clone() returns the new Model instance directly (not a RecordList).
        copy = await superseded.clone()
        self.assertIsNotNone(copy, "cloning an archived (superseded) BoM returned nothing")
        copy = await self.Bom.filter(id=copy.id).include_archived().first()

        self.assertEqual(copy.revision_state, "Active", "a duplicate is a new BoM, not a superseded one")
        self.assertTrue(copy.active, "a duplicate must not arrive archived")
        self.assertEqual(copy.version, 1)
        self.assertIsNone(copy.previous_version_id)
        self.assertIsNone(copy.eco_id)
        self.assertIsNone(copy.effective_to)
        # The components ARE the bill of materials, so they must still come across.
        await copy.fetch_related("lines")
        self.assertTrue(copy.lines, "cloning a BoM must still copy its components")

    async def test_clone_of_a_live_bom_returns_a_record(self):
        """Control for the archived case above — isolates whether clone() is broken for
        archived sources specifically or in general."""
        bom, *_ = await self._bom_with_lines()
        copy = await bom.clone()
        self.assertIsNotNone(copy)
        self.assertNotEqual(copy.id, bom.id)
