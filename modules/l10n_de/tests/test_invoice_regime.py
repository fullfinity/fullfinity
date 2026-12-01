# SPDX-License-Identifier: Apache-2.0
"""This pack ships its country"s invoicing regime.

Fixture for this pack"s ledger entry 1 (ship_seller_details).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de -k test_invoice_regime
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.l10n_de.migrations import ship_seller_details


def _shown(regime):
    """The seller details a regime asks its invoices to state."""
    return {
        "show_legal_form": regime.show_legal_form,
        "show_share_capital": regime.show_share_capital,
        "show_registry_authority": regime.show_registry_authority,
        "show_managing_directors": regime.show_managing_directors,
    }


def _asked(company):
    """What the company form asks this company for."""
    return {
        "asks_legal_form": company.asks_legal_form,
        "asks_share_capital": company.asks_share_capital,
        "asks_registry_authority": company.asks_registry_authority,
        "asks_managing_directors": company.asks_managing_directors,
        "asks_local_tax_number": company.asks_local_tax_number,
    }


class TestInvoiceRegime(TestCase):
    async def test_the_regime_is_seeded_for_the_country(self):
        regime = await get_model("InvoiceRegime").filter(identifier="de_invoice_regime").first()
        self.assertIsNotNone(regime, "the pack's invoicing regime is not seeded")
        await regime.fetch_related("country")
        self.assertEqual(regime.country.identifier, "country_de")
        self.assertEqual(regime.tax_id_label, "USt-IdNr.")

    async def test_it_asks_for_the_seller_details_the_law_requires(self):
        regime = await get_model("InvoiceRegime").filter(identifier="de_invoice_regime").first()
        self.assertEqual(
            _shown(regime),
            {
                "show_legal_form": True,
                "show_managing_directors": True,
                "show_registry_authority": True,
                "show_share_capital": False,
            },
        )

    async def test_an_existing_database_is_brought_up_to_the_shipped_flags(self):
        """The regime is seeded once: a database that had it before the flags shipped gets
        them from the ledger, from the same file a fresh install loads."""
        InvoiceRegime = get_model("InvoiceRegime")
        regime = await InvoiceRegime.filter(identifier="de_invoice_regime").first()
        await regime.update(**{flag: False for flag in ["show_legal_form", "show_registry_authority", "show_managing_directors"]})

        await ship_seller_details(self.env)

        regime = await InvoiceRegime.filter(identifier="de_invoice_regime").first()
        self.assertTrue(all(_shown(regime)[flag] for flag in ["show_legal_form", "show_registry_authority", "show_managing_directors"]))

    async def test_a_company_here_is_asked_for_them(self):
        country = await get_model("Country").filter(identifier="country_de").first()
        currency = await get_model("Currency").filter(name="EUR").include_archived().first()
        created = (await get_model("Company").create(name="Seller", currency=currency.id, country=country.id))[0]
        company = await get_model("Company").filter(id=created.id).first()
        asked = _asked(company)
        self.assertEqual(asked, {
            "asks_legal_form": True,
            "asks_local_tax_number": True,
            "asks_managing_directors": True,
            "asks_registry_authority": True,
            "asks_share_capital": False,
        })
