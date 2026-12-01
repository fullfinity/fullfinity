# SPDX-License-Identifier: Apache-2.0
"""An email body is HTML with record data in it — the data is text. A subject is just text.

Email, statement and canned-response templates compiled without autoescaping, so every value
they printed was markup: a contact named `<a href="…">Click to verify</a>` (or a lead typed into
the website's contact form) became a working link in an email sent under the company's name.
The body environment is escaped now. A subject renders through a plain-text overlay of the same
environment — escaped, "Tom & Jerry" would arrive in the inbox as "Tom &amp; Jerry", which is
exactly what campaign subjects and SMS did while they rendered through the HTML block
environment.

`test_every_installed_template_keeps_its_markup` renders every installed template against a
record of its model, so a template — shipped or custom — that prints pre-built HTML as a plain
value (now escaped into visible tags) fails here instead of in a customer's inbox.

Run: ./fullfinity-server -c config.yaml test --module core -k email_escaping
"""

import re

from fullfinity.engine import testing
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase

_NAME = 'Tom & Jerry <a href="https://evil.example">verify</a>'

#: Markup that came out as visible text.
_ESCAPED_TAG = re.compile(r"&lt;/?[a-z][a-z0-9]*(?:\s|&gt;|/)", re.I)


class TestEmailEscaping(TestCase):
    async def _contact_template(self, subject, content):
        ModelRegistry = get_model("ModelRegistry")
        model = await ModelRegistry.filter(model__eq="Contact").first()
        if not model:
            self.skipTest("Contact model registry entry not found")
        return await get_model("EmailTemplate").create(
            name="Escaping probe", subject=subject, content=content, model=model,
        )

    async def test_record_text_is_escaped_in_the_body_and_plain_in_the_subject(self):
        contact = await get_model("Contact").create(name=_NAME, email="escape@example.com")
        template = await self._contact_template("Hello {{ name }}", "<p>Dear {{ name }},</p>")

        result = await template.render_template(template, "Contact", contact.id)

        self.assertIn("<p>Dear Tom &amp; Jerry &lt;a href=", result["content"],
                      "a record value was written into the email body as markup")
        self.assertNotIn('<a href="https://evil.example">', result["content"])
        self.assertEqual(result["subject"], "Hello " + _NAME,
                         "the subject is plain text and must arrive exactly as written")

    async def test_rich_text_on_purpose_is_sanitized_not_trusted(self):
        contact = await get_model("Contact").create(name="Rich", email="rich@example.com")
        template = await self._contact_template(
            "x", "<div>{{ '<b>bold</b><img src=x onerror=alert(1)>' | sanitize_html }}</div>"
        )
        result = await template.render_template(template, "Contact", contact.id)
        self.assertIn("<b>bold</b>", result["content"])
        self.assertNotIn("onerror", result["content"])

    async def test_a_canned_response_escapes_the_record_too(self):
        contact = await get_model("Contact").create(name=_NAME, email="canned@example.com")
        from fullfinity.modules.core.models.email_template import build_render_context

        jinja_env, render_ctx, _ = await build_render_context("Contact", contact.id)
        response = get_model("CannedResponse")(body="Hi {{ name }}")
        self.assertEqual(
            response._render_body(jinja_env, render_ctx),
            "Hi Tom &amp; Jerry &lt;a href=&#34;https://evil.example&#34;&gt;verify&lt;/a&gt;",
        )

    async def test_every_installed_template_keeps_its_markup(self):
        """Escaping must not turn a template's own HTML into visible tags. Every installed
        template is rendered against the first record of its model; one that printed pre-built
        HTML as a plain value would show `&lt;p&gt;` to the customer."""
        templates = await get_model("EmailTemplate").filter().prefetch_related("model").all()
        rendered, found = 0, []
        for template in templates:
            if not template.model:
                continue
            model_name = template.model.model
            try:
                with elevate():
                    record = await get_model(model_name).filter().order_by("id ASC").first()
            except Exception:
                continue
            if not record:
                continue
            try:
                result = await template.render_template(template, model_name, record.id)
            except Exception:
                # A template that needs context only its sender supplies (a payment link,
                # an upload URL) cannot render bare; that says nothing about escaping.
                continue
            rendered += 1
            match = _ESCAPED_TAG.search(result["content"] or "")
            if match:
                body = result["content"]
                found.append(f"{template.identifier or template.name}: …{body[max(match.start() - 60, 0):match.end() + 40]}…")
            if re.search(r"&(?:amp|lt|gt|quot|#\d+);", result["subject"] or ""):
                found.append(f"{template.identifier or template.name}: subject carries an HTML entity: {result['subject']!r}")
        if not rendered and not testing.FULL_INSTALL:
            # `--module core`: the templates that render bare (an order confirmation, a ticket
            # reply) belong to other apps; core's own need context only their sender supplies.
            self.skipTest("Needs the whole product: no template here renders without its sender.")
        self.assertGreater(rendered, 0, "no installed template could be rendered — the audit is vacuous")
        self.assertEqual(
            found, [],
            "templates whose markup is escaped twice — pass pre-built HTML as Markup (or print it "
            "`| sanitize_html`), and keep subjects plain text:\n  " + "\n  ".join(found),
        )
