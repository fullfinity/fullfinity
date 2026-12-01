# SPDX-License-Identifier: Apache-2.0
"""Stored HTML on a portal page is data, never markup that runs.

A document's thread on the portal holds what customers and their mail clients wrote — an
inbound email's HTML body becomes a message verbatim — and the page wrote it out with `|safe`.
A reply carrying `<img src=x onerror=…>` therefore ran its script in the session of whoever
opened that document next: the customer, or a member of staff opening the portal page on the
back office's own origin. Rich-text field values on the detail view went out the same way.

Lives in invoicing because it renders an invoice (portal depends only on core).
"""

from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.html_sanitize import sanitize_html
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now
from fullfinity.modules.portal.routes.portal import PortalController, build_portal_jinja_env

_PAYLOAD = '<p>Thanks — <b>see below</b></p><img src="x" onerror="alert(document.cookie)"><script>alert(2)</script>'


class _PortalRequest:
    def __init__(self):
        self.query_params = {}
        self.url = SimpleNamespace(path="/portal")


class TestPortalStoredHtml(TestCase):
    def _controller(self):
        controller = PortalController()

        async def _render_content_only(request, content_block_id, portal_context):
            macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
            content = controller._get_block_content(await controller._get_portal_block(content_block_id))
            template = build_portal_jinja_env().from_string(macros + "\n" + content)
            return template.render(now=utc_now(), **portal_context)

        controller._render_portal_page = _render_content_only
        return controller

    async def test_a_message_in_the_thread_cannot_run_script(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._controller()
        with elevate():
            invoice = await get_model("FinancialDocument").filter(
                type="Customer Invoice", state="Posted").order_by("id ASC").first()
            if not invoice:
                self.skipTest("no posted demo customer invoice")
            await get_model("Message").create(
                content=_PAYLOAD, message_type="Message", model="FinancialDocument",
                document=invoice.id, author=invoice.contact_id,
            )
        documents = await controller._get_portal_documents()
        slug = next(s for s, c in documents.items() if c["model"] == "FinancialDocument")

        html = await controller.portal_document_detail(_PortalRequest(), slug, invoice.id)

        self.assertIn("<b>see below</b>", html, "the message did not render at all")
        self.assertNotIn("onerror", html)
        self.assertNotIn("alert(2)", html)

    async def test_plain_text_on_the_page_is_text(self):
        """The portal is autoescaped: a line description or a customer's name is printed as
        text, whatever it contains — the customer can edit their own name. And the markup the
        page builds itself is not escaped a second time."""
        import re
        from html.parser import HTMLParser

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        controller = self._controller()
        probe = '"><ffx-probe></ffx-probe><img src=x onerror=ffxprobe()>'
        with elevate():
            invoice = await get_model("FinancialDocument").filter(
                type="Customer Invoice", state="Posted").order_by("id ASC").first()
            if not invoice:
                self.skipTest("no posted demo customer invoice")
            line = await get_model("FinancialDocumentLine").filter(financial_document=invoice.id).first()
            await line.update(description="Widget " + probe)
            await invoice.fetch_related("contact")
            await invoice.contact.update(name="Acme " + probe)
        documents = await controller._get_portal_documents()
        slug = next(s for s, c in documents.items() if c["model"] == "FinancialDocument")

        html = await controller.portal_document_detail(_PortalRequest(), slug, invoice.id)

        injected = []

        class _Reader(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag == "ffx-probe":
                    injected.append("<ffx-probe>")
                injected.extend(name for name, value in attrs
                                if name.startswith("on") and "ffxprobe" in (value or ""))

        _Reader(convert_charrefs=True).feed(html)
        self.assertEqual(injected, [], "text from a record was written into the page as markup")
        self.assertIn("Widget", html, "the line description did not render at all")

        escaped = [m.group(0) for m in re.finditer(r"&lt;/?([a-z][a-z0-9-]*)", html)
                   if m.group(1) not in ("ffx-probe", "img")]
        self.assertEqual(escaped, [], "markup the page built itself came out as visible text")

    def test_the_rich_text_value_macro_cannot_run_script(self):
        env = build_portal_jinja_env()
        # The macro file is a WebBlock in a live database; the shipped file is the same text.
        import pathlib

        import fullfinity.modules.portal as portal_pkg

        macros = (pathlib.Path(portal_pkg.__file__).parent / "templates" / "portal_macros.jinja").read_text()
        template = env.from_string(macros + "\n{{ portal_value(field) }}")
        html = template.render(field={"value": _PAYLOAD, "widget": "RichText", "properties": {}})
        self.assertIn("<b>see below</b>", html)
        self.assertNotIn("onerror", html)
        self.assertNotIn("alert(2)", html)

    def test_the_sanitizer_keeps_formatting_and_drops_everything_active(self):
        cases = {
            '<a href="java&#x09;script:alert(1)">x</a>': "<a>x</a>",
            '<svg><g onload="alert(1)"/></svg>ok': "ok",
            '<noscript><p title="</noscript><img src=x onerror=alert(1)>"></noscript>': "",
            "a < b & c": "a &lt; b &amp; c",
            '<div style="background:url(javascript:x)">d</div>': "<div>d</div>",
            '<p>open <i>x': "<p>open <i>x</i></p>",
        }
        for source, expected in cases.items():
            self.assertEqual(str(sanitize_html(source)), expected, source)

    def test_no_portal_template_writes_stored_html_with_safe(self):
        """The gate for this class: `|safe` on record data renders fine and raises nothing, so
        a portal template may mark only markup it builds ITSELF as safe (the one translated
        sentence that wraps an escaped name in `<strong>`). Record HTML goes through
        `|sanitize_html`."""
        import pathlib
        import re

        import fullfinity

        root = pathlib.Path(fullfinity.__file__).parent
        allowed = re.compile(r"\{\{\s*t\(")  # a translated sentence the template composes itself
        offenders = []
        for path in root.rglob("*portal*.jinja"):
            if "tests" in path.parts:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"\|\s*safe\b", line) and not allowed.search(line):
                    offenders.append(f"{path.relative_to(root)}:{number}")
        self.assertEqual(offenders, [], "record HTML on a portal page goes through |sanitize_html, never |safe")
