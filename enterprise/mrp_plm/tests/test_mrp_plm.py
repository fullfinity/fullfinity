"""
mrp_plm tests — BOM versioning, the find_bom effectivity override, and ECO apply.

The load-bearing test is the find_bom regression: with no PLM data present the
resolver must behave exactly like the base resolver (Risk #1 in the scope).

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_plm
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model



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
        bom = await self.Bom.create(product=self.finished, quantity=1.0, type="Normal")
        bom = bom[0]
        line_a = await self.BomLine.create(bom=bom, component_variant=self.comp_a_v, quantity=2.0, sequence=10)
        line_b = await self.BomLine.create(bom=bom, component_variant=self.comp_b_v, quantity=1.0, sequence=20)
        op1 = await self.BomOperation.create(
            bom=bom, name="Assemble", sequence=10, work_center=self.work_center, duration_per_unit=2.0,
        )
        return bom, line_a[0], line_b[0], op1[0]

    # ----- find_bom regression: behave exactly like base when no PLM data -----

    async def test_find_bom_single_unchanged(self):
        bom = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal"))[0]
        found = await self.Bom.find_bom(product=self.finished, type="Normal")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, bom.id)

    async def test_find_bom_variant_preferred_over_template(self):
        template = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal"))[0]
        variant_bom = (await self.Bom.create(
            product=self.finished, product_variant=self.finished_v, quantity=1.0, type="Normal",
        ))[0]
        found = await self.Bom.find_bom(product=self.finished, product_variant=self.finished_v, type="Normal")
        self.assertEqual(found.id, variant_bom.id)
        # With no variant requested, the template-level BOM resolves.
        found_template = await self.Bom.find_bom(product=self.finished, type="Normal")
        self.assertEqual(found_template.id, template.id)

    async def test_find_bom_lowest_sequence_when_tied(self):
        first = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal", sequence=10))[0]
        await self.Bom.create(product=self.finished, quantity=1.0, type="Normal", sequence=20)
        found = await self.Bom.find_bom(product=self.finished, type="Normal")
        self.assertEqual(found.id, first.id)

    # ----- effectivity + revision selection -----

    async def test_find_bom_skips_superseded(self):
        old = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal",
                                     version=1, revision_state="Superseded"))[0]
        new = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal",
                                     version=2, revision_state="Active"))[0]
        found = await self.Bom.find_bom(product=self.finished, type="Normal")
        self.assertEqual(found.id, new.id)

    async def test_find_bom_respects_effectivity_date(self):
        today = date.today()
        future = today + timedelta(days=30)
        current = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal", version=1))[0]
        upcoming = (await self.Bom.create(product=self.finished, quantity=1.0, type="Normal",
                                          version=2, effective_from=future))[0]
        # Today, the future revision is not yet effective → the current one resolves.
        found_today = await self.Bom.find_bom(product=self.finished, type="Normal")
        self.assertEqual(found_today.id, current.id)
        # On/after the effective date, the higher revision wins.
        found_future = await self.Bom.find_bom(product=self.finished, type="Normal", on_date=future)
        self.assertEqual(found_future.id, upcoming.id)

    # ----- ECO apply -----

    async def test_eco_apply_clones_and_supersedes(self):
        bom, line_a, line_b, op1 = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, change_type="Component"))[0]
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

        old = await self.Bom.filter(id=bom.id).first()
        self.assertEqual(old.revision_state, "Superseded")

        new_lines = await self.BomLine.filter(bom=new_bom.id).prefetch_related("component_variant").all()
        by_variant = {l.component_variant_id: l.quantity for l in new_lines}
        self.assertEqual(by_variant.get(self.comp_a_v.id), 5.0)   # updated
        self.assertNotIn(self.comp_b_v.id, by_variant)            # removed
        self.assertEqual(by_variant.get(self.comp_c_v.id), 3.0)   # added

        new_ops = await self.BomOperation.filter(bom=new_bom.id).all()
        self.assertEqual({o.name for o in new_ops}, {"Assemble", "Paint"})

        # Resolution now prefers the new active revision over the superseded one.
        found = await self.Bom.find_bom(product=self.finished, type="Normal")
        self.assertEqual(found.id, new_bom.id)

    async def test_eco_diff_payload(self):
        bom, line_a, line_b, op1 = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, change_type="Component"))[0]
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
        eco = (await self.ECO.create(bom=bom, change_type="Other"))[0]
        ED = get_model("EngineeringDocument")
        doc = (await ED.create(name="Drawing A", document_type="Drawing", eco=eco, revision_state="Draft"))[0]

        await eco.action_apply()

        eco = await self.ECO.filter(id=eco.id).first()
        doc = await ED.filter(id=doc.id).first()
        self.assertEqual(doc.revision_state, "Active")
        self.assertEqual(doc.bom_id, eco.new_bom_id)
        self.assertEqual(doc.bom_version, 2)

    async def test_document_supersede_chain_on_apply(self):
        bom, *_ = await self._bom_with_lines()
        ED = get_model("EngineeringDocument")
        v1 = (await ED.create(name="Spec", document_type="Specification", revision_state="Active", version=1, bom=bom))[0]
        eco = (await self.ECO.create(bom=bom, change_type="Other"))[0]
        await ED.create(name="Spec", document_type="Specification", revision_state="Draft",
                        version=2, previous_version=v1, eco=eco)

        await eco.action_apply()

        v1 = await ED.filter(id=v1.id).first()
        self.assertEqual(v1.revision_state, "Superseded")

    async def test_document_release_supersedes_previous(self):
        ED = get_model("EngineeringDocument")
        v1 = (await ED.create(name="WI", document_type="Work Instruction", revision_state="Active", version=1))[0]
        v2 = (await ED.create(name="WI", document_type="Work Instruction", revision_state="Draft",
                              version=2, previous_version=v1))[0]

        await v2.action_release()

        v1 = await ED.filter(id=v1.id).first()
        v2 = await ED.filter(id=v2.id).first()
        self.assertEqual(v2.revision_state, "Active")
        self.assertEqual(v1.revision_state, "Superseded")

    async def test_diff_includes_documents(self):
        bom, *_ = await self._bom_with_lines()
        eco = (await self.ECO.create(bom=bom, change_type="Other"))[0]
        ED = get_model("EngineeringDocument")
        await ED.create(name="New Drawing", document_type="Drawing", eco=eco, revision_state="Draft")

        diff = await _ApiInvoker("EcoDiffData").ui_diff(eco.id)
        self.assertEqual(len(diff["documents"]), 1)
        self.assertEqual(diff["documents"][0]["status"], "Add")
