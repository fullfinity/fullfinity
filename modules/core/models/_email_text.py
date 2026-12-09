# SPDX-License-Identifier: Apache-2.0
"""An email body written as plain text, made into the HTML every email is sent as."""
import re

from fullfinity.engine.migration_helpers import _HTML_TAG, plaintext_to_html

#: A bare http(s) link in plain text, ending before trailing punctuation that closes the sentence.
_BARE_URL = re.compile(r"(?<![\w\"'=/])(https?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]])")


def plaintext_email_to_html(value):
    """`value` as HTML when it is plain text: paragraphs and line breaks as `plaintext_to_html`
    makes them, and each bare link made a link. A body that is already HTML is returned untouched.

    Delivery sends the body as HTML, so plain text with blank lines between its paragraphs arrived
    as one run-on block, its links bare and unclickable."""
    if not value or _HTML_TAG.search(value):
        return value
    return _BARE_URL.sub(r'<a href="\1">\1</a>', plaintext_to_html(value))
