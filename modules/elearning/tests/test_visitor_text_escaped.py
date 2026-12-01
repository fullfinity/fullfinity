# SPDX-License-Identifier: Apache-2.0
"""A learner's lesson comment is shown as text, never run as markup.

The eLearning Jinja environment had no autoescaping, so a comment containing `<script>`
reached every learner on the lesson as a script — silently.

Run: ./fullfinity-server -c config.yaml test --module elearning -k test_visitor_text_escaped
"""

from fullfinity.engine.testing import TestCase


class TestElearningVisitorTextEscaped(TestCase):
    async def test_comment_markup_is_escaped(self):
        from fullfinity.modules.elearning.routes.course import elearning_jinja_env

        html = elearning_jinja_env.from_string("<div>{{ c.content }}</div>").render(
            c={"content": "<img src=x onerror=alert(1)>"}
        )
        self.assertNotIn("<img", html)

    async def test_json_props_and_built_html_still_render(self):
        from fullfinity.modules.elearning.routes.course import elearning_jinja_env

        html = elearning_jinja_env.from_string(
            "<div data-props='{{ props | tojson }}'></div>{{ body | safe }}"
        ).render(props={"a": "it's"}, body="<p>ok</p>")
        self.assertIn("<p>ok</p>", html)
        self.assertNotIn("it's", html)  # tojson escapes the quote that would close the attribute
