# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import round_money


class SaleOrderEcommerce(Model):
    """Extends SaleOrder with ecommerce cart functionality.

    In ecommerce, the shopping cart IS a SaleOrder quote. This extension adds
    session tracking for guest carts and abandoned cart recovery.
    """

    __inherit__ = "SaleOrder"

    # A cart is not "a quotation that happens to have come from the web" — it is the live
    # basket a browser is filling right now, and the storefront is the only thing that
    # creates one. Without a marker of its own, the cart was resolved as "the newest
    # Quote-state order with origin='Ecommerce' for this shopper", so anything merely
    # SHAPED like that silently became their cart: duplicating a past web order in the
    # back office (a normal way to draft a repeat quotation) handed its lines to the
    # customer's live cart, and each copy added another order competing to be "the" one.
    # `clone=False` is what keeps a copy from inheriting cart identity.
    is_cart = Boolean(
        default=False,
        index=True,
        clone=False,
        description="Live Cart",
        hint="This order is a shopper's live storefront cart, not a quotation",
    )

    # Session tracking for guest carts. Not cloneable: a copy of an order is not the
    # browser session that raised it, and a copy carrying the session would answer that
    # visitor's cart lookup.
    ecommerce_session_id = Char(
        max_length=100,
        description="Ecommerce Session",
        index=True,
        clone=False,
        hint="Browser session identifier for guest carts",
    )

    # WHICH storefront raised this cart. The website was passed into `_create_cart` from the
    # start and used only to derive the company and the guest contact — never recorded — so
    # nothing downstream could tell one site's carts from another's. Abandoned-cart recovery
    # is what that cost: it loops every site with recovery enabled and, with no way to narrow
    # the query, processed EVERY cart in the install once per site, each time building the
    # link from that site's own domain. Two storefronts meant two emails per cart, at least
    # one pointing at the wrong shop.
    #
    # Not cloneable, for the same reason as the session: a copy of an order is not the visit
    # that raised it.
    website = ManyToOne(
        "Website",
        related_name="carts",
        on_delete="SET NULL",
        clone=False,
        index=True,
        description="Website",
        hint="The storefront this cart was raised on",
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

    # === Shipping Hooks (base no-ops) ===
    # Shipping is an optional feature: the ecommerce_shipping bridge (active only
    # when the shipping catalog is installed) overrides these to expose real
    # methods at checkout. Base ecommerce has no shipping, so options are empty
    # and applying a method is a no-op — the storefront simply shows no shipping
    # section. Keeping the seam here means checkout.py never references the
    # ShippingMethod model directly (which may not exist).

    async def amount_payment_must_cover(self) -> float:
        """A cart has no other way to be accepted — payment at the shown price IS the
        order — so only payment of its CURRENT total confirms it. A checkout started at one
        total and paid after the basket grew (another tab, or a crafted cart update) used to
        confirm the larger order for the smaller amount."""
        if self.is_cart:
            await self.fetch_related("currency")
            return round_money(float(self.total), self.currency)
        return await super().amount_payment_must_cover()

    async def ecom_shipping_options(self):
        """The shipping methods offered for this cart at checkout, as `(method, price)`
        pairs — the price what the method charges THIS cart, in the cart's currency.

        Base ecommerce offers none; ecommerce_shipping overrides this.
        """
        return []

    async def ecom_apply_shipping(self, method_id):
        """Apply the selected shipping method (by id) to this cart.

        Base ecommerce ignores it; ecommerce_shipping overrides this.
        """
        return None

    async def ecom_selected_shipping_id(self):
        """The shipping method this cart currently carries, so checkout can show the
        buyer's own choice back to them rather than the first option on the list.

        Base ecommerce has no shipping catalog; ecommerce_shipping overrides this.
        """
        return None

    # === Cart Helper Methods ===

    async def resolve_cart(cls, session_id=None, contact=None, website=None, create=False):
        """The visitor's cart. Creates one only when `create=True`.

        `create` marks the difference between LOOKING AT a cart and CHANGING one, and it
        defaults to the harmless answer. Every read path (the header badge, the cart page,
        the shipping options, the checkout page) used to create, so merely loading a shop
        page minted an empty Quote — one per visitor, bots included, landing in the sales
        team's quotation list. A cart is a record of something the shopper did; it is born
        when they add the first item.

        The whole resolution runs as the STOREFRONT'S company, not the shopper's. A cart is
        raised by the site, so the site's company is the one whose orders and pricelists it
        reads and the one the new cart belongs to. A customer is not staff: their own
        company selection is an accident of how their account was made, and for a portal
        account it can legitimately be empty — under which every company-scoped read returns
        nothing, so the shopper's existing cart went unfound (a fresh one per request) and
        no pricelist resolved (the insert then died on the not-null pricelist column).
        """
        storefront_company_id = None
        if website:
            await website.fetch_related("company", "shop_pricelist", "shop_currency")
            if website.company:
                storefront_company_id = website.company.id

        # A falsy company is a no-op, so a site with no company behaves exactly as before.
        with as_company(storefront_company_id):
            # A visitor who filled a guest cart and THEN logged in / signed up arrives here
            # with both a real contact and the guest's session cookie. Fold the guest cart
            # into their account before resolving, so anonymous items are never lost. This
            # runs on READS too — the first authenticated page load is usually a read, and
            # a merge that waited for the next write would show the shopper an empty basket
            # in the meantime. merge_guest_cart is idempotent (it cancels/reassigns the
            # guest cart), so repeat calls after the merge are cheap no-ops.
            if contact and session_id:
                await cls.merge_guest_cart(session_id, contact)

            cart = await cls.find_open_cart(session_id, contact)
            if cart is not None or not create:
                return cart

            return await cls._create_cart(session_id, contact, website, storefront_company_id)

    async def storefront_pricelist(cls, website, contact=None):
        """The pricelist a shopper lands on before choosing one — THE storefront rule.

        The customer's own negotiated list (their account's first), else the shop's
        pricelist, else the company default. Returns `(pricelist, deliberate)`:
        `deliberate` is False only for the last-resort default, which a pricelist the
        shopper picks may replace. The price display and the cart both ask this; they
        used to answer it separately.
        """
        if website is not None:
            await website.fetch_related("shop_pricelist")
        if contact is not None:
            resolved = await contact.get_customer_pricelist()
            if resolved is not None:
                return resolved, True
        if website is not None and website.shop_pricelist:
            return website.shop_pricelist, True
        return await cls.get_default_pricelist(contact), False

    async def get_or_create_cart(cls, session_id=None, contact=None, website=None):
        """Find an active ecommerce cart (quote) or create a new one.

        The write half of `resolve_cart` — call it only from a path that is CHANGING the
        cart (adding an item, placing the order). A read wants `resolve_cart(...)` and the
        `None` it may answer with.
        """
        return await cls.resolve_cart(
            session_id=session_id, contact=contact, website=website, create=True
        )

    async def find_open_cart(cls, session_id, contact):
        """The visitor's open cart, or None — a LOOKUP, never a create.

        Split out from `get_or_create_cart` for callers that want to act on a cart only if
        one exists (re-pricing it when the shopper switches pricelist, say). Creating one
        there would mint an empty order for every visitor who touched the control, none of
        which any shopper ever asked for.

        The account wins over the session: a signed-in shopper's cart is theirs wherever
        they opened it, and the guest cart has already been folded into it by then.
        """
        if contact:
            cart = (
                await cls.filter(
                    contact=contact.id,
                    state="Quote",
                    origin="Ecommerce",
                    is_cart=True,
                )
                .order_by("id DESC")
                .first()
            )
            if cart:
                return cart

        if session_id:
            return (
                await cls.filter(
                    ecommerce_session_id=session_id,
                    state="Quote",
                    origin="Ecommerce",
                    is_cart=True,
                )
                .order_by("id DESC")
                .first()
            )
        return None

    async def _resolve_shop_salesperson_id(cls, website):
        """Who storefront orders are credited to when the customer has no account owner.

        The configured `shop_salesperson` first; failing that the site's first
        administrator, so a store nobody has configured still never credits the shopper.
        Returns an id — the shopper has no read access to User, and an id is all the
        order needs.
        """
        if website and website.shop_salesperson_id:
            return website.shop_salesperson_id

        # The storefront acting on its own behalf: the shopper cannot query users.
        User = get_model("User")
        with elevate():
            admin = (
                await User.filter(active=True, groups__identifier="core_admin")
                .order_by("id ASC")
                .first()
            )
        return admin.id if admin else None

    async def _create_cart(cls, session_id, contact, website, storefront_company_id):
        """Start a new cart, run inside the storefront's company scope.

        Reached only after `resolve_cart` has looked and found nothing.
        """
        # Need a contact to create a SaleOrder — use or create a Website Visitor. The
        # placeholder is SHARED by every anonymous shopper, so from here on the browser
        # session is the only thing that tells one visitor's cart from another's.
        if not contact:
            contact = await cls._get_or_create_guest_contact(website)
            # An anonymous visitor with no session cookie has no identity a cart can be
            # keyed by, and keying by the shared placeholder handed them whichever guest
            # cart already existed — someone else's basket. The routes mint the cookie
            # before they create, so this is a backstop; it fails towards an isolated cart
            # rather than a shared one.
            if not session_id:
                session_id = str(uuid.uuid4())

        # Create new quote as cart
        vals = {
            "state": "Quote",
            "origin": "Ecommerce",
            "is_cart": True,
            "contact": contact.id,
        }

        if session_id:
            vals["ecommerce_session_id"] = session_id

        if storefront_company_id:
            vals["company"] = storefront_company_id

        if website:
            vals["website"] = website.id

        # A storefront order must never be credited to the shopper. SaleOrder.create fills
        # in the account's owner when the customer has one; this supplies the storefront's
        # own answer when they don't, because the only thing left below it is the field's
        # logged-in-user default — which here is the customer, or the public user.
        if not await contact.get_customer_salesperson_id():
            shop_salesperson_id = await cls._resolve_shop_salesperson_id(website)
            if shop_salesperson_id:
                vals["user"] = shop_salesperson_id

        # The storefront rule (storefront_pricelist). Resolved here rather than left to
        # the order's own compute so a shop with no pricelist at all fails with the
        # cart's context instead of a not-null violation deep in the insert. Currency
        # always follows the resolved pricelist.
        resolved_pricelist, _deliberate = await cls.storefront_pricelist(website, contact)
        if not resolved_pricelist:
            raise UserError(
                t("This store has no price list, so a cart cannot be started. Please contact us.")
            )

        await resolved_pricelist.fetch_related("currency")
        vals["pricelist"] = resolved_pricelist.id
        if resolved_pricelist.currency:
            vals["currency"] = resolved_pricelist.currency.id

        # Ensure currency is always set — storefront currency, then company currency,
        # then any available.
        if "currency" not in vals:
            Currency = get_model("Currency")
            if website and website.shop_currency:
                vals["currency"] = website.shop_currency.id
            elif website and website.company:
                await website.company.fetch_related("currency")
                if website.company.currency:
                    vals["currency"] = website.company.currency.id
            if "currency" not in vals:
                default_currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
                if default_currency:
                    vals["currency"] = default_currency.id

        # get_or_create, not create: a storefront can fire several writes at once (two
        # add-to-cart clicks, a wishlist move) and they all land here on the visitor's first
        # one. This hands every one of them the same cart instead of one cart each. What
        # IDENTIFIES a cart is the browser session for a visitor and the account for a
        # signed-in shopper — the guest contact is shared, so it is never the key: a
        # session is always present for a guest by the time we get here.
        lookup = {"ecommerce_session_id": session_id} if session_id else {"contact": contact.id}
        lookup["state"] = "Quote"
        lookup["origin"] = "Ecommerce"
        lookup["is_cart"] = True
        cart, _created = await cls.get_or_create(
            defaults={k: v for k, v in vals.items() if k not in lookup}, **lookup
        )
        return cart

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
            is_cart=True,
        ).first()

        if not guest_cart:
            return None

        # Only a cart still owned by the shared placeholder contact is a "guest" cart to
        # fold in. If it already belongs to a real contact (e.g. the same user's own cart
        # after a prior merge), there is nothing to do — this is what makes repeat calls
        # idempotent.
        guest_contact = await cls._get_or_create_guest_contact()
        if guest_cart.contact_id != guest_contact.id:
            return guest_cart
        # A real customer's session cookie must never merge their own cart into itself.
        if contact.id == guest_contact.id:
            return guest_cart

        # Find user's existing ecommerce cart
        user_cart = (
            await cls.filter(
                contact=contact.id,
                state="Quote",
                origin="Ecommerce",
                is_cart=True,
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
            guest_variant_id = guest_line.product_variant_id
            if not guest_variant_id:
                continue

            # Check if user cart already has this variant
            existing = None
            for user_line in user_cart.lines or []:
                if user_line.product_variant_id == guest_variant_id:
                    existing = user_line
                    break

            if existing:
                new_qty = existing.quantity + guest_line.quantity
                await existing.update(quantity=new_qty)
            else:
                await SaleOrderLine.create(
                    order=user_cart.id,
                    product_variant=guest_variant_id,
                    quantity=guest_line.quantity,
                    unit_price=guest_line.unit_price,
                    description=guest_line.description,
                )

        # Cancel guest cart — and drop its cart identity, so nothing resolves it again.
        await guest_cart.update(state="Cancelled", is_cart=False)
        return user_cart

    async def set_checkout_contact(self, contact, shipping_address=None, billing_address=None):
        """Replace the placeholder guest contact with the real customer at checkout."""
        vals = {"contact": contact.id}
        if shipping_address:
            vals["delivery_address"] = shipping_address
        if billing_address:
            vals["invoice_address"] = billing_address
        await self.update(**vals)

    async def _on_order_confirmed(self):
        """Email the buyer their confirmed order, with the PDF attached.

        Hooks the shared post-confirmation seam (the same one promotions and elearning
        use), so it fires however the order was confirmed — a gateway callback, a free
        order that skipped payment, a bank-transfer order confirmed by staff — rather
        than only on the one path that happens to run through the checkout controller.
        """
        await super()._on_order_confirmed()
        await self._send_order_confirmation_email()

    async def action_confirm(self):
        """Retire the cart marker as the basket becomes an order, then confirm.

        Before super(), not after: `_controlled_edits` freezes a Confirmed order to
        state/terms/lines, so the same write one line later would be refused for anyone
        without elevated rights. A confirmed order is an ORDER — the shopper's next visit
        must start a fresh basket, not resolve the one they just paid for.
        """
        if self.is_cart:
            await self.update(is_cart=False)
        return await super().action_confirm()

    async def _send_order_confirmation_email(self):
        """Send the storefront order confirmation. Never raises.

        A failure here must not unwind a confirmation: by the time this runs the order
        IS confirmed, the customer HAS paid, and stock/accounting have already moved. An
        exception would propagate into `action_confirm` and surface to the payment
        callback as "failed to confirm order" for an order that is, in fact, confirmed.
        So the send is best-effort and logged.

        No "already sent" flag guards this. `action_confirm` refuses any state but
        Quote/Sent and flips to Confirmed before calling the seam, so one confirmation
        sends one email. The remaining path — cancel, reset to draft, confirm again — is
        a real re-confirmation the customer SHOULD hear about, which a sent-once flag
        would silently suppress. The queued mail is linked to the order (model/document)
        and the PDF is filed against it, so the trail already exists without a column.
        """
        if self.origin != "Ecommerce":
            return

        try:
            await self.fetch_related("contact", "company")

            # Guests have no account, so the address they typed at checkout is the only
            # one there is; a signed-in customer's contact wins over it.
            email = (self.contact.email if self.contact else None) or self.guest_email
            if not email or email == "guest@ecommerce.local":
                logger.warning(
                    "Order %s confirmed with no usable customer email; "
                    "confirmation not sent.",
                    self.name,
                )
                return

            template = await self._resolve_order_email_template()
            if not template:
                logger.warning(
                    "Order %s confirmed but no order-confirmation email template is "
                    "configured or shipped; nothing sent.",
                    self.name,
                )
                return

            # The template carries `report: sale_order_print`, so `send_document` renders
            # that PDF in the customer's language and attaches it — the whole point of
            # this email being more than a receipt line.
            await template.send_document(
                "SaleOrder",
                self.id,
                to_emails=[email],
                company=self.company,
                contact=self.contact,
                tracking_identifier=f"order_confirmation_{self.id}",
            )
        except Exception:
            logger.exception(
                "Failed to send the order confirmation for %s. The order is confirmed; "
                "only the email failed.",
                self.name,
            )

    async def _resolve_order_email_template(self):
        """The shared order email `sales` ships — NOT an ecommerce-specific copy.

        A webshop confirmation and a sales-desk order email are the same document to the
        same customer with the same PDF attached, so they are one template that branches
        on `state` (quote vs order) and `origin` (webshop vs desk). Ecommerce shipped a
        near-identical second template that nothing ever sent; keeping it would have meant
        a merchant rewording "the order email" in one place and not seeing it in the other.

        Deliberately not a per-storefront setting either: an order carries no link to the
        storefront that raised it (the cart knows its Website only while being built), so
        there is nothing to resolve an override against. Customising means editing this
        template record, which is what EmailTemplate records are for.
        """
        EmailTemplate = get_model("EmailTemplate")
        return await EmailTemplate.filter(identifier="sale_order_send_template").first()

    async def process_abandoned_carts(cls):
        """Cron job: send recovery emails for abandoned ecommerce carts."""
        Website = get_model("Website")
        EmailTemplate = get_model("EmailTemplate")
        OutgoingMailServer = get_model("OutgoingMailServer")

        websites = await Website.filter(
            active=True,
            abandoned_cart_recovery=True,
        ).all()

        for website in websites:
            # Resolve the recovery template: the store's chosen one, else the
            # built-in default shipped in data/email_templates.yaml.
            await website.fetch_related("recovery_email_template")
            template = website.recovery_email_template
            if not template:
                template = await EmailTemplate.filter(
                    identifier="ecommerce_abandoned_cart_recovery"
                ).first()
            if not template:
                logger.warning(
                    "Abandoned-cart recovery enabled for website %s but no email "
                    "template is configured or shipped; skipping.",
                    website.id,
                )
                continue

            base_url = (
                f"https://{website.domain}" if website.domain else await get_base_url()
            ).rstrip("/")

            # `is None`, not `or`: 0 is a real setting — "the moment the cart goes quiet" —
            # and `or` silently turned it into an hour, so a store that asked for immediate
            # recovery got none until the cart was an hour old.
            delay_minutes = 60 if website.abandoned_cart_delay is None else website.abandoned_cart_delay
            # `utc_now()`, because `updated_date` is stored as naive UTC: this was built from
            # a naive LOCAL `datetime.now()`, so the cutoff was wrong by the server's offset —
            # recovery early east of UTC, late west of it, invisible on a UTC machine. It is
            # why this passed on the author's box (+05:30 put the cutoff four and a half hours
            # in the FUTURE, so every cart qualified) and failed in CI.
            cutoff = utc_now() - timedelta(minutes=delay_minutes)

            # This site's carts, not the whole install's. The loop is per WEBSITE and the
            # link below is built from this site's domain, so an unscoped query emailed every
            # shopper once per storefront, pointing some of them at a shop they never visited.
            #
            # No backfill for rows that predate the `website` column: a cart old enough to
            # qualify has already been through this job and carries `recovery_email_sent`,
            # so the un-migrated set is empty by the time anyone upgrades.
            carts = (
                await cls.filter(
                    website=website.id,
                    state="Quote",
                    origin="Ecommerce",
                    is_cart=True,
                    recovery_email_sent=False,
                    updated_date__lt=cutoff,
                )
                .prefetch_related("contact", "lines", "currency", "company")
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
                    async with savepoint():
                        # Render through the shared email pipeline (contact-language localization +
                        # auto-translate). The storefront link + guest session ride in as email
                        # extra_context: base_url overrides the default install URL with the store's
                        # own domain, and ecommerce_session_id is coerced to "" (never "None") for the
                        # recovery URL. Both resolve as email globals, so the template needs no
                        # hand-assembled context (see EMAIL_GLOBALS / EmailTemplate.render_template).
                        rendered = await template.render_template(
                            template, "SaleOrder", cart.id,
                            extra_context={
                                "base_url": base_url,
                                "ecommerce_session_id": cart.ecommerce_session_id or "",
                            },
                        )
                        subject = rendered["subject"]
                        body = rendered["content"]

                        await OutgoingMailServer.send_email(
                            author=None,
                            contact_emails=[email],
                            subject=subject,
                            body=body,
                            attachments=[],
                            tracking_identifier=f"abandoned_cart_{cart.id}",
                            layout="Branded",
                            company=cart.company,
                        )
                        await cart.update(
                            recovery_email_sent=True,
                            recovery_email_sent_at=utc_now(),
                        )
                except Exception:
                    # Don't fail the cron if one email fails, but log it so a
                    # broken template/SMTP config doesn't silently stop recovery.
                    logger.exception(
                        "Abandoned-cart recovery email failed for cart %s",
                        cart.id,
                    )
