from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class SaleOrderEcommerce(Model):
    """Extends SaleOrder with ecommerce cart functionality.

    In ecommerce, the shopping cart IS a SaleOrder quote. This extension adds
    session tracking for guest carts and abandoned cart recovery.
    """

    __inherit__ = "SaleOrder"

    # Session tracking for guest carts
    ecommerce_session_id = Char(
        max_length=100,
        description="Ecommerce Session",
        index=True,
        hint="Browser session identifier for guest carts",
    )

    # Guest checkout info (before Contact is fully set up)
    guest_email = Char(
        max_length=255,
        description="Guest Email",
    )

    # Abandoned cart tracking
    recovery_email_sent = Boolean(
        default=False,
        description="Recovery Email Sent",
    )
    recovery_email_sent_at = Datetime(
        description="Recovery Email Sent At",
    )

    # === Cart Helper Methods ===

    async def get_or_create_cart(cls, session_id=None, contact=None, website=None):
        """Find an active ecommerce cart (quote) or create a new one.

        For logged-in users, looks up by contact. For guests, by session_id.
        Returns a SaleOrder in Quote state with origin='Ecommerce'.
        """
        cart = None

        # Try contact cart first (logged-in user)
        if contact:
            cart = (
                await cls.filter(
                    contact=contact.id,
                    state="Quote",
                    origin="Ecommerce",
                )
                .order_by("id DESC")
                .first()
            )

        # Try session cart (guest)
        if not cart and session_id:
            cart = (
                await cls.filter(
                    ecommerce_session_id=session_id,
                    state="Quote",
                    origin="Ecommerce",
                )
                .order_by("id DESC")
                .first()
            )

        if cart:
            return cart

        # Need a contact to create a SaleOrder — use or create a Website Visitor
        if not contact:
            contact = await cls._get_or_create_guest_contact(website)

        # Create new quote as cart
        vals = {
            "state": "Quote",
            "origin": "Ecommerce",
            "contact": contact.id,
        }

        if session_id:
            vals["ecommerce_session_id"] = session_id

        if website:
            await website.fetch_related("company", "shop_pricelist", "shop_currency")
            if website.company:
                vals["company"] = website.company.id
            if website.shop_pricelist:
                vals["pricelist"] = website.shop_pricelist.id
            if website.shop_currency:
                vals["currency"] = website.shop_currency.id

        # Ensure currency is always set — fall back to company currency or first available
        if "currency" not in vals:
            Currency = get_model("Currency")
            if website and website.company:
                await website.company.fetch_related("currency")
                if website.company.currency:
                    vals["currency"] = website.company.currency.id
            if "currency" not in vals:
                default_currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
                if default_currency:
                    vals["currency"] = default_currency.id

        cart = await cls.create(**vals)
        return cart[0]

    async def _get_or_create_guest_contact(cls, website=None):
        """Get or create a placeholder 'Website Visitor' contact for guest carts."""
        env = env_ctx.get()
        Contact = get_model("Contact")

        guest = await Contact.filter(
            name="Website Visitor",
            email="guest@ecommerce.local",
        ).first()

        if not guest:
            guest = await Contact.create(
                name="Website Visitor",
                email="guest@ecommerce.local",
                entity_type="Person",
            )
            guest = guest[0]

        return guest

    async def merge_guest_cart(cls, session_id, contact):
        """Merge a guest session cart into a logged-in user's cart.

        If the user already has an active ecommerce cart, merge lines from
        the guest cart. Otherwise, just reassign the guest cart.
        """
        guest_cart = await cls.filter(
            ecommerce_session_id=session_id,
            state="Quote",
            origin="Ecommerce",
        ).first()

        if not guest_cart:
            return None

        # Check if guest cart is still using the placeholder contact
        guest_contact = await cls._get_or_create_guest_contact()
        is_guest = guest_cart.contact.id == guest_contact.id

        if not is_guest:
            # Already assigned to a real contact, nothing to merge
            return guest_cart

        # Find user's existing ecommerce cart
        user_cart = (
            await cls.filter(
                contact=contact.id,
                state="Quote",
                origin="Ecommerce",
            )
            .order_by("id DESC")
            .first()
        )

        if not user_cart:
            # Just reassign the guest cart to the user
            await guest_cart.update(contact=contact.id)
            return guest_cart

        # Merge lines from guest cart into user cart
        env = env_ctx.get()
        SaleOrderLine = get_model("SaleOrderLine")

        await guest_cart.fetch_related("lines")
        await user_cart.fetch_related("lines")

        for guest_line in guest_cart.lines or []:
            if not guest_line.product_variant:
                continue

            guest_variant_id = guest_line.product_variant.id

            # Check if user cart already has this variant
            existing = None
            for user_line in user_cart.lines or []:
                user_variant_id = user_line.product_variant.id
                if user_variant_id == guest_variant_id:
                    existing = user_line
                    break

            if existing:
                new_qty = (existing.quantity or 0) + (guest_line.quantity or 0)
                await existing.update(quantity=new_qty)
            else:
                await SaleOrderLine.create(
                    order=user_cart.id,
                    product_variant=guest_variant_id,
                    quantity=guest_line.quantity,
                    unit_price=guest_line.unit_price,
                    description=guest_line.description,
                )

        # Cancel guest cart
        await guest_cart.update(state="Cancelled")
        return user_cart

    async def set_checkout_contact(self, contact, shipping_address=None, billing_address=None):
        """Replace the placeholder guest contact with the real customer at checkout."""
        vals = {"contact": contact.id}
        if shipping_address:
            vals["delivery_address"] = shipping_address
        if billing_address:
            vals["invoice_address"] = billing_address
        await self.update(**vals)

    async def process_abandoned_carts(cls):
        """Cron job: send recovery emails for abandoned ecommerce carts."""
        env = env_ctx.get()
        Website = get_model("Website")

        websites = await Website.filter(
            active=True,
            abandoned_cart_recovery=True,
        ).all()

        for website in websites:
            delay_minutes = website.abandoned_cart_delay or 60
            cutoff = datetime.now() - timedelta(minutes=delay_minutes)

            carts = (
                await cls.filter(
                    state="Quote",
                    origin="Ecommerce",
                    recovery_email_sent=False,
                    updated_date__lt=cutoff,
                )
                .prefetch_related("contact", "lines")
                .all()
            )

            for cart in carts:
                # Need an email to send recovery
                email = cart.guest_email
                if not email and cart.contact:
                    email = cart.contact.email if cart.contact else None

                # Skip placeholder guest contact email
                if not email or email == "guest@ecommerce.local":
                    continue

                # Skip empty carts
                if not cart.lines:
                    continue

                try:
                    EmailTemplate = get_model("EmailTemplate")
                    await EmailTemplate.send_by_identifier(
                        "ecommerce_abandoned_cart",
                        to_email=email,
                        context={"cart": cart, "website": website},
                    )
                    await cart.update(
                        recovery_email_sent=True,
                        recovery_email_sent_at=datetime.now(),
                    )
                except Exception:
                    # Don't fail the cron if one email fails, but log it so a
                    # broken template/SMTP config doesn't silently stop recovery.
                    logger.exception(
                        "Abandoned-cart recovery email failed for cart %s",
                        cart.id,
                    )
