# SPDX-License-Identifier: Apache-2.0
"""An invoice whose regime requires a second language states every label in it too.

Saudi invoices must be in Arabic (VAT Implementing Regulations, Art. 53), UAE invoices
customarily are. Nothing raises when a label is left out — the invoice prints that line in
English alone — so the omissions are pinned instead:

- every `t()` label in the invoice template carries its `second()` line;
- every label the invoice prints, from the template or from the report data, has an entry
  in the catalogue of each language a shipped regime prints in;
- the rendered invoice really carries them, marked with their language and direction, and
  leaves them out when the document is already in that language.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_second_language_labels
"""

import json
import re
from pathlib import Path

import yaml

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_invoice_regime import InvoiceRegimeTest
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase

MODULES = Path(__file__).resolve().parents[2]
TEMPLATE = MODULES / "invoicing" / "templates" / "financial_document.jinja"
DOCUMENT = MODULES / "invoicing" / "models" / "financial_document.py"

# How the template marks a second-language line (the page's own <html> tag carries lang/dir too).
SECOND_LINE = '"><span lang="ar" dir="rtl">'

# A label that is not printed text: the QR code's alt attribute.
NOT_PRINTED = {"QR code"}


def template_labels() -> list:
    return re.findall(r"\bt\('([^']+)'", TEMPLATE.read_text())


def report_data_labels() -> set:
    """The labels `_report_regime_data` prints in the second language: every `also(...)`
    and the default document titles."""
    source = DOCUMENT.read_text()
    labels = set(re.findall(r'\balso\("([^"]+)"', source))
    titles = re.search(r"default_titles = \{(.*?)\}", source, re.S).group(1)
    labels |= set(re.findall(r':\s*"([^"]+)"', titles))
    return labels


def catalogue(code: str, modules) -> dict:
    merged = {}
    for module in modules:
        path = MODULES / module / "i18n" / f"{code}.json"
        if path.exists():
            merged.update(json.loads(path.read_text()))
    return merged


def shipped_second_language_regimes() -> list:
    """(pack, regime record) for every shipped regime that prints a second language."""
    found = []
    for path in sorted(MODULES.glob("l10n_*/data/invoice_regime.yaml")):
        for record in yaml.safe_load(path.read_text()) or []:
            if record.get("data_type") == "InvoiceRegime" and record.get("second_language"):
                found.append((path.parents[1].name, record))
    return found


class SecondLanguageLabelsTest(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        self.country = (await get_model("Country").create(name="Bilingualia", code="ZZB"))[0]
        self.regime = (await get_model("InvoiceRegime").create(
            country=self.country.id, invoice_title="Tax Invoice",
        ))[0]
        await self.company_a.update(country=self.country.id)

    # That class's helpers, without re-running its tests.
    _draft = InvoiceRegimeTest._draft
    _render_html = InvoiceRegimeTest._render_html

    async def test_every_template_label_carries_its_second_line(self):
        text = TEMPLATE.read_text()
        missing = sorted(
            label for label in set(template_labels()) - NOT_PRINTED
            if f"second('{label}'" not in text
        )
        self.assertEqual(missing, [])

    async def test_every_label_is_in_each_shipped_second_language(self):
        regimes = shipped_second_language_regimes()
        self.assertTrue(regimes, "no shipped regime prints a second language")
        labels = (set(template_labels()) - NOT_PRINTED) | report_data_labels()
        gaps = []
        for pack, record in regimes:
            # The language's identifier IS its code (core/data/languages.yaml).
            code = record["second_language"]
            available = catalogue(code, ["core", "invoicing", pack])
            gaps += [f"{pack}/{code}: {label}" for label in sorted(labels) if not available.get(label)]
            # The regime's own headings are translated per record, from its pack's catalogue.
            gaps += [
                f"{pack}/{code}: {record[field]}"
                for field in ("invoice_title", "credit_note_title")
                if record.get(field) and not available.get(record[field])
            ]
        self.assertEqual(gaps, [])

    async def _with_arabic(self):
        arabic = await get_model("Language").filter(code="ar").include_archived().first()
        await self.regime.update(second_language=arabic.id)
        arabic = await get_model("Language").filter(id=arabic.id).include_archived().first()
        await self.regime.set_translations({"invoice_title": {"ar": "فاتورة ضريبية"}})
        return arabic

    async def test_choosing_a_language_enables_it(self):
        arabic = await self._with_arabic()
        self.assertTrue(arabic.active)

    async def test_the_invoice_states_its_labels_in_arabic_too(self):
        await self._with_arabic()
        await self.company_a.update(tax_number="100123456700003")
        invoice = await self._draft()
        await invoice.post()
        data = await invoice.report_invoice_data()
        self.assertEqual((data["title"], data["title_second"]), ("Tax Invoice", "فاتورة ضريبية"))
        self.assertEqual(data["second_language"]["direction"], "rtl")

        html = await self._render_html(invoice)
        self.assertIn(SECOND_LINE, html)
        for arabic in ("فاتورة ضريبية", "الإجمالي", "التاريخ:", "سعر الوحدة"):
            self.assertIn(arabic, html)

    async def test_a_document_already_in_arabic_states_it_once(self):
        arabic = await self._with_arabic()
        await self.customer.update(language=arabic.id)
        await self.company_a.update(tax_number="100123456700003")
        invoice = await self._draft()
        await invoice.post()
        html = await self._render_html(invoice)
        self.assertIn("الإجمالي", html)        # the document's own language
        self.assertNotIn(SECOND_LINE, html)

    async def test_a_regime_without_one_prints_none(self):
        await self.company_a.update(tax_number="100123456700003")
        invoice = await self._draft()
        await invoice.post()
        self.assertIsNone((await invoice.report_invoice_data())["second_language"])
