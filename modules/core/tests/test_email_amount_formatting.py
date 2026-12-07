# SPDX-License-Identifier: Apache-2.0
"""How an amount reads in an email.

An email body is the one surface a customer keeps, so a total in it has to read exactly as
it does on the same document's PDF and in the app: thousands grouped, decimals taken from the
currency's rounding step, symbol on the side the currency says, and grouped/pointed the way the
READER's language writes numbers. These pin the formatter, and the data migration that moves the
shipped bodies onto it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_email_amount_formatting
"""

import re

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.template_compiler import currency_display_dict, format_monetary
from fullfinity.engine.testing import TestCase


USD = {"symbol": "$", "position": "Before", "rounding": 0.01}
EUR = {"symbol": "€", "position": "After", "rounding": 0.01}
JPY = {"symbol": "¥", "position": "Before", "rounding": 1.0}
#: A reader whose language points with a comma and groups with a period.
GERMAN = {"decimal_separator": ",", "thousands_separator": ".", "grouping": "3"}


class TestMonetaryFormatting(TestCase):
    """`format_monetary` — the one formatter behind email, portal and PDF."""

    async def test_thousands_are_grouped(self):
        """The bug this fixes: printf can't group, so a real order total ran together."""
        self.assertEqual(format_monetary(31390.0, USD, locale=None), "$31,390.00")

    async def test_decimals_come_from_the_currency_rounding_step(self):
        """A 0-decimal currency must not grow two — ¥31,390, never ¥31,390.00."""
        self.assertEqual(format_monetary(31390.0, JPY, locale=None), "¥31,390")

    async def test_symbol_position_is_honoured(self):
        self.assertEqual(format_monetary(1234.5, EUR, locale=GERMAN), "1.234,50 €")

    async def test_separators_come_from_the_reader_not_the_currency(self):
        """The same euros read the way each reader writes a number — the currency has no
        punctuation of its own (an English Irish invoice is €18.40, never €18,40)."""
        self.assertEqual(format_monetary(1234567.89, EUR, locale=None), "1,234,567.89 €")
        self.assertEqual(format_monetary(1234567.89, EUR, locale=GERMAN), "1.234.567,89 €")
        self.assertEqual(format_monetary(1234567.89, USD, locale=GERMAN), "$1.234.567,89")

    async def test_no_currency_gives_a_plain_grouped_number(self):
        self.assertEqual(format_monetary(1234.5, None, locale=None), "1,234.50")

    async def test_a_currency_record_works_as_well_as_a_dict(self):
        """Callers hold a record on one surface and a serialized dict on another."""
        Currency = get_model("Currency")
        with elevate():
            currency = await Currency.filter(name="USD").first()
        if not currency:
            self.skipTest("USD is not seeded on this database")
        self.assertEqual(
            format_monetary(1234.5, currency, locale=None),
            format_monetary(1234.5, currency_display_dict(currency), locale=None),
        )


class TestCurrencyDisplayDict(TestCase):
    """The one normaliser — what a currency contributes to printing an amount."""

    async def test_only_the_currency_half_survives_normalisation(self):
        """Symbol, side and rounding; a stray separator on a legacy dict is not carried, so it
        can never compete with the reader's punctuation."""
        normalised = currency_display_dict({**EUR, "decimal_separator": ",", "thousands_separator": "."})
        self.assertEqual(normalised, {"symbol": "€", "position": "After", "rounding": 0.01})

    async def test_falsy_currency_is_none(self):
        self.assertIsNone(currency_display_dict(None))


class TestSeededBodyMigration(TestCase):
    """The `data` ledger entry that moves already-installed bodies onto the filter."""

    async def _template(self, content):
        with elevate():
            return (await get_model("EmailTemplate").create(
                name="amount fmt", identifier=f"dev_scratch_et_{abs(hash(content)) % 10**8}",
                module="core", subject="x", content=content,
            ))[0]

    async def test_the_shipped_fragment_is_rewritten(self):
        from fullfinity.modules.core.migrations import format_seeded_email_amounts

        tmpl = await self._template(
            '<strong>Total:</strong> {{ currency.symbol }} {{ "%.2f"|format(total) }}'
        )
        with elevate():
            await format_seeded_email_amounts(self.env)
            reloaded = await get_model("EmailTemplate").filter(id=tmpl.id).first()

        self.assertIn("{{ total|money(currency) }}", reloaded.content)
        self.assertNotIn("%.2f", reloaded.content)

    async def test_the_rest_of_a_customised_body_is_left_alone(self):
        """Bodies are user-editable, so the pass replaces the fragment and nothing else."""
        from fullfinity.modules.core.migrations import format_seeded_email_amounts

        tmpl = await self._template(
            "<p>Our own wording the customer wrote.</p>\n"
            '<p>Due: {{ currency.symbol }} {{ "%.2f"|format(total_due) }}</p>\n'
            "<p>{{ t('Thanks!') }}</p>"
        )
        with elevate():
            await format_seeded_email_amounts(self.env)
            reloaded = await get_model("EmailTemplate").filter(id=tmpl.id).first()

        self.assertIn("Our own wording the customer wrote.", reloaded.content)
        self.assertIn("{{ t('Thanks!') }}", reloaded.content)
        self.assertIn("{{ total_due|money(currency) }}", reloaded.content)

    async def test_a_body_already_on_the_filter_is_untouched(self):
        """Re-running must be a no-op — the pass is written to be idempotent."""
        from fullfinity.modules.core.migrations import format_seeded_email_amounts

        body = "<p>Total: {{ total|money(currency) }}</p>"
        tmpl = await self._template(body)
        with elevate():
            await format_seeded_email_amounts(self.env)
            reloaded = await get_model("EmailTemplate").filter(id=tmpl.id).first()

        self.assertEqual(reloaded.content, body)


