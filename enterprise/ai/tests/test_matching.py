# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Resolving extracted text to a record — and refusing to when it's ambiguous.

The rule these pin: a blank field on a draft is cheap, and a plausible wrong one is
expensive. A reviewer notices an empty supplier immediately; they do not notice that the
bill was attached to the wrong Acme until the payment goes out.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k matching
"""

from fullfinity.engine.base import ORMError, get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant.matching import resolve, resolve_all


class TestMatching(TestCase):
    async def setUp(self):
        Contact = get_model("Contact")
        self.acme = (await Contact.create(name="Acme Corp Ltd", tax_number="GB123456789",
                                          is_vendor=True))[0]
        self.other = (await Contact.create(name="Beta Supplies", tax_number="GB999999999",
                                           is_vendor=True))[0]

    async def test_exact_match_on_an_identifying_field(self):
        found = await resolve("Contact", "GB123456789", ["tax_number", "name"])
        self.assertEqual(found, self.acme.id)

    async def test_match_is_case_insensitive(self):
        """Documents print names however they like; casing is not a signal."""
        found = await resolve("Contact", "acme corp ltd", ["name"])
        self.assertEqual(found, self.acme.id)

    async def test_surrounding_whitespace_is_ignored(self):
        found = await resolve("Contact", "  Acme Corp Ltd \n", ["name"])
        self.assertEqual(found, self.acme.id)

    async def test_no_match_returns_none(self):
        self.assertIsNone(await resolve("Contact", "Nobody Ltd", ["name"]))

    async def test_empty_text_returns_none_without_querying(self):
        self.assertIsNone(await resolve("Contact", "", ["name"]))
        self.assertIsNone(await resolve("Contact", "   ", ["name"]))

    async def test_ambiguous_match_returns_none_rather_than_picking(self):
        """Two records match — leave it blank for the human instead of choosing one."""
        Contact = get_model("Contact")
        await Contact.create(name="Acme Corp Ltd", tax_number="GB000000000", is_vendor=True)
        self.assertIsNone(await resolve("Contact", "Acme Corp Ltd", ["name"]))

    async def test_identifying_field_wins_before_an_ambiguous_name(self):
        """An ambiguous field is skipped, not fatal — a stronger one earlier still resolves."""
        Contact = get_model("Contact")
        await Contact.create(name="Acme Corp Ltd", tax_number="GB000000000", is_vendor=True)
        found = await resolve("Contact", "GB123456789", ["tax_number", "name"])
        self.assertEqual(found, self.acme.id)

    async def test_domain_narrows_the_search(self):
        Contact = get_model("Contact")
        customer = (await Contact.create(name="Gamma Trading", is_customer=True, is_vendor=False))[0]
        self.assertEqual(await resolve("Contact", "Gamma Trading", ["name"]), customer.id)
        self.assertIsNone(
            await resolve("Contact", "Gamma Trading", ["name"], filter_q=Q(is_vendor=True))
        )

    async def test_unknown_field_raises_rather_than_failing_at_query_time(self):
        with self.assertRaises(ORMError):
            await resolve("Contact", "Acme Corp Ltd", ["not_a_field"])

    async def test_resolve_all_keys_by_text_and_deduplicates(self):
        found = await resolve_all(
            "Contact",
            ["Acme Corp Ltd", "Acme Corp Ltd", "Beta Supplies", None, ""],
            ["name"],
        )
        self.assertEqual(found, {"Acme Corp Ltd": self.acme.id, "Beta Supplies": self.other.id})
