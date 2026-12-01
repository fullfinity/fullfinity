# SPDX-License-Identifier: Apache-2.0
"""
What a customer sees of their own coupons and gift cards on the portal.

The portal renders these through its own record system — a PortalAction naming a
model and two UiViews — so the failure mode is not a wrong number but a page that
does not render at all: a relation the view traverses that the customer has no ACL
for, or a `contact_field` that matches nothing. Neither shows up in a model test,
which is why these drive the real route as a real core_portal user.
"""

import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.portal.routes.portal import PortalController, build_portal_jinja_env
from fullfinity.engine.utils import utc_now


class _PortalRequest:
    """The parts of Request the portal handlers actually read."""

    def __init__(self):
        self.query_params = {}
        self.url = SimpleNamespace(path="/portal")


class TestPortalPromotions(TestCase):
    def _make_controller(self):
        """A controller whose render is reduced to the portal content block — the
        macros plus the list/detail template, without the web/theme wrapper (which
        needs a full web request context)."""
        controller = PortalController()

        async def _render_content_only(request, content_block_id, portal_context):
            macros = controller._get_block_content(await controller._get_portal_block("portal_macros"))
            content = controller._get_block_content(await controller._get_portal_block(content_block_id))
            template = build_portal_jinja_env().from_string(macros + "\n" + content)
            return template.render(now=utc_now(), **portal_context)

        controller._render_portal_page = _render_content_only
        return controller

    async def _portal_customer(self):
        """A real core_portal user linked to a contact."""
        Contact = get_model("Contact")
        User = get_model("User")
        Group = get_model("Group")

        contact = (await Contact.create(name=f"Coupon Holder {uuid.uuid4().hex[:6]}"))[0]
        email = f"holder-{uuid.uuid4().hex[:8]}@test.fullfinity"
        await User.create(name="Coupon Holder", email=email, state="Activated", contact=contact)
        user = await User.filter(email__eq=email).first()
        portal_group = await Group.filter(identifier__eq="core_portal").first()
        self.assertIsNotNone(portal_group, "core_portal group is missing")
        # `set`, not `link`: a new user starts from the Default User Template, which
        # includes core_internal — and the portal treats anyone internal as staff, so
        # `link` leaves a user who is scoped to nothing and sees every customer's rows.
        await user.update(groups=[["set", [portal_group.id]]], contact=contact)
        await user.fetch_related("contact")
        self.assertEqual(user.contact_id, contact.id, "portal user is not linked to its contact")
        return user, contact

    async def _slug_for(self, controller, model_name):
        documents = await controller._get_portal_documents()
        slug = next((s for s, c in documents.items() if c["model"] == model_name), None)
        self.assertIsNotNone(slug, f"no active PortalAction for {model_name}")
        return slug

    async def _promotion(self):
        Promotion = get_model("Promotion")
        with elevate():
            return (await Promotion.create(
                code=f"PORTAL{uuid.uuid4().hex[:6].upper()}",
                name="Ten Percent Off Your Next Order",
                trigger="Earned by Ordering",
                discount_type="Percentage",
                discount_percentage=10.0,
                state="Active",
                terms_conditions="<p>One use per customer. Not valid with other offers.</p>",
            ))[0]

    # =========================================================================
    # Coupons
    # =========================================================================

    async def test_a_customer_sees_their_own_coupon_and_not_someone_elses(self):
        user, contact = await self._portal_customer()
        _other_user, other_contact = await self._portal_customer()
        promotion = await self._promotion()
        IssuedCoupon = get_model("IssuedCoupon")

        with elevate():
            mine = (await IssuedCoupon.create(
                code=f"MINE{uuid.uuid4().hex[:6].upper()}",
                promotion=promotion.id,
                issued_from=promotion.id,
                contact=contact.id,
                valid_until=date.today() + timedelta(days=30),
            ))[0]
            theirs = (await IssuedCoupon.create(
                code=f"THEIRS{uuid.uuid4().hex[:6].upper()}",
                promotion=promotion.id,
                issued_from=promotion.id,
                contact=other_contact.id,
                valid_until=date.today() + timedelta(days=30),
            ))[0]

        self.act_as(user)
        controller = self._make_controller()
        # The list scopes on the caller's commercial entity only when the portal
        # recognises them as a customer; if that precondition ever breaks, every
        # customer sees every record and only this assertion says why.
        self.assertTrue(
            await controller._is_portal_user(user),
            "the fixture user is not recognised as a portal user, so nothing is scoped",
        )
        self.assertEqual(
            sorted(await controller._get_contact_ids_for_portal(contact)),
            [contact.id],
            "the customer's commercial entity resolved to more than themselves",
        )
        slug = await self._slug_for(controller, "IssuedCoupon")
        html = await controller.portal_document_list(_PortalRequest(), slug)

        self.assertIn(mine.code, html, "the customer's own coupon is missing from their list")
        self.assertNotIn(theirs.code, html, "another customer's coupon leaked into the list")

    async def test_the_detail_page_renders_the_offer_and_its_terms(self):
        """The traversals are the risk: the offer name and the terms both live on
        Promotion, which a portal user has no blanket read on. Without the ACL and
        the record rule the page raises rather than rendering blank, so asserting
        the values are PRESENT is what proves the seam works."""
        user, contact = await self._portal_customer()
        promotion = await self._promotion()
        IssuedCoupon = get_model("IssuedCoupon")

        with elevate():
            coupon = (await IssuedCoupon.create(
                code=f"TERMS{uuid.uuid4().hex[:6].upper()}",
                promotion=promotion.id,
                issued_from=promotion.id,
                contact=contact.id,
                valid_until=date.today() + timedelta(days=30),
            ))[0]

        self.act_as(user)
        controller = self._make_controller()
        slug = await self._slug_for(controller, "IssuedCoupon")
        html = await controller.portal_document_detail(_PortalRequest(), slug, coupon.id)

        self.assertIn(coupon.code, html, "the code is not on the page it exists to show")
        self.assertIn(
            "Ten Percent Off Your Next Order",
            html,
            "the offer name did not resolve through promotion__display_label",
        )
        self.assertIn(
            "One use per customer",
            html,
            "the terms did not resolve through promotion__terms_conditions",
        )

    async def test_a_revoked_coupon_is_not_listed(self):
        """Revoked means we took it back — a return dropped the order below the
        threshold that earned it. Showing the code invites a call about something
        that will never work."""
        user, contact = await self._portal_customer()
        promotion = await self._promotion()
        IssuedCoupon = get_model("IssuedCoupon")

        with elevate():
            coupon = (await IssuedCoupon.create(
                code=f"GONE{uuid.uuid4().hex[:6].upper()}",
                promotion=promotion.id,
                issued_from=promotion.id,
                contact=contact.id,
                valid_until=date.today() + timedelta(days=30),
                revoked_on=utc_now(),
                revoked_reason="Order returned",
            ))[0]

        self.act_as(user)
        controller = self._make_controller()
        slug = await self._slug_for(controller, "IssuedCoupon")
        html = await controller.portal_document_list(_PortalRequest(), slug)

        self.assertNotIn(coupon.code, html, "a revoked coupon was offered to the customer")

    # =========================================================================
    # Gift cards
    # =========================================================================

    async def test_a_card_bought_without_a_named_recipient_reaches_its_buyer(self):
        """The order path fills in `purchaser` and leaves `recipient` blank, so
        scoping the portal on the recipient alone showed a self-bought card to
        nobody. `holder` is the field that answers it."""
        user, contact = await self._portal_customer()
        GiftCard = get_model("GiftCard")

        with elevate():
            card = (await GiftCard.create(
                code=f"GC-{uuid.uuid4().hex[:8].upper()}",
                name="Self bought",
                initial_balance=100.0,
                purchaser=contact.id,
                state="Active",
            ))[0]
            await card.fetch_related("holder")

        self.assertEqual(
            card.holder_id, contact.id, "holder did not fall back to the buyer"
        )

        self.act_as(user)
        controller = self._make_controller()
        slug = await self._slug_for(controller, "GiftCard")
        html = await controller.portal_document_list(_PortalRequest(), slug)

        self.assertIn(card.code, html, "the buyer cannot see the card they bought")

    async def test_a_gifted_card_reaches_the_recipient_not_the_giver(self):
        giver_user, giver = await self._portal_customer()
        recipient_user, recipient = await self._portal_customer()
        GiftCard = get_model("GiftCard")

        with elevate():
            card = (await GiftCard.create(
                code=f"GC-{uuid.uuid4().hex[:8].upper()}",
                name="A present",
                initial_balance=50.0,
                purchaser=giver.id,
                recipient=recipient.id,
                state="Active",
            ))[0]
            await card.fetch_related("holder")

        self.assertEqual(
            card.holder_id, recipient.id, "a named recipient did not win over the buyer"
        )

        controller = self._make_controller()
        slug = await self._slug_for(controller, "GiftCard")

        self.act_as(recipient_user)
        theirs = await controller.portal_document_list(_PortalRequest(), slug)
        self.assertIn(card.code, theirs, "the recipient cannot see the card given to them")

        self.act_as(giver_user)
        givers = await controller.portal_document_list(_PortalRequest(), slug)
        self.assertNotIn(
            card.code, givers, "the giver still sees the balance of a card they gave away"
        )

    async def test_a_cancelled_card_is_not_listed(self):
        user, contact = await self._portal_customer()
        GiftCard = get_model("GiftCard")

        with elevate():
            card = (await GiftCard.create(
                code=f"GC-{uuid.uuid4().hex[:8].upper()}",
                name="Voided",
                initial_balance=25.0,
                purchaser=contact.id,
                state="Cancelled",
            ))[0]

        self.act_as(user)
        controller = self._make_controller()
        slug = await self._slug_for(controller, "GiftCard")
        html = await controller.portal_document_list(_PortalRequest(), slug)

        self.assertNotIn(card.code, html, "a cancelled card was shown as spendable")

    async def test_the_card_detail_page_renders_its_balance(self):
        user, contact = await self._portal_customer()
        GiftCard = get_model("GiftCard")

        with elevate():
            card = (await GiftCard.create(
                code=f"GC-{uuid.uuid4().hex[:8].upper()}",
                name="Readable",
                initial_balance=75.0,
                purchaser=contact.id,
                state="Active",
            ))[0]

        self.act_as(user)
        controller = self._make_controller()
        slug = await self._slug_for(controller, "GiftCard")
        html = await controller.portal_document_detail(_PortalRequest(), slug, card.id)

        self.assertIn(card.code, html, "the code is missing from the card's own page")
        self.assertIn("75", html, "the balance the page exists to show did not render")