class TestShippedTemplatesUseTheFilter(TestCase):
    """No shipped template may format an amount by hand again.

    Scoped to every rendered surface we ship — free modules, enterprise apps AND the custom/
    platform modules (the app store's own storefront had the same bug). A template that needs
    an amount has `|money` available: `install_translation_global` binds it on every module
    environment, so there is no surface where reaching for printf is the only option.
    """

    def _shipped_templates(self):
        import pathlib

        repo = pathlib.Path(__file__).resolve().parents[4]
        roots = [
            repo / "fullfinity" / "modules",
            repo / "fullfinity" / "enterprise",
            repo / "custom",
        ]
        return [(repo, path) for root in roots if root.exists() for path in root.rglob("*.jinja")]

    async def test_no_shipped_template_uses_printf_for_money(self):
        import re

        templates = self._shipped_templates()
        self.assertTrue(templates, "found no shipped templates to scan — the glob is wrong")

        # printf next to a currency symbol is the shape this bans; a bare `|format` on a
        # non-monetary number (a percentage, a rating) is left alone.
        #
        # Judged on what is FORMATTED — the call's own argument, or a currency symbol written
        # right before it — not on every word of the line: a star rating printed on the line
        # that also shows `app.price_label` is not money, and flagging it made the gate fail
        # on correct code.
        printf_money = re.compile(
            r"(currency[_.]?symbol\s*\}\}\s*\{\{\s*|[$€£¥]\s*\{\{\s*)?[\"']%\.\d+f[\"']\s*\|\s*format\(([^)]*)\)"
        )
        money_words = re.compile(r"currency|price|amount|total|subtotal|due|balance|deposit", re.I)
        offenders = []
        for repo, path in templates:
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                for match in printf_money.finditer(line):
                    symbol, argument = match.group(1), match.group(2)
                    if symbol or money_words.search(argument):
                        offenders.append(f"{path.relative_to(repo)}:{lineno}")
                        break

        self.assertEqual(
            offenders, [],
            "these templates format an amount with printf, which cannot group thousands, "
            "hardcodes the decimals and leaves the symbol to be concatenated in front — "
            "use {{ amount|money }} (the currency comes from the render context) instead",
        )

    async def test_every_money_filter_applies_to_its_whole_expression(self):
        """`{{ x or 0|money }}` is a trap: Jinja binds a filter tighter than `or`/`if`, so it
        reads as `x or (0|money)` — the amount prints RAW whenever it is truthy, which is
        every real row. Caught by rendering: a template that does it emits an ungrouped float.
        """
        from jinja2 import Environment

        from fullfinity.engine.jinja_filters import install_translation_global

        env = install_translation_global(Environment())
        bad = env.from_string("{{ amount or 0|money }}").render(amount=31390.0, currency=USD)
        self.assertEqual(bad, "31390.0", "precondition: this is what the unparenthesised form does")
        good = env.from_string("{{ (amount or 0)|money }}").render(amount=31390.0, currency=USD)
        self.assertEqual(good, "$31,390.00")

        offenders = []
        for repo, path in self._shipped_templates():
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                for expr in re.findall(r"\{\{ ([^{}]+?)\|money(?:\([^()]*\))? \}\}", line):
                    if re.search(r"\s(or|and|if|else)\s", expr) and not (
                        expr.startswith("(") and expr.endswith(")")
                    ):
                        offenders.append(f"{path.relative_to(repo)}:{lineno}: {expr.strip()}")

        self.assertEqual(
            offenders, [],
            "a filter binds tighter than or/if — wrap the whole amount expression: "
            "{{ (x or 0)|money }}, not {{ x or 0|money }}",
        )

    async def test_the_money_filter_is_available_on_a_module_environment(self):
        """The reason the rule above is fair: every module env gets `|money` for free."""
        from jinja2 import Environment

        from fullfinity.engine.jinja_filters import install_translation_global

        env = install_translation_global(Environment())
        rendered = env.from_string("{{ total|money }}").render(total=31390.0, currency=USD)
        self.assertEqual(rendered, "$31,390.00")
        # A render that names its reader punctuates for them.
        german = env.from_string("{{ total|money }}").render(total=31390.0, currency=USD, _locale=GERMAN)
        self.assertEqual(german, "$31.390,00")
