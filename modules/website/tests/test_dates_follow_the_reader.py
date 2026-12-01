# SPDX-License-Identifier: Apache-2.0
"""`|date` in every environment a public page renders through writes the reader's own date.

A theme once switched to `strftime` because `|date` "rendered empty" in the section
environment; this pins that it renders, in both the section environment (page sections,
including a theme's) and a module's own page environment (the blog), and that it follows
the reader's locale and time zone when the page set them — and the Python-side helpers
follow the same reader through the request's ambient context.

Run: ./fullfinity-server -c config.yaml test --module website -k test_dates_follow_the_reader
"""

from datetime import datetime

from fullfinity.engine.context import format_locale_ctx, reader_timezone_ctx
from fullfinity.engine.locale_format import reader_locale_tag, resolve_timezone
from fullfinity.engine.testing import TestCase

LATE = datetime(2026, 11, 10, 23, 30)  # naive UTC, as stored: already the 11th in Sydney


class TestDatesFollowTheReader(TestCase):
    def _section_env(self):
        from fullfinity.modules.website._template_macros import _environment

        return _environment()

    async def test_section_environment_renders_a_datetime(self):
        out = self._section_env().from_string("{{ d|date }}").render(d=LATE)
        self.assertTrue(out.strip(), "|date rendered empty in the section environment")

    async def test_section_environment_follows_the_reader(self):
        env = self._section_env()
        sydney = resolve_timezone("Australia/Sydney")
        out = env.from_string("{{ d|date }}").render(d=LATE, _format_locale="en_AU", _timezone=sydney)
        self.assertEqual(out, "11 Nov 2026")
        us = env.from_string("{{ d|date }}").render(d=LATE, _format_locale="en_US")
        self.assertEqual(us, "Nov 10, 2026")
        rel = env.from_string("{{ d|relative_date }}").render(d=LATE, _format_locale="en_AU")
        self.assertIn("<time", rel)

    async def test_module_page_environment_follows_the_reader(self):
        from fullfinity.modules.blog.routes.blog import blog_jinja_env

        out = blog_jinja_env.from_string("{{ d|date }}").render(
            d=LATE, _format_locale="de_CH", _timezone=resolve_timezone("Europe/Zurich")
        )
        self.assertEqual(out, "11.11.2026")

    async def test_python_helpers_follow_the_ambient_reader(self):
        from fullfinity.engine.jinja_filters import ambient_number_locale

        token = format_locale_ctx.set("en_IN")
        tz_token = reader_timezone_ctx.set(resolve_timezone("Asia/Kolkata"))
        try:
            self.assertEqual(reader_locale_tag(), "en_IN")
            self.assertEqual((await ambient_number_locale())["grouping"], "3;2")
        finally:
            format_locale_ctx.reset(token)
            reader_timezone_ctx.reset(tz_token)
