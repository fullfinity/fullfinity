"""Barcode setup (seed data + __inherit__) and scan-resolution tests."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.barcode.services.gs1 import FNC1


class TestBarcodeSetup(TestCase):
    """Seed data and inherited fields are present after install."""

    async def test_default_gs1_rule_set_seeded(self):
        rs = await get_model("BarcodeRuleSet").filter(identifier="barcode_rule_set_gs1").first()
        self.assertIsNotNone(rs)
        self.assertTrue(rs.is_gs1)

    async def test_default_rules_seeded(self):
        Rule = get_model("BarcodeRule")
        rs = await get_model("BarcodeRuleSet").filter(identifier="barcode_rule_set_gs1").first()
        if not rs:
            self.skipTest("rule set not seeded")
        rules = await Rule.filter(rule_set=rs.id).all()
        self.assertGreaterEqual(len(rules), 7)
        gtin = await Rule.filter(rule_set=rs.id, gs1_ai="01").first()
        self.assertIsNotNone(gtin)
        self.assertEqual(gtin.rule_type, "Product")

    async def test_inherited_config_field(self):
        self.assertIn("barcode_rule_set", get_model("Configuration")._fields)

    async def test_inherited_transfer_type_field(self):
        self.assertIn("print_on_done", get_model("TransferType")._fields)


class TestResolveScan(TestCase):
    """Identity-only scan resolution."""

    async def _gs1_rule_set(self):
        """The seeded GS1 rule set (carries the AI->type rules)."""
        rs = await get_model("BarcodeRuleSet").filter(identifier="barcode_rule_set_gs1").first()
        if not rs:
            self.skipTest("default GS1 rule set not seeded")
        return rs

    async def _make_variant(self, barcode):
        """Create a product (auto-creates one variant) and stamp a barcode on it."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name=f"BC Test {barcode}", default_code=f"BCT-{barcode}")
        variant = await ProductVariant.filter(product=product.id).first()
        await variant.update(barcode=barcode)
        return product, variant

    # ---- plain (non-GS1) resolution ----

    async def test_resolve_plain_variant_barcode(self):
        RuleSet = get_model("BarcodeRuleSet")
        _, variant = await self._make_variant("PLAINBC-001")
        result = await RuleSet.resolve_scan("PLAINBC-001")
        self.assertTrue(result["found"])
        self.assertEqual(result["format"], "plain")
        self.assertEqual(result["product_variant"], variant.id)
        self.assertEqual(result["primary"]["model"], "ProductVariant")

    async def test_resolve_plain_location_barcode(self):
        RuleSet = get_model("BarcodeRuleSet")
        Location = get_model("Location")
        loc = await Location.create(name="Bay A1", location_type="Storage", barcode="LOC-A1-BC")
        result = await RuleSet.resolve_scan("LOC-A1-BC")
        self.assertTrue(result["found"])
        self.assertEqual(result["location"], loc.id)
        self.assertEqual(result["primary"]["type"], "Location")

    async def test_resolve_plain_lot_by_name(self):
        RuleSet = get_model("BarcodeRuleSet")
        Lot = get_model("Lot")
        product, _ = await self._make_variant("LOTHOST-1")
        lot = await Lot.create(name="LOT-XYZ-1", product=product.id, lot_type="Lot")
        result = await RuleSet.resolve_scan("LOT-XYZ-1")
        self.assertTrue(result["found"])
        self.assertEqual(result["lot_id"], lot.id)

    async def test_resolve_not_found(self):
        RuleSet = get_model("BarcodeRuleSet")
        result = await RuleSet.resolve_scan("DOES-NOT-EXIST-ZZZ")
        self.assertFalse(result["found"])
        self.assertIsNone(result["primary"])

    async def test_resolve_empty(self):
        RuleSet = get_model("BarcodeRuleSet")
        result = await RuleSet.resolve_scan("   ")
        self.assertFalse(result["found"])
        self.assertIsNone(result["format"])

    # ---- GS1 resolution (rule-driven typing) ----

    async def test_resolve_gs1_gtin_lot_qty(self):
        RuleSet = get_model("BarcodeRuleSet")
        rs = await self._gs1_rule_set()
        gtin = "09501101020917"
        _, variant = await self._make_variant(gtin)

        s = "01" + gtin + "10LOTG1" + FNC1 + "3007"
        result = await RuleSet.resolve_scan(s, rule_set=rs)

        self.assertEqual(result["format"], "gs1")
        self.assertTrue(result["found"])
        self.assertEqual(result["product_variant"], variant.id)
        self.assertEqual(result["lot"], "LOTG1")
        self.assertEqual(result["quantity"], 7.0)
        # types are assigned from the rule set's rules
        types = {t["type"] for t in result["tokens"]}
        self.assertEqual(types, {"Product", "Lot", "Quantity"})

    async def test_resolve_gs1_weight_typed_from_rule(self):
        """The 310x measure family is typed Weight via the seeded '310x' rule."""
        RuleSet = get_model("BarcodeRuleSet")
        rs = await self._gs1_rule_set()
        gtin = "09501101020931"
        await self._make_variant(gtin)
        result = await RuleSet.resolve_scan("01" + gtin + "3103001250", rule_set=rs)
        self.assertEqual(result["weight"], 1.250)

    async def test_resolve_gs1_lot_scoped_to_product(self):
        RuleSet = get_model("BarcodeRuleSet")
        Lot = get_model("Lot")
        rs = await self._gs1_rule_set()
        gtin = "09501101020924"
        product, variant = await self._make_variant(gtin)
        lot = await Lot.create(name="BATCH-7", product=product.id, lot_type="Lot")
        result = await RuleSet.resolve_scan("01" + gtin + "10BATCH-7", rule_set=rs)
        self.assertEqual(result["product_variant"], variant.id)
        self.assertEqual(result["lot_id"], lot.id)

    async def test_unmapped_ai_dropped(self):
        """Data-driven: an AI with no active rule is not typed (so it's dropped).

        A rule set with only a GTIN rule resolves the GTIN but ignores the lot AI.
        """
        RuleSet = get_model("BarcodeRuleSet")
        Rule = get_model("BarcodeRule")
        rs = await RuleSet.create(name="GTIN-only", is_gs1=True)
        await Rule.create(rule_set=rs.id, name="GTIN", rule_type="Product", gs1_ai="01")

        gtin = "09501101020948"
        _, variant = await self._make_variant(gtin)
        result = await RuleSet.resolve_scan("01" + gtin + "10LOTX", rule_set=rs)

        types = {t["type"] for t in result["tokens"]}
        self.assertEqual(result["product_variant"], variant.id)
        self.assertIn("Product", types)
        self.assertNotIn("Lot", types)
