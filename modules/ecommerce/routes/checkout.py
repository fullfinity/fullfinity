# SPDX-License-Identifier: Apache-2.0
"""
Checkout routes - Cart page, checkout page, order confirmation.

The cart IS a SaleOrder quote. Checkout assigns the real customer contact,
then hands the buyer to the payment checkout page (SaleOrder.start_payment_checkout).
"""

import json
import os
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.base import Q, elevate, get_model, t
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache

from ._storefront import guest_checkout_allowed, line_thumbnails, prices_visible, sign_in_url


_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
checkout_jinja_env = install_translation_global(
    Environment(
        loader=FileSystemLoader(_template_dir),
        bytecode_cache=template_bytecode_cache(),
        autoescape=True,
    )
)


class EcommerceCheckoutController(Controller):
    """Checkout flow: cart page, checkout page, order confirmation."""

    __inherit__ = "web"

    # The Cart Page is served by /shop/cart and excluded from the website catch-all, so the
    # page builder previewing it at its sentinel slug (`__cart__`) would 404. This alias
    # renders the same cart page at the sentinel slug so the builder's live preview works.
    @route("/__cart__", methods=["GET"], auth="public")
    async def cart_page_builder_preview(self, request: Request):
        """Render the Cart Page at its builder sentinel slug (same as `/shop/cart`)."""
        return await self.cart_page(request)

    @route("/shop/cart", methods=["GET"], auth="public")
    async def cart_page(self, request: Request):
        """Render cart page."""
        self._current_request = request
        # The cart is a builder-editable storefront page, so its live preview needs the
        # draft loaded before _build_render_context reads the theme/brand/chrome from it.
        await self._load_preview_state(request)

        path = "shop/cart"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            SaleOrder = get_model("SaleOrder")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Get cart. `_signed_in_contact()` is None for an anonymous visitor — reading
            # `env.user.contact` here would hand every one of them the same shared cart.
            session_id = request.cookies.get("cart_session")
            contact = await self._signed_in_contact()

            # A storefront that hides prices from anonymous visitors has no cart to show
            # them either — the cart is nothing but prices.
            if not prices_visible(website, contact is not None):
                from fastapi.responses import RedirectResponse

                return RedirectResponse(url=sign_in_url("/shop/cart"), status_code=302)

            # A LOOK at the cart, never a create: this page is linked from every header,
            # and a visitor opening it out of curiosity is not a quotation. The template
            # already draws its own "Your cart is empty" state from a falsy cart.
            cart = await SaleOrder.resolve_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )
            if cart is not None:
                await cart.fetch_related(
                    "lines", "lines__product_variant", "lines__uom", "currency",
                    # The line links back to its product, same as the island.
                    "lines__product_variant__product",
                    # The chosen options, so two variants of one product are tellable apart.
                    "lines__product_variant__attribute_values",
                )

            mock_page = self._create_dynamic_page(
                website=website,
                name="Shopping Cart",
                # Transactional, per-session page — never index it.
                seo_noindex=True,
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            # The CART's currency, like the confirmation page — these are the cart's own
            # amounts, and the cart is denominated by the pricelist it was created on, which
            # is not necessarily the storefront default (a negotiated customer list, or a
            # shopper who switched currency in the header).
            currency_record = cart.currency if cart is not None else None
            currency_symbol = (
                currency_record.symbol
                if currency_record
                else await self._get_currency_symbol(website)
            )

            render_context.update(
                {
                    "cart": cart,
                    "website": website,
                    "currency_symbol": currency_symbol,
                    "currency": currency_display_dict(currency_record)
                    if currency_record
                    else await self._get_currency(website),
                    "line_images": await line_thumbnails(cart.lines) if cart is not None else {},
                }
            )

            # The cart body is the editable "Cart Page": its locked cart core (which reads
            # this render_context) plus any sections the merchant added around it.
            html_content = await self._render_template_page(
                request, "cart", website, mock_page, render_context
            )
            return await self._build_response(request, html_content, request_context)

    @route("/shop/checkout", methods=["GET"], auth="public")
    async def checkout_page(self, request: Request):
        """Render checkout page with address form and payment."""
        self._current_request = request

        path = "shop/checkout"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            SaleOrder = get_model("SaleOrder")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            from fastapi.responses import RedirectResponse

            session_id = request.cookies.get("cart_session")
            contact = await self._signed_in_contact()

            # Both switches are enforced HERE, not only in the form: this is a plain URL a
            # visitor can open (or return to from a bookmark), so a checkout that merely
            # draws a disabled button is not closed at all.
            if contact is None and not guest_checkout_allowed(website):
                return RedirectResponse(url=sign_in_url("/shop/checkout"), status_code=302)

            cart = await SaleOrder.resolve_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )
            if cart is not None:
                await cart.fetch_related("lines", "lines__product_variant", "lines__uom")

            # Nothing to check out — including "no cart at all", which is what a visitor
            # who opens this URL before shopping has. Creating one to discover it is empty
            # left an order behind for every such visit.
            if cart is None or not cart.lines:
                # Redirect to empty cart page
                return RedirectResponse(url="/shop/cart", status_code=302)

            # Fetch shipping methods (empty unless the shipping bridge is installed)
            # `(method, price)` pairs, each price what the method charges this cart.
            shipping_options = await cart.ecom_shipping_options()
            # What the cart already carries, so the form opens on the buyer's own choice.
            selected_shipping_id = await cart.ecom_selected_shipping_id()

            # Does the shop KNOW who is buying? Deliberately not written back over the
            # chrome's `is_authenticated`: that one answers "is someone signed in" and
            # draws the navbar's account menu. Overwriting it with a contact check is what
            # put an account dropdown (and a wishlist button) in front of every anonymous
            # shopper on this page — the shared guest user has a contact, so the check was
            # never false.
            customer_known = contact is not None

            # The addresses this customer can order to (own address first).
            saved_addresses = await self._saved_addresses_for(contact)
            contact_phone = (contact.phone or "") if contact else ""

            mock_page = self._create_dynamic_page(
                website=website,
                name="Checkout",
                # Transactional, per-session page — never index it.
                seo_noindex=True,
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            # The CART's currency, for the same reason the cart page reads it: these are the
            # cart's amounts, and the cart is denominated by the pricelist it was created on.
            await cart.fetch_related("currency")
            currency_record = cart.currency
            currency_symbol = (
                currency_record.symbol
                if currency_record
                else await self._get_currency_symbol(website)
            )

            # tax_breakdown is a computed (non-stored) field, so it isn't on the
            # raw record — resolve it via the shared helper so the storefront shows
            # the real tax lines (VAT 20%, or India CGST/SGST split) not a lump "Tax".
            tax_breakdown = await self._cart_tax_breakdown(cart)

            render_context.update(
                {
                    "cart": cart,
                    "website": website,
                    "shipping_options": shipping_options,
                    "selected_shipping_id": selected_shipping_id,
                    "customer_known": customer_known,
                    "guest_checkout": guest_checkout_allowed(website),
                    "sign_in_url": sign_in_url("/shop/checkout"),
                    "contact": contact,
                    "currency_symbol": currency_symbol,
                    "currency": currency_display_dict(currency_record)
                    if currency_record
                    else await self._get_currency(website),
                    "saved_addresses_json": json.dumps(saved_addresses),
                    "contact_phone": contact_phone,
                    "tax_breakdown": tax_breakdown,
                    "line_images": await line_thumbnails(cart.lines),
                }
            )

            template = checkout_jinja_env.get_template("checkout_page.jinja")
            checkout_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [checkout_content], render_context)
            return await self._build_response(request, html_content, request_context)

    async def _cart_tax_breakdown(self, cart):
        """Resolve the storefront tax breakdown for a cart/order (a SaleOrder).

        `tax_breakdown` is a computed, non-stored field, so it isn't present on a
        plain-fetched record — compute it here: the order's own breakdown, so the checkout
        and confirmation pages show the real per-tax lines (India CGST/SGST split
        included), net of any coupon, identical to the order, invoice and PDF.
        """
        await cart.compute_tax_breakdown()
        return cart.tax_breakdown or []

    async def _address_entry(self, record, *, is_shipping, is_billing):
        """One row for the checkout address picker."""
        country_name = ""
        state_name = ""
        if record.country:
            await record.fetch_related("country")
            country_name = record.country.name if record.country else ""
        if record.state:
            await record.fetch_related("state")
            state_name = record.state.name if record.state else ""
        return {
            "id": record.id,
            # Independent purposes: an address can be offered in both the shipping and
            # the billing picker.
            "is_shipping": is_shipping,
            "is_billing": is_billing,
            "name": record.name or "",
            "street": record.street or "",
            "street2": record.street2 or "",
            "city": record.city or "",
            "state": state_name,
            "zip": record.zip or "",
            "country": country_name,
            "phone": record.phone or "",
        }

    async def _saved_addresses_for(self, contact):
        """The addresses this customer can order to, own address first.

        Their OWN address counts — it is where they live, and it is what every document
        prints when no explicit address is set. Offering only child records meant a
        customer whose address sits on their contact (the usual shape when an admin
        created the account) was shown nothing but "use a new address", typed the same
        address again, and ended up with a copy of themselves saved underneath them.
        """
        if not contact:
            return []

        Contact = get_model("Contact")
        entries = []

        if contact.street:
            entries.append(await self._address_entry(contact, is_shipping=True, is_billing=True))

        # The address book: purpose-flagged addresses the customer chose to keep.
        # One-off addresses (saved=False) are deliberately not offered again.
        children = await Contact.filter(
            Q(parent=contact.id),
            Q(saved=True),
            Q(is_shipping=True) | Q(is_billing=True),
        ).all()
        for child in children:
            entries.append(
                await self._address_entry(
                    child, is_shipping=bool(child.is_shipping), is_billing=bool(child.is_billing)
                )
            )
        return entries

    async def _build_address_contact(self, parent_contact, addr_data, *, is_billing=False,
                                     is_shipping=False, saved=True):
        """Create a child address Contact for a delivery and/or invoice address.

        The purposes are independent flags, so a single address used for both billing and
        shipping is ONE row carrying both — not the two duplicate rows the old address-type
        enum forced. `saved=False` keeps a one-off checkout address out of the customer's
        address book while the order still points at it.
        """
        Contact = get_model("Contact")

        # An address record is named for the PLACE, not the person — a contact's
        # display name is "{parent}, {name}", so copying the customer's own name onto
        # their address made every order read "User A, User A" in the address picker and
        # on the order. Keep an entered name only when it names someone else (a real
        # recipient, worth carrying to the door); otherwise describe the address.
        entered_name = (addr_data.get("name") or "").strip()
        parent_name = (parent_contact.name or "").strip()
        street = addr_data.get("street") or ""
        city = addr_data.get("city") or ""
        if entered_name and entered_name.casefold() != parent_name.casefold():
            label = entered_name
        else:
            label = ", ".join(part for part in (street, city) if part) or parent_name

        vals = {
            "parent": parent_contact.id,
            "entity_type": "Address",
            "is_billing": is_billing,
            "is_shipping": is_shipping,
            "saved": saved,
            "name": label,
            "street": street,
            "street2": addr_data.get("street2") or "",
            "city": city,
            "zip": addr_data.get("zip") or "",
            "phone": addr_data.get("phone") or "",
        }

        # Try to resolve Country by name or ISO code
        country_raw = (addr_data.get("country") or "").strip()
        if country_raw:
            Country = get_model("Country")
            country = await Country.filter(name__iexact=country_raw).first()
            if not country:
                country = await Country.filter(code__iexact=country_raw).first()
            if country:
                vals["country"] = country.id

                # Try to resolve State within that country
                state_raw = (addr_data.get("state") or "").strip()
                if state_raw:
                    CountryState = get_model("CountryState")
                    state = await CountryState.filter(name__iexact=state_raw, country=country.id).first()
                    if not state:
                        state = await CountryState.filter(code__iexact=state_raw, country=country.id).first()
                    if state:
                        vals["state"] = state.id

        # A customer's FIRST address is their own address, not a sub-record of themselves.
        # Writing it onto the customer is what every other part of the product expects (a
        # contact form shows street/city on the contact), and it stops a first order from
        # producing a child record that is a copy of its own parent.
        # Already their own address? Then it IS the address — ordering to it again must not
        # mint a child that duplicates the parent (which is what a second checkout did).
        if (
            (parent_contact.street or "").strip().casefold() == vals["street"].strip().casefold()
            and (parent_contact.city or "").strip().casefold() == vals["city"].strip().casefold()
            and (parent_contact.zip or "").strip().casefold() == vals["zip"].strip().casefold()
        ):
            return parent_contact

        # `saved=False` means the customer asked NOT to keep this one, so it stays a
        # separate throwaway record rather than being written onto them permanently.
        if saved and not (parent_contact.street or "").strip():
            await parent_contact.update(
                street=vals["street"],
                street2=vals["street2"],
                city=vals["city"],
                zip=vals["zip"],
                phone=parent_contact.phone or vals["phone"],
                country=vals.get("country"),
                state=vals.get("state"),
            )
            return parent_contact

        # Reuse the identical address this customer already has rather than adding another
        # row. Checkout is retried in practice — a declined card, a refresh, a second Place
        # Order — and each attempt used to leave one more copy of the same address behind,
        # until the buyer's own address picker was a list of duplicates of itself.
        existing = await Contact.filter(
            parent=parent_contact.id,
            entity_type="Address",
            street=vals["street"],
            street2=vals["street2"],
            city=vals["city"],
            zip=vals["zip"],
            name=vals["name"],
        ).all()
        for candidate in existing:
            if candidate.country_id != vals.get("country") or candidate.state_id != vals.get("state"):
                continue
            # Purposes accumulate: an address first used for delivery and now also for
            # invoicing is still ONE row, carrying both. Same for "keep this one" — a
            # customer who asks to save an address they entered as a one-off gets it saved.
            await candidate.update(
                is_billing=candidate.is_billing or is_billing,
                is_shipping=candidate.is_shipping or is_shipping,
                saved=candidate.saved or saved,
                phone=vals["phone"] or candidate.phone,
            )
            return candidate

        result = await Contact.create(**vals)
        return result[0]

    @staticmethod
    def _own_address_id(raw_id, saved_address_ids):
        """`raw_id` as an int when it is one of the buyer's own addresses, else None."""
        if isinstance(raw_id, bool):
            return None
        try:
            address_id = int(raw_id)
        except (TypeError, ValueError):
            return None
        return address_id if address_id in saved_address_ids else None

    @route("/shop/checkout/confirm", methods=["POST"], auth="public")
    async def checkout_confirm(self, request: Request):
        """Process checkout: assign contact + addresses, initiate payment."""
        body = await request.json()

        with elevate():
            SaleOrder = get_model("SaleOrder")
            Contact = get_model("Contact")

            website = await self._get_website_for_request(request)
            session_id = request.cookies.get("cart_session")

            # Who is buying — None when nobody is signed in (see `_signed_in_contact`).
            contact = await self._signed_in_contact()

            # The switch is enforced at the ACTION, not just on the page that draws the
            # button: this endpoint is reachable directly, and it is the one that creates
            # the order.
            if contact is None and not guest_checkout_allowed(website):
                return JSONResponse(
                    content={"error": t("Please sign in to place your order.")},
                    status_code=403,
                )

            cart = await SaleOrder.resolve_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )
            if cart is not None:
                await cart.fetch_related("lines")

            if cart is None or not cart.lines:
                return JSONResponse(
                    content={"error": t("Your cart is empty.")},
                    status_code=400,
                )

            # For guest checkout, find or create the real contact
            if not contact:
                email = (body.get("email") or "").strip()
                name = (body.get("name") or "").strip()
                phone = (body.get("phone") or "").strip()

                if not email:
                    return JSONResponse(
                        content={"error": t("Please enter your email address.")},
                        status_code=400,
                    )

                # Does this email already have a LOGIN? Then typing it must not be enough to
                # act as its owner: ask them to sign in — the cart survives, it is merged into
                # their account on the next request. Scoped to the website's company (plus
                # company-less contacts): the route is public, so no ambient company filter
                # applies and an unscoped lookup would match another company's customer.
                contact_scope = Q(email=email)
                if website and website.company_id:
                    contact_scope &= (
                        Q(company__id__eq=website.company_id) | Q(company__isnull=True)
                    )
                for existing in await Contact.filter(contact_scope).all():
                    await existing.fetch_related("user")
                    if existing.user:
                        return JSONResponse(
                            content={
                                "error": t(
                                    "An account already exists for this email address. "
                                    "Please sign in to complete your order."
                                ),
                                "sign_in_url": sign_in_url("/shop/checkout"),
                            },
                            status_code=403,
                        )

                # A guest order is filed under a contact made from what THIS buyer typed —
                # never an existing one matched by email. An email address is not proof of
                # identity: adopting the match filed a stranger's order (and, on account
                # terms, its invoice) under someone else's customer record, and wrote the
                # stranger's address and phone onto it. A repeat business customer who wants
                # their orders, prices and terms under one record signs in; staff can still
                # see the guest orders side by side by email and merge them deliberately.
                contact = (
                    await Contact.create(
                        name=name or email,
                        email=email,
                        phone=phone,
                        entity_type="Person",
                    )
                )[0]
                saved_address_ids = set()
            else:
                # The only existing addresses a buyer may name are their OWN — the ones the
                # address picker offered them. Anything else is another customer's record,
                # and an order pointed at it would ship there and print it on the documents.
                saved_address_ids = {
                    entry["id"] for entry in await self._saved_addresses_for(contact)
                }

            # --- Resolve shipping (delivery) address ---
            # `saved` is what decides whether an address joins the customer's reusable
            # address book. An unsaved one is still a real row the order points at — it is
            # simply not offered again. A guest has no address book to opt out of.
            save_shipping = body.get("save_shipping", True) or not contact
            billing_same = body.get("billing_same_as_shipping", True)

            not_yours = JSONResponse(
                content={"error": t("Please choose one of your saved addresses.")},
                status_code=400,
            )

            delivery_address_id = None
            existing_shipping_id = body.get("shipping_address_id")
            if existing_shipping_id:
                delivery_address_id = self._own_address_id(existing_shipping_id, saved_address_ids)
                if delivery_address_id is None:
                    return not_yours
            elif body.get("shipping"):
                # When billing reuses this address, ONE row carries both purposes — the
                # whole point of independent flags over a single address-type enum.
                addr = await self._build_address_contact(
                    contact,
                    body["shipping"],
                    is_shipping=True,
                    is_billing=billing_same,
                    saved=save_shipping,
                )
                delivery_address_id = addr.id

            if not delivery_address_id:
                return JSONResponse(
                    content={"error": t("Please enter a shipping address.")},
                    status_code=400,
                )

            # --- Resolve billing (invoice) address ---
            save_billing = body.get("save_billing", True) or not contact

            billing_address_id = None
            if billing_same:
                billing_address_id = delivery_address_id
            else:
                existing_billing_id = body.get("billing_address_id")
                if existing_billing_id:
                    billing_address_id = self._own_address_id(
                        existing_billing_id, saved_address_ids
                    )
                    if billing_address_id is None:
                        return not_yours
                elif body.get("billing"):
                    addr = await self._build_address_contact(
                        contact, body["billing"], is_billing=True, saved=save_billing,
                    )
                    billing_address_id = addr.id

            await cart.set_checkout_contact(
                contact,
                shipping_address=delivery_address_id,
                billing_address=billing_address_id,
            )

            # Apply shipping method if selected. The ecommerce_shipping bridge
            # resolves the method and (re)creates the priced shipping line; base
            # ecommerce (no shipping catalog) treats this as a no-op.
            # The method the cart already carries is re-applied too: it may have been chosen
            # on the cart page before there was an address, and the address set just above
            # can make it ineligible (another country) or reprice it (a weight band).
            shipping_method_id = (
                body.get("shipping_method_id") or await cart.ecom_selected_shipping_id()
            )
            if shipping_method_id:
                applied = await cart.ecom_apply_shipping(shipping_method_id)
                if applied is None:
                    # Not a method this cart is offered (any more). Placing the order anyway
                    # would ship it on a charge the shop never quoted for this address.
                    return JSONResponse(
                        content={"error": t("That shipping method is not available.")},
                        status_code=400,
                    )
                # Refresh cart to include the new shipping line in total
                cart = await SaleOrder.filter(id=cart.id).prefetch_related("lines").first()

            # Store guest email for abandoned cart recovery
            if body.get("email"):
                await cart.update(guest_email=body["email"])

            # Hand the buyer to the checkout page, which owns method choice AND whatever
            # the chosen gateway wants to draw. The shop used to ask for a payment
            # *session* here and try to present it itself, which only ever worked for a
            # hosted redirect.
            try:
                result = await cart.start_payment_checkout(amount=cart.total)
                return JSONResponse(content=result)
            except Exception as e:
                return JSONResponse(
                    content={"error": str(e)},
                    status_code=400,
                )

    @route("/shop/checkout/thankyou/{order_id:int}", methods=["GET"], auth="public")
    async def checkout_thankyou(self, request: Request, order_id: int):
        """Render thank-you page after successful order."""
        self._current_request = request

        path = f"shop/checkout/thankyou/{order_id}"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            SaleOrder = get_model("SaleOrder")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            order = (
                await SaleOrder.filter(id=order_id)
                .prefetch_related(
                    "lines", "lines__product_variant", "lines__uom", "contact", "currency"
                )
                .first()
            )

            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            # Authorization: this is a PUBLIC endpoint, so an order id in the URL is not proof
            # of ownership — without this check any visitor could enumerate /thankyou/{1,2,3…}
            # and read every customer's name, address, lines and totals (incl. back-office
            # orders). Only show the confirmation to the shopper who actually placed the order:
            # matched by the anonymous `cart_session` cookie that created it, or the logged-in
            # customer's own contact. Refuse non-ecommerce orders outright. A mismatch returns
            # 404 (not 403) so order existence isn't leaked to id-enumeration.
            session_id = request.cookies.get("cart_session")
            contact = await self._signed_in_contact()
            owns_by_session = bool(
                session_id and order.ecommerce_session_id and order.ecommerce_session_id == session_id
            )
            owns_by_contact = bool(
                contact is not None and order.contact is not None and order.contact.id == contact.id
            )
            if order.origin != "Ecommerce" or not (owns_by_session or owns_by_contact):
                raise HTTPException(status_code=404, detail="Order not found")

            mock_page = self._create_dynamic_page(
                website=website,
                name="Order Confirmed",
                # Per-order confirmation page — never index it.
                seo_noindex=True,
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            currency_symbol = await self._get_currency_symbol(website)

            tax_breakdown = await self._cart_tax_breakdown(order)

            # An order's amounts are denominated in the ORDER's own currency (resolved from
            # the customer's pricelist at cart creation), which is not necessarily the
            # storefront default — and `|money` takes both the symbol and the decimal
            # precision from whatever currency it is handed. Falling back to the site's
            # currency would print a settled order's totals with the wrong symbol and the
            # wrong rounding.
            render_context.update(
                {
                    "order": order,
                    "website": website,
                    "currency_symbol": currency_symbol,
                    "currency": currency_display_dict(order.currency)
                    if order.currency
                    else await self._get_currency(website),
                    "tax_breakdown": tax_breakdown,
                    "line_images": await line_thumbnails(order.lines),
                }
            )

            template = checkout_jinja_env.get_template("checkout_thankyou.jinja")
            thankyou_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [thankyou_content], render_context)
            return await self._build_response(request, html_content, request_context)
