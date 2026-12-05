# SPDX-License-Identifier: Apache-2.0
"""A message's placeholder may have any name — including the translation function's own.

`t('Results for “{text}”', text=query)` crashed the portal's search page with "got multiple
values for argument 'text'": the template `t` took its message as an argument named `text`, so
a placeholder of that name collided with it. The message argument is positional-only now, in
every `t` a template or Python code calls.
"""
from fullfinity.engine.i18n import t
from fullfinity.engine.jinja_filters import create_translate_function
from fullfinity.engine.testing import TestCase


class TestPlaceholderNames(TestCase):
    def test_a_template_placeholder_may_be_called_text(self):
        translate = create_translate_function({})
        self.assertEqual(translate("Results for “{text}”", text="invoice"), "Results for “invoice”")

    def test_a_python_placeholder_may_be_called_template(self):
        self.assertEqual(t("Saved {template}", template="Quote"), "Saved Quote")
