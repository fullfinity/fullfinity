# SPDX-License-Identifier: Apache-2.0
"""Guardrail: payment-provider capability predicates must be cooperative.

Each provider (adyen/stripe/square) extends the shared `Integration` model via
`__inherit__` and overrides capability predicates like `supports_terminal` /
`supports_tokenization`. If an override returns its own provider check *without*
delegating to `super()`, then when several providers are installed, `__inherit__`
composition lets ONE override answer for ALL integrations — so e.g. an Adyen
integration would be answered by Stripe's check.

This test only bites when 2+ providers are composed into `Integration` (the full
suite); it creates one integration per installed provider and asserts each reports
ITS OWN capabilities, independent of the others. It is the regression net for the
fix that made those overrides cooperative.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

# provider module identifier -> expected (supports_terminal, supports_tokenization).
# Terminal: all three implement card-present capture. Tokenization: only Stripe.
_PROVIDER_CAPS = {
    "payment_adyen": (True, False),
    "payment_stripe": (True, True),
    "payment_square": (True, False),
}


class TestProviderCapabilityIsolation(TestCase):
    async def test_each_provider_reports_own_capabilities(self):
        Module = get_model("Module")
        Integration = get_model("Integration")
        Company = get_model("Company")
        Currency = get_model("Currency")

        installed = {}
        for ident in _PROVIDER_CAPS:
            module = await Module.filter(identifier=ident, state="Installed").first()
            if module:
                installed[ident] = module

        if len(installed) < 2:
            # The collision only exists once 2+ provider overrides are composed in.
            self.skipTest("needs >=2 payment providers installed (runs in the full suite)")

        usd = await Currency.filter(name="USD").first()
        if not usd:
            usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        company = await Company.create(name="Capability Test Co", currency=usd.id)

        for ident, module in installed.items():
            want_terminal, want_token = _PROVIDER_CAPS[ident]
            integration = await Integration.create(
                name=f"{ident} capability probe",
                integration_category="Online Payment",
                provides=await get_model("Integration").provides_commands("payments"),
                module=module.id,
            )
            integration = await Integration.filter(id=integration.id).prefetch_related("module").first()

            self.assertEqual(
                await integration.supports_terminal(),
                want_terminal,
                f"{ident}.supports_terminal() must be {want_terminal} regardless of which "
                f"other providers are installed (cooperative super() override)",
            )
            self.assertEqual(
                await integration.supports_tokenization(),
                want_token,
                f"{ident}.supports_tokenization() must be {want_token} regardless of which "
                f"other providers are installed (cooperative super() override)",
            )
