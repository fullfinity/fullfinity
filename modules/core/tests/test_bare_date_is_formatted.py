# SPDX-License-Identifier: Apache-2.0
"""A date printed with no filter reads like `|date`, never as ISO.

`{{ s.next }}` on the portal printed `2026-12-23` beside dates that read "Dec 23, 2026", and
about twenty templates did the same. Nothing raised, so it was found by reading the page. Every
environment the engine builds now formats a bare date through its own `date`/`datetime` filter
(`install_date_finalize`); this pins it for module pages and for reports/emails.
"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from jinja2 import Environment

from fullfinity.engine.jinja_filters import (
    install_display_filters, install_translation_global, untrusted_environment,
    _environment_fingerprint,
)
from fullfinity.engine.testing import TestCase

DAY = date(2026, 12, 23)
MOMENT = datetime(2026, 12, 23, 14, 5, tzinfo=timezone.utc)


class BareDateIsFormattedTest(TestCase):
    def render(self, source, **context):
        env = install_translation_global(untrusted_environment(autoescape=True))
        return env.from_string(source).render(**context)

    def test_a_bare_date_reads_like_the_date_filter(self):
        context = {"d": DAY, "_format_locale": "en_AU"}
        self.assertEqual(self.render("{{ d }}", **context), self.render("{{ d|date }}", **context))
        self.assertEqual(self.render("{{ d }}", **context), "23 Dec 2026")

    def test_a_bare_datetime_reads_like_the_datetime_filter(self):
        context = {"m": MOMENT, "_format_locale": "en_AU", "_timezone": ZoneInfo("Australia/Sydney")}
        self.assertEqual(self.render("{{ m }}", **context), self.render("{{ m|datetime }}", **context))
        self.assertNotIn("2026-12-23", self.render("{{ m }}", **context))

    def test_the_machine_form_is_still_available(self):
        self.assertEqual(self.render("{{ d.isoformat() }}", d=DAY), "2026-12-23")

    def test_other_values_pass_through(self):
        self.assertEqual(self.render("{{ n }} {{ s }} {{ x or '—' }}", n=5, s="a", x=None), "5 a —")

    def test_reports_and_emails_format_a_bare_date_too(self):
        from fullfinity.engine.template_compiler import _register_filters

        env = Environment()
        _register_filters(env, {"language": {"date_format": "DD/MM/YYYY", "code": "en"}})
        self.assertEqual(env.from_string("{{ d }}").render(d=DAY),
                         env.from_string("{{ d|date }}").render(d=DAY))
        self.assertNotIn("2026-12-23", env.from_string("{{ d }}").render(d=DAY))

    def test_cached_bytecode_is_keyed_on_the_finalize(self):
        # Bytecode compiled before the finalize existed must not be served after it.
        plain, finalized = Environment(), Environment()
        install_display_filters(finalized)
        plain.filters = dict(finalized.filters)
        self.assertNotEqual(_environment_fingerprint(plain), _environment_fingerprint(finalized))
