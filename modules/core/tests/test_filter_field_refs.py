# SPDX-License-Identifier: Apache-2.0
"""A view `filter:` referencing the current record must have those values FETCHED.

A relation picker's `filter:` may point at the record being edited — bracketed
(`Q(company__in=[company])`) or bare on the right of an operator
(`Q(product=product_variant__product)`). The client substitutes the record's value in;
when it cannot resolve one it degrades the whole filter to "match nothing", which the
user sees as a picker that opens empty with no error anywhere.

Resolution therefore depends entirely on the referenced path being in the view's fetch
list, and a relation is only serialized onto its parent when its OWN full path was
requested. So both spellings must be extracted, and each must be emitted in full.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.q_expression_utils import extract_dynamic_field_refs_from_filter


class TestFilterFieldRefExtraction(TestCase):
    async def test_bare_nested_ref_is_extracted_in_full(self):
        """The lot picker on a transfer line: Q(product=product_variant__product)."""
        refs = extract_dynamic_field_refs_from_filter("Q(product=product_variant__product)")
        self.assertIn("product_variant", refs)
        self.assertIn(
            "product_variant__product",
            refs,
            "the leaf relation is dropped from serialization unless its full path is requested",
        )

    async def test_bracketed_nested_ref_is_extracted_in_full(self):
        refs = extract_dynamic_field_refs_from_filter("Q(currency__eq=[contact__company])")
        self.assertIn("contact", refs)
        self.assertIn("contact__company", refs)

    async def test_plain_field_ref(self):
        self.assertEqual(
            sorted(extract_dynamic_field_refs_from_filter("Q(companies__in=[company])")),
            ["company"],
        )

    async def test_left_hand_paths_are_not_extracted(self):
        """The left of an operator names fields on the RELATED model being searched —
        fetching them off the current record would be meaningless."""
        refs = extract_dynamic_field_refs_from_filter("Q(is_customer=True) & Q(state__eq='Draft')")
        self.assertEqual(refs, [])

    async def test_literals_are_not_field_refs(self):
        self.assertEqual(extract_dynamic_field_refs_from_filter("Q(active=True)"), [])
        self.assertEqual(extract_dynamic_field_refs_from_filter("Q(parent=None)"), [])

    async def test_parent_refs_stay_out_of_this_record_fetch_list(self):
        """`_parent.` / `parent.` resolve against the parent form, not this record."""
        refs = extract_dynamic_field_refs_from_filter("Q(companies__in=[parent.company])")
        self.assertNotIn("company", refs)
