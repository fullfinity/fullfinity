# SPDX-License-Identifier: Apache-2.0
"""Every tax a localization pack ships can be posted.

Posting refuses a tax without distribution lines summing to 100%, and nothing refuses it
earlier — the pack loads, the tax appears in every picker, and the first invoice that uses
it fails in front of a user. That is how every shipped 0% and exempt tax (UAE, Australia,
Germany, France, the UK, Singapore) went out unpostable: a zero rate "has nothing to
distribute", but posting still books its zero-amount line, which carries the taxable base
onto the return. A self-assessed tax is likewise checked for the shape its validation
demands (bought, exclusive).

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_shipped_taxes_can_post
"""

import glob
import os

import yaml

from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _shipped_tax_files():
    return sorted(
        glob.glob(os.path.join(ROOT, "modules", "l10n_*", "data", "taxes.yaml"))
        + glob.glob(os.path.join(ROOT, "enterprise", "l10n_*", "data", "taxes.yaml"))
    )


class ShippedTaxesCanPostTest(TestCase):
    async def test_the_scan_finds_the_packs(self):
        packs = {path.split(os.sep)[-3] for path in _shipped_tax_files()}
        self.assertTrue({"l10n_de", "l10n_fr", "l10n_gb", "l10n_in"} <= packs, packs)

    async def test_every_shipped_tax_distributes_all_of_itself(self):
        problems = []
        for path in _shipped_tax_files():
            entries = yaml.safe_load(open(path)) or []
            taxes = [e for e in entries if isinstance(e, dict) and e.get("data_type") == "Tax"]
            shares = {}
            for entry in entries:
                if isinstance(entry, dict) and entry.get("data_type") == "TaxDistribution":
                    shares[entry["tax"]] = shares.get(entry["tax"], 0.0) + float(entry.get("percentage") or 0)
            for tax in taxes:
                share = shares.get(tax["identifier"], 0.0)
                if abs(share - 100.0) > 0.01:
                    problems.append(f"{path.split(os.sep)[-3]}: {tax['identifier']} distributes {share:g}%")
        self.assertEqual(problems, [], "a shipped tax that cannot be posted")

    async def test_every_self_assessed_tax_is_a_purchase_on_top_of_the_price(self):
        problems = []
        for path in _shipped_tax_files():
            for tax in yaml.safe_load(open(path)) or []:
                if not (isinstance(tax, dict) and tax.get("data_type") == "Tax" and tax.get("self_assessed")):
                    continue
                if tax.get("applies_on") != "Purchase" or tax.get("computation_method", "Exclusive") != "Exclusive":
                    problems.append(tax["identifier"])
                if not tax.get("self_assessed_account"):
                    problems.append(f"{tax['identifier']}: no owed account")
        self.assertEqual(problems, [])
