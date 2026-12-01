# SPDX-License-Identifier: Apache-2.0
"""
Cross-company relations are reported as typed access state, never faked as empty.

A record you can read may reference records in a company you haven't selected. The engine must
distinguish "you can't see this" from "there are none", without leaking the hidden data:

  ManyToOne/OneToOne -> {id, restricted, restricted_company} and NOTHING else (no name at all)
  OneToMany/ManyToMany -> the members are withheld and the FIELD reports the owning company
                          NAMES only (never ids, never a count, never placeholder rows)

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_restricted
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import serialize


class TestRestrictedRelations(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")

        self.company_a = await Company.filter(identifier="restrict_company_a").first()
        if not self.company_a:
            self.company_a = await Company.create(name="Restrict Co A", identifier="restrict_company_a")
        self.company_b = await Company.filter(identifier="restrict_company_b").first()
        if not self.company_b:
            self.company_b = await Company.create(name="Restrict Co B", identifier="restrict_company_b")

        # A shared (company-less) parent so its children can legitimately span both companies —
        # the realistic cross-company collection.
        self.shared = (await Contact.create(name="Restricted Parent Co", company=None))[0]
        # One child in each company. `parent` is Contact's self-referential hierarchy relation,
        # so `children` is a company-scoped collection hanging off a shared parent.
        self.child_a = (await Contact.create(name="Child In A", company=self.company_a, parent=self.shared.id))[0]
        self.child_b = (await Contact.create(name="Child In B", company=self.company_b, parent=self.shared.id))[0]

    async def test_o2m_withholds_members_and_reports_only_company_names(self):
        """Cross-company children are withheld, and the field names their company — not a count."""
        Contact = get_model("Contact")
        env = env_ctx.get()
        original = env.active_company_ids
        env.active_company_ids = [self.company_a.id]
        try:
            parent = await Contact.filter(id=self.shared.id).prefetch_related("contacts").first()
            child_ids = [c.id for c in (parent.contacts or [])]

            self.assertIn(self.child_a.id, child_ids, "a child in an ACTIVE company must still be returned")
            self.assertNotIn(
                self.child_b.id, child_ids,
                "a child in a non-active company must NOT be returned as a member",
            )

            reported = getattr(parent, "_restricted_relations", {}).get("contacts") or []
            self.assertIn(
                "Restrict Co B", reported,
                "the field must name the company owning the hidden child, so an incomplete "
                "collection isn't mistaken for a complete one",
            )
            # Only company NAMES — a count would disclose the other company's volume.
            self.assertNotIn("Restrict Co A", reported, "visible companies are not 'restricted'")
            for value in reported:
                self.assertIsInstance(value, str)
        finally:
            env.active_company_ids = original

    async def test_serialized_payload_carries_names_not_ids_or_counts(self):
        """The wire format exposes which company — never the hidden ids or how many."""
        Contact = get_model("Contact")
        env = env_ctx.get()
        original = env.active_company_ids
        env.active_company_ids = [self.company_a.id]
        try:
            parent = await Contact.filter(id=self.shared.id).prefetch_related("contacts").first()
            payload = await serialize(parent, ["contacts"])
            reported = (payload.get("_restricted_relations") or {}).get("contacts") or []
            self.assertEqual(reported, ["Restrict Co B"])

            serialized_ids = [c.get("id") for c in (payload.get("contacts") or [])]
            self.assertNotIn(
                self.child_b.id, serialized_ids,
                "the hidden child's id must never reach the client",
            )
        finally:
            env.active_company_ids = original

    async def test_no_probe_when_company_isolation_is_not_in_force(self):
        """With no active-company scope nothing is restricted — single-company installs pay nothing."""
        Contact = get_model("Contact")
        env = env_ctx.get()
        original = env.active_company_ids
        env.active_company_ids = []
        try:
            parent = await Contact.filter(id=self.shared.id).prefetch_related("contacts").first()
            self.assertFalse(
                getattr(parent, "_restricted_relations", None),
                "no active-company scope means no isolation, so nothing may be reported restricted",
            )
        finally:
            env.active_company_ids = original
