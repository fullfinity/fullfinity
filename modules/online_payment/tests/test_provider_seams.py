# SPDX-License-Identifier: Apache-2.0
"""Guardrail: every payment gateway must be *checkable*.

A payment's outcome reaches us by exactly two channels, and both can be absent:

- the customer's **return**, which happens once — never for an off-session debit, and
  never for a bank settlement or a bank return days later;
- a **webhook**, which needs an endpoint and a signing secret that a fresh install does
  not have.

When both are missing the failure is silent: a card payment takes the money and posts
nothing, and a bank debit sits in Settling with its Payment already booked against the
in-transit account, so a return that never arrives reads as cash received. Four of seven
providers shipped in exactly that state — three returning a bare "pending" from
`process_return` and one resolving the outcome from a query parameter.

`PaymentTransaction.cron_reconcile_pending` is the net under both channels, and it can
only work if the provider can answer `fetch_transaction_status`. This pins that: a new
gateway cannot ship without one, and none of them may resolve an outcome from
attacker-supplied return parameters alone.
"""

import inspect

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now

# Every gateway module that ships a provider. A new one goes here, which is the point:
# adding a gateway makes you answer "how is this checked when the webhook never lands?"
_GATEWAY_MODULES = [
    "payment_adyen",
    "payment_authorize_net",
    "payment_mollie",
    "payment_paypal",
    "payment_razorpay",
    "payment_square",
    "payment_stripe",
]


class TestProviderStatusSeam(TestCase):
    async def _installed_gateways(self):
        Module = get_model("Module")
        installed = []
        for identifier in _GATEWAY_MODULES:
            if await Module.filter(identifier=identifier, state="Installed").first():
                installed.append(identifier)
        return installed

    async def test_every_installed_gateway_implements_fetch_transaction_status(self):
        """The sweep's only question. A provider that cannot answer it leaves every
        payment it takes dependent on a webhook nobody has configured yet."""
        installed = await self._installed_gateways()
        if not installed:
            self.skipTest("no payment gateway modules installed")

        Integration = get_model("Integration")

        # The composed Integration class carries every installed provider's override. A
        # provider that never defines the method contributes nothing, so the source of the
        # composed method is what shows whether ANY provider implemented it — assert per
        # provider by reading the module each override was defined in.
        implementers = set()
        for klass in Integration.__mro__:
            fn = klass.__dict__.get("fetch_transaction_status")
            if fn is None:
                continue
            module_path = getattr(fn, "__module__", "") or ""
            for identifier in installed:
                if f".{identifier}." in f".{module_path}.":
                    implementers.add(identifier)

        missing = sorted(set(installed) - implementers)
        self.assertEqual(
            missing,
            [],
            "These payment gateways cannot be re-checked when no webhook arrives, so a "
            "payment they take can be lost silently: "
            + ", ".join(missing)
            + ". Implement fetch_transaction_status(transaction) on the provider.",
        )

    async def test_process_return_receives_the_transaction(self):
        """Providers need their own gateway reference to verify a return against the API.
        Without it the only options are trusting a customer-supplied query parameter or
        returning 'pending' and hoping — both of which shipped."""
        Integration = get_model("Integration")
        for klass in Integration.__mro__:
            fn = klass.__dict__.get("process_return")
            if fn is None:
                continue
            params = list(inspect.signature(fn).parameters)
            self.assertIn(
                "transaction",
                params,
                f"{klass.__module__}.process_return must accept the transaction so it can "
                f"verify the outcome against the gateway.",
            )

    async def test_sweep_covers_settling_not_just_pending(self):
        """Settling is the dangerous state, not Pending: the Payment is already posted to
        the in-transit account and the document already reads as paid, so an unresolved
        bank return is money booked as received that came back. A sweep that only looked
        at Pending would never revisit it."""
        PaymentTransaction = get_model("PaymentTransaction")
        source = inspect.getsource(PaymentTransaction.cron_reconcile_pending)
        self.assertIn("Settling", source)
        self.assertIn("Pending", source)

    async def test_sweep_resolves_credentials_for_the_transaction_company(self):
        """Gateway credentials are `company_scoped` and a cron runs with NO company
        selected, so a plain read resolves them to the global default — empty. The first
        real run of this sweep sent every request as `Authorization: Bearer ` and reported
        5 of 5 transactions uncheckable. The lookup must happen under the transaction's own
        company."""
        PaymentTransaction = get_model("PaymentTransaction")
        source = inspect.getsource(PaymentTransaction.reconcile_job)
        self.assertIn("as_company(txn.company_id)", source)
        self.assertIn("bypass_cache()", source)

    async def test_unknown_is_the_default_so_a_gap_is_visible(self):
        """The base returns 'unknown' rather than 'pending': the sweep reports what it
        cannot see instead of silently treating it as fine."""
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Seam probe", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments")
        )
        result = await integration.fetch_transaction_status(None)
        self.assertEqual(result.get("status"), "unknown")


