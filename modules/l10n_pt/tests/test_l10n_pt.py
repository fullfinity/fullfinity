# SPDX-License-Identifier: Apache-2.0
"""The Portuguese chart of accounts and IVA templates load, and carry the right rates.

Seed data is easy to ship broken — a wrong account type or a stale VAT rate installs cleanly
and is only noticed by an accountant, months later. The rate assertions here are the point:
they are the numbers a merchant charges their customers.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_pt
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PortugueseLocalizationTests(TestCase):
    # Verified for 2026. Madeira's reduced rate moved 5% -> 4% on 1 October 2024
    # (Decreto Legislativo Regional 6/2024/M); a table still saying 5% is stale.
    RATES = {
        "continente": (23.0, 13.0, 6.0),
        "madeira": (22.0, 12.0, 4.0),
        "acores": (16.0, 9.0, 4.0),
    }

    async def test_the_chart_of_accounts_installs(self):
        """Identifiers are the CANONICAL ones, not Portuguese. `code` and `name` are local
        (211 / "Clientes c/c"); the identifier is what `Account.resolve_role` matches, so a
        `pt_`-prefixed one resolves nothing and a fresh Portuguese company cannot post."""
        Account = get_model("Account")
        for identifier in ("cash_in_hand", "accounts_receivable", "accounts_payable",
                           "revenue_product_sales", "tax_payable", "tax_refund"):
            self.assertTrue(
                await Account.filter(identifier=identifier).first(),
                f"{identifier} missing from the Portuguese chart",
            )

    async def test_every_account_role_resolves_for_a_portuguese_company(self):
        """The reason the identifiers are canonical. Each required role must find an account —
        this is what a fresh company depends on when nothing has been configured by hand."""
        import os
        import yaml

        roles_yaml = os.path.join(
            os.path.dirname(__file__), "..", "..", "invoicing", "data", "account_roles.yaml"
        )
        required = sorted(
            {
                r["default_account_identifier"]
                for r in (yaml.safe_load(open(roles_yaml)) or [])
                if isinstance(r, dict) and r.get("default_account_identifier")
            }
        )
        Account = get_model("Account")
        missing = [
            ident for ident in required
            if not await Account.filter(identifier=ident).first()
        ]
        self.assertEqual(missing, [], f"roles with no account in the Portuguese chart: {missing}")

    async def test_receivable_and_payable_are_typed_as_such(self):
        """SNC numbering is recognisable to an accountant, but the engine needs the BEHAVIOUR:
        what a customer balance is, what reconciles."""
        Account = get_model("Account")
        clientes = await Account.filter(identifier="accounts_receivable").first()
        fornecedores = await Account.filter(identifier="accounts_payable").first()
        self.assertEqual(clientes.type, "Receivable")
        self.assertEqual(fornecedores.type, "Payable")
        self.assertTrue(clientes.reconcile)
        self.assertTrue(fornecedores.reconcile)

    async def test_every_region_ships_its_three_bands_both_ways(self):
        """A sale is taxed by where it happens, so all three regions ship — and each band
        needs a purchase side or input IVA cannot be recorded."""
        Tax = get_model("Tax")
        for region, (normal, intermedia, reduzida) in self.RATES.items():
            for band, rate in (("normal", normal), ("intermedia", intermedia), ("reduzida", reduzida)):
                for direction, applies in (("sale", "Sale"), ("purchase", "Purchase")):
                    tax = await Tax.filter(identifier=f"pt_iva_{region}_{band}_{direction}").first()
                    self.assertIsNotNone(tax, f"{region}/{band}/{direction} missing")
                    self.assertAlmostEqual(float(tax.rate), rate, places=2)
                    self.assertEqual(tax.applies_on, applies)

    async def test_madeiras_reduced_rate_is_the_current_one(self):
        """Pinned on its own because this is the value most tables get wrong."""
        tax = await get_model("Tax").filter(identifier="pt_iva_madeira_reduzida_sale").first()
        self.assertAlmostEqual(float(tax.rate), 4.0, places=2, msg="Madeira reduced is 4% since 2024-10-01")

    async def test_iva_is_exclusive_of_the_price(self):
        """Portuguese prices are quoted net for B2B; a tax computed inclusively would change
        every total on a document."""
        for tax in await get_model("Tax").filter(identifier__startswith="pt_iva_").all():
            self.assertEqual(tax.computation_method, "Exclusive", tax.identifier)

    async def test_each_tax_posts_somewhere(self):
        """A tax with no distribution computes an amount that reaches no account — it shows on
        the invoice and never on the ledger."""
        Tax = get_model("Tax")
        Distribution = get_model("TaxDistribution")
        for tax in await Tax.filter(identifier__startswith="pt_iva_").all():
            rows = await Distribution.filter(tax=tax.id).all()
            self.assertTrue(rows, f"{tax.identifier} posts nowhere")
            self.assertAlmostEqual(sum(float(r.percentage or 0) for r in rows), 100.0, places=2)

    async def test_output_and_input_iva_post_to_different_accounts(self):
        """Liquidado is a liability, dedutível an asset. Posting both to one account nets them
        into a figure that is neither."""
        Tax = get_model("Tax")
        Distribution = get_model("TaxDistribution")
        sale = await Tax.filter(identifier="pt_iva_continente_normal_sale").first()
        purchase = await Tax.filter(identifier="pt_iva_continente_normal_purchase").first()
        sale_account = (await Distribution.filter(tax=sale.id).first()).account_id
        purchase_account = (await Distribution.filter(tax=purchase.id).first()).account_id
        self.assertNotEqual(sale_account, purchase_account)
