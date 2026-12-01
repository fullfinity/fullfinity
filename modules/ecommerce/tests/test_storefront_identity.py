# SPDX-License-Identifier: Apache-2.0
"""Storefront visitor identity, and the two merchant switches that key on it.

The bug class these pin: an anonymous visitor is NOT unauthenticated. Every one of
them is issued a session for the single shared guest user, and that user has a
Contact of its own ("Guest User"). So ``env.user.contact`` never returns None on a
public page — it returns the SAME record to everybody. Reading it as "the customer"
made the storefront:

* greet strangers as "Guest User" and prefill their address form with that name,
* draw a signed-in account menu (with Log out) for people who were not signed in,
* hand every anonymous visitor the same cart, wishlist and saved addresses,
* write a guest's typed address onto that one shared contact,
* and let anyone read any guest's order confirmation by id.

`_signed_in_contact()` answers the question properly, and these tests pin that it
returns None for the guest user specifically — the case that looks authenticated.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.ecommerce.routes._storefront import (
    guest_checkout_allowed,
    prices_visible,
    sign_in_url,
)


class _StubWebsite:
    """Just the two switches the access rules read."""

    def __init__(self, guest_checkout=True, prices_require_login=False):
        self.guest_checkout = guest_checkout
        self.prices_require_login = prices_require_login


class TestSignedInContact(TestCase):
    """`_signed_in_contact()` / `_is_signed_in()` on the shared web controller."""

    def _controller(self):
        # Composed the way the router composes it for a request: website declares
        # `__inherit__ = "web"`, so at runtime it is one class with core's WebController
        # (which owns `_group_names`). Same stack the portal render smoke test assembles.
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def test_guest_user_is_not_signed_in(self):
        """The shared guest user is the whole point: it HAS a contact, and is not a customer."""
        User = get_model("User")
        guest = await User.filter(identifier="core_guest_user").include_archived().first()
        if not guest:
            self.fail("core_guest_user is not seeded — the storefront's anonymous identity")

        # The premise of the bug: the guest user really does carry a contact, so a
        # `bool(env.user.contact)` check is TRUE for an anonymous visitor.
        await guest.fetch_related("contact")
        self.assertIsNotNone(
            guest.contact,
            "core_guest_user has no contact, so this test no longer proves anything — "
            "re-check why `env.user.contact` was truthy for anonymous visitors.",
        )

        self.act_as(guest)
        controller = self._controller()
        self.assertFalse(await controller._is_signed_in())
        self.assertIsNone(
            await controller._signed_in_contact(),
            "An anonymous visitor resolved to a contact — the storefront will treat the "
            "shared guest contact as the customer again.",
        )

    async def test_signed_in_user_resolves_to_their_own_contact(self):
        """The other half: a real user still gets their real contact."""
        admin = await self.ensure_admin_user()
        await admin.fetch_related("contact")
        self.act_as(admin)

        controller = self._controller()
        self.assertTrue(await controller._is_signed_in())
        contact = await controller._signed_in_contact()
        self.assertIsNotNone(contact)
        self.assertEqual(contact.id, admin.contact.id)


class TestGuestCheckoutSwitch(TestCase):
    """`guest_checkout` — may someone buy without an account?"""

    async def test_allowed_by_default(self):
        self.assertTrue(guest_checkout_allowed(_StubWebsite()))

    async def test_refused_when_switched_off(self):
        self.assertFalse(guest_checkout_allowed(_StubWebsite(guest_checkout=False)))

    async def test_hiding_prices_also_closes_guest_checkout(self):
        """A buyer who may not see a price must not be walked to a total."""
        self.assertFalse(
            guest_checkout_allowed(_StubWebsite(guest_checkout=True, prices_require_login=True))
        )

    async def test_no_website_is_permissive(self):
        """No storefront record resolved → unchanged behaviour, not an accidental lockout."""
        self.assertTrue(guest_checkout_allowed(None))


class TestPriceVisibilitySwitch(TestCase):
    """`prices_require_login` — may someone see prices without an account?"""

    async def test_prices_public_by_default(self):
        self.assertTrue(prices_visible(_StubWebsite(), signed_in=False))

    async def test_hidden_from_anonymous_when_switched_on(self):
        self.assertFalse(
            prices_visible(_StubWebsite(prices_require_login=True), signed_in=False)
        )

    async def test_always_visible_once_signed_in(self):
        """The switch gates anonymous visitors only — signing in is what reveals them."""
        self.assertTrue(
            prices_visible(_StubWebsite(prices_require_login=True), signed_in=True)
        )


class TestSignInUrl(TestCase):
    """The sign-in link carries the visitor back to where they were."""

    async def test_returns_to_the_given_path(self):
        self.assertEqual(sign_in_url("/shop/checkout"), "/login?next=/shop/checkout")

    async def test_query_string_is_encoded_not_merged(self):
        """A `?` in the destination must not become a second parameter of /login."""
        url = sign_in_url("/shop?sort=newest")
        self.assertTrue(url.startswith("/login?next="))
        self.assertNotIn("?sort", url, "the destination's query leaked into /login's own")
        self.assertIn("%3Fsort%3Dnewest", url)