class TestReconciliationSweep(TestCase):
    """The sweep itself, end to end: a payment nobody ever confirmed gets confirmed.

    Driven through the built-in sandbox gateway, so it exercises the real
    fetch_transaction_status → process_gateway_response → Payment path with no network.
    """

    async def _sandbox_setup(self):
        from datetime import datetime, timedelta

        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Integration = get_model("Integration")
        PaymentTransaction = get_model("PaymentTransaction")

        usd = await Currency.filter(name="USD").first()
        if not usd:
            usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        company = await Company.create(name="Sweep Test Co", currency=usd.id)
        contact = await Contact.create(name="Sweep Test Customer", is_customer=True)

        integration = await Integration.create(
            name="Sweep Sandbox Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        await integration.update(integration_mode="Test", is_sandbox=True)

        txn = await PaymentTransaction.create(
            integration=integration.id,
            amount=250.0,
            currency=usd.id,
            company=company.id,
            contact=contact.id,
        )
        # Submitted, then nothing: no return came back and no webhook was configured.
        await txn.update(
            state="Pending",
            initiated_at=utc_now() - timedelta(minutes=90),
        )
        return await PaymentTransaction.filter(id=txn.id).first()

    async def test_sweep_confirms_a_payment_no_channel_ever_reported(self):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await self._sandbox_setup()
        self.assertEqual(txn.state, "Pending")

        queued = await PaymentTransaction.cron_reconcile_pending()
        self.assertGreaterEqual(queued, 1)
        await self.run_jobs()

        refreshed = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(
            refreshed.state,
            "Captured",
            "the sweep is the only channel left when neither the return nor a webhook "
            "arrives — it must resolve the payment, not just look at it",
        )

    async def test_sweep_leaves_a_recent_transaction_alone(self):
        """A customer still on the gateway's page must not be polled out from under."""
        from datetime import datetime

        PaymentTransaction = get_model("PaymentTransaction")
        txn = await self._sandbox_setup()
        await txn.update(initiated_at=utc_now())

        await PaymentTransaction.cron_reconcile_pending()
        await self.run_jobs()

        refreshed = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(refreshed.state, "Pending")


class TestSupportsTestModeOptIn(TestCase):
    """The Mode / Sandbox URL controls are declared on Integration and shown only where a
    category opts in. Asserted here, where this category's interface is installed."""

    async def test_this_category_opts_in(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Test Mode Probe (Online Payment)", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments")
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertTrue(integ.supports_test_mode)

    async def test_another_category_is_untouched(self):
        """The override narrows to its own records and delegates the rest, so installing a
        gateway interface must not switch the control on for everything else."""
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Other Category Probe (Online Payment)", integration_category="Communication"
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertFalse(integ.supports_test_mode)


class TestCardSetupSeam(TestCase):
    async def test_a_gateway_that_opens_card_setup_also_finalizes_it(self):
        """Opening a card-setup page is half of saving a card: the return is resolved by
        `finalize_setup_session`. A provider that defines the first without the second falls
        back to the base answer, "no card", and every saved-card flow fails with nothing
        raised. Stripe shipped that way when an edit replaced its finalize method (#373)."""
        Integration = get_model("Integration")
        opens, finalizes = {}, set()
        for klass in Integration.__mro__:
            module_path = klass.__module__ or ""
            if "create_setup_session" in klass.__dict__:
                opens[module_path] = klass.__name__
            if "finalize_setup_session" in klass.__dict__:
                finalizes.add(module_path)
        missing = sorted(f"{name} ({path})" for path, name in opens.items()
                         if path not in finalizes and ".online_payment." not in f".{path}.")
        self.assertEqual(missing, [], "These gateways open a card-setup page but never resolve "
                         "its return, so no card saved through them is stored: "
                         + ", ".join(missing))
