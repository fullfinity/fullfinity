# SPDX-License-Identifier: Apache-2.0
"""Every picker that chooses a PARTY excludes addresses.

`is_customer` / `is_vendor` mark a commercial tree: a customer's people AND its delivery
addresses all carry the flag, because one record answering "is this a customer?" two
different ways depending on which row you read is what makes a search or a report
untrustworthy.

The consequence is that `Q(is_customer=True)` alone no longer means "somebody who can owe
you money" — a place matches it too. So a relation that picks a party has to say so, and
this test is what keeps that uniform: a new picker written the obvious way fails here
instead of quietly offering every delivery address as a customer.

A *list* filter is deliberately not covered — the Customers list showing a customer's
addresses alongside its people is the point of the flag.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_party_pickers
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.models import all_registered_models
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase

ADDRESS_CLAUSE = "entity_type__neq='Address'"


def _party_pickers():
    """(model, field, scope) for every relation to Contact scoped by a commercial flag.

    Reads the composed model, so it sees the fields a module contributed by inheritance
    too. Only models the running database actually installed are visible — which is why
    the count check below stands down on a run scoped to one module, and why the full
    suite is the run that enforces this.
    """
    found = []
    seen = set()
    for model_class in all_registered_models():
        name = model_class.__name__
        if name in seen:
            continue
        seen.add(name)
        try:
            composed = get_model(name)
        except Exception:
            continue  # a module not installed in this database
        for field_name, field in (composed._fields or {}).items():
            scope = getattr(field, "filter", None)
            related = getattr(field, "related_model", None)
            if not isinstance(scope, str) or related != "Contact":
                continue
            if "is_customer=True" in scope or "is_vendor=True" in scope:
                found.append((name, field_name, scope))
    return found


class TestPartyPickers(TestCase):
    async def test_every_party_picker_excludes_addresses(self):
        offenders = [
            f"{model}.{field} → {scope}"
            for model, field, scope in _party_pickers()
            if ADDRESS_CLAUSE not in scope
        ]

        self.assertEqual(
            offenders,
            [],
            "A picker scoped by is_customer/is_vendor also matches the customer's own "
            "addresses, which are places, not parties. Add & Q(entity_type__neq='Address'):\n"
            + "\n".join(offenders),
        )

    async def test_the_scan_finds_the_pickers_it_guards(self):
        """Guards the guard — a scan that matched nothing would pass forever.

        The pickers live in the apps (sales, purchase, invoicing, …), so this only has
        something to count on a run that installed them: the full suite, which is the
        canonical one. A `--module core` run legitimately sees none.
        """
        found = {(model, field) for model, field, _scope in _party_pickers()}
        # Named pickers, not a count: how many there are depends on which apps the run
        # installed (a narrow `affected` set with Sales and Purchase but few other apps
        # holds a dozen), while these two exist whenever their apps do.
        expected = set()
        for model, field in (("SaleOrder", "contact"), ("PurchaseOrder", "vendor")):
            try:
                get_model(model)
            except Exception:
                continue  # that app is not installed in this run
            expected.add((model, field))
        if not expected:
            self.skipTest("neither the customer- nor the vendor-picker app is installed in this run — full suite enforces it")
        self.assertEqual(expected - found, set(), "the scan no longer finds the pickers it guards")

    async def test_a_flagged_address_is_not_selectable_as_a_customer(self):
        """The scope is checked by running it, not by reading the string."""
        Contact = get_model("Contact")
        company = await Contact.create(name="Picker Corp", entity_type="Company", is_customer=True)
        address = await Contact.create(
            name="Picker Depot", entity_type="Address", parent=company[0].id
        )
        self.assertTrue(address[0].is_customer, "fixture no longer exercises the case")

        selectable = await Contact.filter(
            Q(is_customer=True) & Q(entity_type__neq="Address")
        ).all()

        ids = [c.id for c in selectable]
        self.assertIn(company[0].id, ids)
        self.assertNotIn(address[0].id, ids)


class TestCommercialFlagsReachEveryChild(TestCase):
    async def test_an_address_under_a_customer_is_flagged(self):
        Contact = get_model("Contact")
        company = await Contact.create(name="Flagged Corp", entity_type="Company", is_customer=True)

        address = await Contact.create(
            name="Flagged Depot", entity_type="Address", parent=company[0].id
        )

        self.assertTrue(address[0].is_customer)

    async def test_flipping_a_company_reaches_its_addresses(self):
        Contact = get_model("Contact")
        company = await Contact.create(name="Later Corp", entity_type="Company", is_customer=False)
        address = await Contact.create(
            name="Later Depot", entity_type="Address", parent=company[0].id
        )
        self.assertFalse(address[0].is_customer)

        await company.update(is_customer=True, is_vendor=True)

        address = await Contact.filter(id=address[0].id).first()
        self.assertTrue(address.is_customer)
        self.assertTrue(address.is_vendor)


class TestFlagBackfill(TestCase):
    """The `data` ledger entry that carries the flags onto rows created before this."""

    async def test_the_backfill_settles_a_stale_tree(self):
        from fullfinity.engine.context import env_ctx
        from fullfinity.modules.core.migrations import flag_addresses_under_commercial_contacts

        Contact = get_model("Contact")
        company = await Contact.create(name="Legacy Corp", entity_type="Company", is_customer=True)
        person = await Contact.create(
            name="Legacy Person", entity_type="Person", parent=company[0].id
        )
        depot = await Contact.create(name="Legacy Depot", entity_type="Address", parent=company[0].id)
        site = await Contact.create(name="Legacy Site", entity_type="Address", parent=person[0].id)

        # What an older database looks like: children left unflagged under a customer.
        await Contact.update([depot[0], site[0], person[0]], is_customer=False, is_vendor=False)
        self.assertFalse((await Contact.filter(id=depot[0].id).first()).is_customer)

        await flag_addresses_under_commercial_contacts(env_ctx.get())

        for record in (person, depot, site):
            settled = await Contact.filter(id=record[0].id).first()
            self.assertTrue(settled.is_customer, f"{settled.name} was left behind")
