# SPDX-License-Identifier: Apache-2.0
"""The message a raised error carries must reach the person who caused it.

`raise UserError("The sport lid has no flat face, so it cannot be engraved.")` is written for
a shopper. The middleware wraps it as:

    {"error": t("Error"), "details": "<the sentence>"}

so `error` is a CATEGORY LABEL and `details` is the message. The storefront's request helper
read `e.error` before `e.details`, took the label, and showed a toast saying only "Error" —
the sentence the developer wrote for that exact moment was fetched, parsed, and discarded.

Nothing failed loudly: a toast appeared, it was the right colour, and it said nothing. This
pins the two halves of that contract against each other so neither can move alone.

Run: ./fullfinity-server -c config.yaml test --module core -k error_envelope
"""

import os
import re

from fullfinity.engine.testing import TestCase

# tests/ -> core/ -> modules/ -> fullfinity/  (the package root, which already contains
# `engine` and `modules` — prefixing "fullfinity" again pointed one level too deep).
_PACKAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_MIDDLEWARE = os.path.join(_PACKAGE, "engine", "middleware.py")
_FRAMEWORK = os.path.join(
    _PACKAGE, "modules", "core", "static", "src", "js", "framework.js"
)


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class TestErrorEnvelopeContract(TestCase):
    def test_the_middleware_still_puts_the_message_in_details(self):
        """If the envelope ever changes shape, the client's precedence is wrong again — so
        this is asserted here rather than assumed by the test below."""
        source = _read(_MIDDLEWARE)
        # The message may be built first (`message = _user_message(e)`) and handed to the one
        # error answer, `error_response`; what is pinned is the envelope's shape.
        self.assertTrue(re.search(
            r'"error": t\("Error"\), "details": (_user_message\(e\)|message\b)', source),
            "the UserError envelope changed. `error` is a category label and `details` "
            "carries the message; if that has flipped, the storefront's precedence "
            "(details before error) must flip with it.",
        )

    def test_the_client_prefers_the_message_over_the_label(self):
        source = _read(_FRAMEWORK)
        match = re.search(r"throw new Error\(([^)]*)\)", source)
        self.assertTrue(match, "the request helper no longer throws a resolved message")
        order = match.group(1)
        self.assertLess(
            order.index("e.details"), order.index("e.error"),
            "the request helper reads `error` before `details`. The engine's `error` is the "
            "category label, so every user-facing message raised as a UserError is replaced "
            "by the word 'Error' before it reaches the person who caused it.",
        )

    def test_a_module_route_shape_still_resolves(self):
        """Module routes put their sentence directly in `error` and send no `details`, so the
        precedence has to work for both shapes — not just the engine's."""
        source = _read(_FRAMEWORK)
        match = re.search(r"throw new Error\(([^)]*)\)", source)
        self.assertIn(
            "e.error", match.group(1),
            "`error` is no longer consulted at all, which drops the message for the 22 shop "
            "routes that return {error: '<sentence>'} with no details key",
        )


class TestLicenceReasonIsStaffOnly(TestCase):
    """A licence failure names a commercial state only staff can act on.

    An enterprise gate refuses the same way whoever asks, and every refusal used to be
    rendered into the response verbatim. On a public site that surfaced as a toast reading
    "This feature requires an active Enterprise license. Please contact your administrator."
    on the storefront home page — shown to shoppers, who have no administrator, cannot renew
    a licence, and were being told the operator's billing status by a page the operator did
    not choose to put it on.

    The fix is narrow on purpose and both halves of that are pinned here: the reason is
    withheld from non-staff, and it is keyed on the LicenseError `code` rather than on
    `AccessError`, which the same block serves for ~70 ordinary permission denials whose
    messages must survive untouched.

    Run: ./fullfinity-server -c config.yaml test --module core -k error_envelope
    """

    def test_no_user_is_not_treated_as_staff(self):
        """Fails closed. The suite runs without a request, which is the same 'cannot tell who
        is asking' state as an anonymous visitor — and that must answer 'not staff'."""
        from fullfinity.engine.middleware import _is_internal_request

        self.assertFalse(
            _is_internal_request(),
            "with no identifiable user the request is treated as staff, so a licence "
            "message would be sent to whoever asked — including an anonymous visitor.",
        )

    def test_the_neutral_branch_is_keyed_on_the_licence_code(self):
        source = _read(_MIDDLEWARE)
        self.assertIn(
            'getattr(e, "code", None) == ENTERPRISE_LICENSE_REQUIRED and not _is_internal_request(request)',
            source,
            "the licence branch no longer tests BOTH the code and the caller. Widened to "
            "every AccessError it blanks ~70 ordinary permission denials; dropped the "
            "caller test and it blanks the message staff need to diagnose a lapsed licence.",
        )

    def test_the_neutral_branch_sends_no_code(self):
        """`code` is what the app keys the upgrade dialog on. Sent to a shopper it offers a
        renewal they cannot perform, and states the reason the message just withheld."""
        source = _read(_MIDDLEWARE)
        # Anchored on the licence condition itself: the 500 path asks _is_internal_request()
        # too (who may see a traceback), so "the first call" is not this branch.
        branch = source.split("ENTERPRISE_LICENSE_REQUIRED and not _is_internal_request(request):", 1)[1]
        branch = branch.split("else:", 1)[0]
        self.assertIn('"code": None', branch)
        self.assertIn('"context": None', branch)
        self.assertNotIn("ENTERPRISE_LICENSE_REQUIRED", branch)

    def test_an_ordinary_access_error_keeps_its_own_message(self):
        """The 70-odd `raise AccessError(...)` sites write for the person reading them."""
        source = _read(_MIDDLEWARE)
        ordinary = source.split("_is_internal_request(request):", 1)[1].split("else:", 1)[1]
        self.assertIn('"details": _user_message(e)', ordinary)
        self.assertIn('"code": getattr(e, "code", None)', ordinary)
