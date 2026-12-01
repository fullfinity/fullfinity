# SPDX-License-Identifier: Apache-2.0
"""Require Customer Selection: no sale may be rung up against nobody.

With `pos_require_customer` on, the register stops defaulting to Walk-in and cannot take
payment until a customer is chosen. The register enforces that at the till; these tests pin
the SERVER backstop, which is what covers the paths a UI cannot: the generic API, an
integration, and a sale rung offline and forwarded later.

The subtle one is `test_register_default_customer_does_not_satisfy_it`. `PosSale.start`
stamps the register's `default_customer` when no customer is passed, so a check placed after
it would pass with a customer the cashier never chose — the requirement silently satisfied by
configuration. The check therefore runs on the INCOMING customer id, before the sale exists.

Run with:
    ./fullfinity-server -c config.yaml test --module pos -k require_customer
"""

import uuid

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package, so a relative import
# raises at load time — and the run still reports OK, with only the exit code dissenting.
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TestPosRequireCustomer(PosTestBase):
    async def _set_required(self, value, company_id=None):
        """Turn the company-scoped toggle on/off for this test's company."""
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value(
            "pos_require_customer", value, company_id=company_id or self.company.id
        )

    async def _ready_register(self):
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        return register, session, variant

    async def _customer(self):
        return await self.Contact.create(name=f"Named {uuid.uuid4().hex[:6]}", is_customer=True)

    async def test_off_by_default_an_anonymous_sale_still_works(self):
        """The setting is an opt-in. Every existing install must keep selling to walk-ins."""
        register, session, variant = await self._ready_register()
        receipt = await self.PosSale.checkout(
            register.id, session["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
            sale_uuid=f"anon-{uuid.uuid4().hex[:8]}",
        )
        self.assertEqual(receipt["state"], "Done")

    async def test_on_an_anonymous_sale_is_refused(self):
        register, session, variant = await self._ready_register()
        await self._set_required(True)
        with self.assertRaises(UserError):
            await self.PosSale.checkout(
                register.id, session["id"],
                lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
                tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
                sale_uuid=f"refuse-{uuid.uuid4().hex[:8]}",
            )

    async def test_on_a_named_customer_goes_through(self):
        register, session, variant = await self._ready_register()
        await self._set_required(True)
        customer = await self._customer()
        receipt = await self.PosSale.checkout(
            register.id, session["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
            customer_id=customer.id,
            sale_uuid=f"named-{uuid.uuid4().hex[:8]}",
        )
        self.assertEqual(receipt["state"], "Done")
        self.assertEqual(receipt["customer"], customer.name)

    async def test_register_default_customer_does_not_satisfy_it(self):
        """The point of the requirement is that a HUMAN chose the customer. `start()` stamps
        the register's `default_customer` when none is given, so a check placed after it
        would be satisfied by configuration and the setting would do nothing."""
        register, session, variant = await self._ready_register()
        fallback = await self._customer()
        await register.update(default_customer=fallback.id)
        await self._set_required(True)
        with self.assertRaises(UserError):
            await self.PosSale.checkout(
                register.id, session["id"],
                lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
                tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
                sale_uuid=f"default-{uuid.uuid4().hex[:8]}",
            )

    async def test_an_already_completed_sale_still_returns_its_receipt(self):
        """Idempotency outranks the check. A sale rung BEFORE the toggle was turned on must
        still return its receipt when the offline queue re-sends it — refusing there would
        strand a sale whose money was already taken."""
        register, session, variant = await self._ready_register()
        sale_uuid = f"queued-{uuid.uuid4().hex[:8]}"
        first = await self.PosSale.checkout(
            register.id, session["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
            sale_uuid=sale_uuid,
        )
        await self._set_required(True)
        again = await self.PosSale.checkout(
            register.id, session["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 50.0}],
            sale_uuid=sale_uuid,
        )
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["state"], "Done")

    async def test_the_register_bootstrap_tells_the_till(self):
        """The register cannot read config per sale — it has to work offline — so the flag
        rides in the bootstrap. Without it the till would default to Walk-in and only find
        out on sync, after the customer has gone."""
        register, _, _ = await self._ready_register()
        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertFalse(boot["register"]["require_customer"])
        await self._set_required(True)
        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertTrue(boot["register"]["require_customer"])
