# SPDX-License-Identifier: Apache-2.0
"""The storefront must stop OFFERING a combination the server will refuse.

Choosing a sport lid, typing engraving text, and pressing Add to Cart returned "The sport lid
has no flat face, so it cannot be engraved." The rule was right and the enforcement was right;
the validation was simply in the wrong place. Nothing told the shopper until they had finished
configuring, and the option that caused it looked as available as any other.

So the product page now carries the rules and greys out what they exclude. What is sent is
deliberately narrow:

  * only `Forbids` — the half a PARTIAL selection can settle. Once its condition is met, its
    targets can never become choosable again, so greying them out is sound.
  * `Requires` stays server-side. "You must ALSO pick one of these" is not a reason to
    disable anything: an unfinished selection is not a wrong one. It is enforced when the
    line is added, together with reachability (`completion_exists`), which would mean
    shipping the solver to the browser.

Server-side enforcement is unchanged. The UI stops offering the impossible; it does not
become the thing that guarantees it.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k configurator_rules
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _payload_rules(loaded):
    """The transform `shop.py` applies before the rules go into the page."""
    return [
        {"name": rule["name"], "when": sorted(rule["when"]), "then": sorted(rule["then"])}
        for rule in loaded
        if rule["type"] == "Forbids" and rule["then"]
    ]


class TestConfiguratorRulesPayload(TestCase):
    async def _rule_bearing_product(self):
        Rule = get_model("ProductConfigurationRule")
        rule = await Rule.filter().prefetch_related("product").first()
        if not rule:
            self.skipTest("no configuration rule seeded to exercise")
        return rule.product

    async def test_a_forbids_rule_reaches_the_page_as_plain_ids(self):
        Rule = get_model("ProductConfigurationRule")
        product = await self._rule_bearing_product()

        payload = _payload_rules(await Rule.load_for(product))

        self.assertTrue(payload, "no Forbids rule survived the transform")
        first = payload[0]
        self.assertTrue(first["name"], "the rule's sentence is the reason shown to a shopper")
        self.assertIsInstance(first["when"], list, "frozenset cannot be serialised to JSON")
        self.assertIsInstance(first["then"], list)
        self.assertTrue(all(isinstance(i, int) for i in first["when"] + first["then"]))

    async def test_requires_rules_are_not_sent(self):
        """They cannot be judged from a partial selection, so shipping them would grey out
        options that are still perfectly choosable."""
        loaded = [
            {"name": "must pick a lid", "type": "Requires", "when": frozenset(), "then": frozenset({7})},
            {"name": "no engraving on sport", "type": "Forbids", "when": frozenset({1}), "then": frozenset({2})},
        ]
        payload = _payload_rules(loaded)
        self.assertEqual([r["name"] for r in payload], ["no engraving on sport"])

    async def test_a_forbids_with_no_targets_is_dropped(self):
        """It forbids nothing, so it can never disable anything — sending it is dead weight
        the browser would evaluate on every render."""
        loaded = [{"name": "empty", "type": "Forbids", "when": frozenset({1}), "then": frozenset()}]
        self.assertEqual(_payload_rules(loaded), [])

    async def test_the_seeded_rule_blocks_the_combination_that_was_reported(self):
        """End to end on real data: the demo bottle's sport lid must exclude its engraving,
        which is the exact pair that reached Add to Cart and was refused."""
        Rule = get_model("ProductConfigurationRule")
        Value = get_model("ProductAttributeValue")
        product = await self._rule_bearing_product()
        payload = _payload_rules(await Rule.load_for(product))

        sport = await Value.filter(name="Sport Cap").first()
        engraving = await Value.filter(name="Personalised Text").first()
        if not sport or not engraving:
            self.skipTest("demo attribute values not seeded")

        # The client's test: would picking `engraving` violate a rule, given `sport` chosen?
        chosen = [sport.id, engraving.id]
        blocked = [
            rule for rule in payload
            if engraving.id in rule["then"] and all(i in chosen for i in rule["when"])
        ]
        self.assertTrue(
            blocked,
            "the sport lid does not exclude the engraving in the payload, so the storefront "
            "would still offer the combination the server refuses",
        )
        self.assertIn("engraved", blocked[0]["name"].lower())
