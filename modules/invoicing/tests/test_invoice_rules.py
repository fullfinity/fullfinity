# SPDX-License-Identifier: Apache-2.0
"""`data` id=22: the two old switches for amounts in the company's currency fold into the one
scale that replaced them.

A regime that stated every amount states Every Amount, one that stated the tax states Tax,
one that stated neither states nothing — and a database without the old columns is left
alone. (id=23, `ship_invoice_rules`, needs an installed pack; its fixture is in l10n_sg.)

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_invoice_rules
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.modules.invoicing.migrations import fold_company_currency_statements


class FoldCompanyCurrencyStatementsTest(TestCase):
    async def test_the_old_switches_fold_into_the_scale(self):
        env = env_ctx.get()
        Country = get_model("Country")
        Regime = get_model("InvoiceRegime")
        regimes = {}
        for code, name in (("ZZA", "Every"), ("ZZB", "Tax"), ("ZZC", "Neither")):
            country = (await Country.create(name=f"Foldland {name}", code=code))[0]
            regimes[name] = (await Regime.create(country=country.id))[0]

        # Nothing to carry without the old columns.
        await fold_company_currency_statements(env)
        self.assertEqual(
            {(await Regime.filter(id=r.id).first()).company_currency_amounts for r in regimes.values()},
            {"Not Stated"},
        )

        # The columns as they were, holding what each regime said.
        await self.execute_ddl(
            "ALTER TABLE invoiceregime ADD COLUMN tax_in_company_currency boolean NOT NULL DEFAULT false, "
            "ADD COLUMN all_amounts_in_company_currency boolean NOT NULL DEFAULT false"
        )
        await env.conn.execute(
            "UPDATE invoiceregime SET tax_in_company_currency = true, all_amounts_in_company_currency = true "
            "WHERE id = $1", regimes["Every"].id,
        )
        await env.conn.execute(
            "UPDATE invoiceregime SET tax_in_company_currency = true WHERE id = $1", regimes["Tax"].id,
        )
        await fold_company_currency_statements(env)
        stated = {
            name: (await env.conn.fetchval(
                "SELECT company_currency_amounts FROM invoiceregime WHERE id = $1", regime.id,
            ))
            for name, regime in regimes.items()
        }
        self.assertEqual(stated, {"Every": "Every Amount", "Tax": "Tax", "Neither": "Not Stated"})
