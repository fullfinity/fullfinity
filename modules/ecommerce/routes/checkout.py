"""
Checkout routes - Cart page, checkout page, order confirmation.

The cart IS a SaleOrder quote. Checkout assigns the real customer contact,
then initiates payment via the existing SaleOrder.action_pay_online() flow.
"""

import json
import os
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse
from jinja2 import Environment, FileSystemLoader, FileSystemBytecodeCache

from fullfinity.engine.base import env_ctx, elevate, get_model
from fullfinity.engine.controller import Controller, route


_current_dir = os.path.dirname(os.path.abspath(__file__))
_template_dir = os.path.join(_current_dir, "..", "templates")
checkout_jinja_env = Environment(
    loader=FileSystemLoader(_template_dir),
    bytecode_cache=FileSystemBytecodeCache(),
)


class EcommerceCheckoutController(Controller):
    """Checkout flow: cart page, checkout page, order confirmation."""

    __inherit__ = "web"

    @route("/shop/cart", methods=["GET"], auth="public")
    async def cart_page(self, request: Request):
        """Render cart page."""
        self._current_request = request

        path = "shop/cart"
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result

        with elevate():
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            # Get cart
            session_id = request.cookies.get("cart_session")
            contact = None
            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None

            cart = await SaleOrder.get_or_create_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )
            await cart.fetch_related("lines", "lines__product_variant")

            mock_page = self._create_mock_page(
                website=website,
                name="Shopping Cart",
                meta_title=f"Cart | {website.name}",
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            currency_symbol = await self._get_currency_symbol(website)

            render_context.update(
                {
                    "cart": cart,
                    "website": website,
                    "currency_symbol": currency_symbol,
                }
            )

            template = checkout_jinja_env.get_template("cart_page.jinja")
            cart_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [cart_content], render_context)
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
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")
            ShippingMethod = get_model("ShippingMethod")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            session_id = request.cookies.get("cart_session")
            contact = None
            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None

            cart = await SaleOrder.get_or_create_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )
            await cart.fetch_related("lines", "lines__product_variant")

            if not cart.lines:
                # Redirect to empty cart page
                from fastapi.responses import RedirectResponse

                return RedirectResponse(url="/shop/cart", status_code=302)

            # Fetch shipping methods
            shipping_methods = await ShippingMethod.filter(active=True).order_by("sequence ASC").all()

            # Check if user is authenticated
            is_authenticated = bool(contact)

            # Fetch saved addresses for authenticated users
            saved_addresses = []
            contact_phone = ""
            if contact:
                contact_phone = contact.phone or ""
                Contact = get_model("Contact")
                child_addresses = await Contact.filter(
                    parent=contact.id,
                    type__in=["Delivery Address", "Invoice Address"],
                ).all()
                for child in child_addresses:
                    country_name = ""
                    state_name = ""
                    if child.country:
                        await child.fetch_related("country")
                        country_name = child.country.name if child.country else ""
                    if child.state:
                        await child.fetch_related("state")
                        state_name = child.state.name if child.state else ""
                    saved_addresses.append(
                        {
                            "id": child.id,
                            "type": child.type or "",
                            "name": child.name or "",
                            "street": child.street or "",
                            "street2": child.street2 or "",
                            "city": child.city or "",
                            "state": state_name,
                            "zip": child.zip or "",
                            "country": country_name,
                            "phone": child.phone or "",
                        }
                    )

            mock_page = self._create_mock_page(
                website=website,
                name="Checkout",
                meta_title=f"Checkout | {website.name}",
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            currency_symbol = await self._get_currency_symbol(website)

            render_context.update(
                {
                    "cart": cart,
                    "website": website,
                    "shipping_methods": shipping_methods,
                    "is_authenticated": is_authenticated,
                    "guest_checkout": website.guest_checkout,
                    "contact": contact,
                    "currency_symbol": currency_symbol,
                    "saved_addresses_json": json.dumps(saved_addresses),
                    "contact_phone": contact_phone,
                }
            )

            template = checkout_jinja_env.get_template("checkout_page.jinja")
            checkout_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [checkout_content], render_context)
            return await self._build_response(request, html_content, request_context)

    async def _build_address_contact(self, parent_contact, addr_data, addr_type):
        """Create a child Contact record for a delivery or invoice address."""
        Contact = get_model("Contact")

        vals = {
            "parent": parent_contact.id,
            "type": addr_type,
            "entity_type": "Person",
            "name": addr_data.get("name") or parent_contact.name,
            "street": addr_data.get("street") or "",
            "street2": addr_data.get("street2") or "",
            "city": addr_data.get("city") or "",
            "zip": addr_data.get("zip") or "",
            "phone": addr_data.get("phone") or "",
        }

        # Try to resolve Country by name or ISO code
        country_raw = (addr_data.get("country") or "").strip()
        if country_raw:
            Country = get_model("Country")
            country = await Country.filter(name__ilike=country_raw).first()
            if not country:
                country = await Country.filter(code__ilike=country_raw).first()
            if country:
                vals["country"] = country.id

                # Try to resolve State within that country
                state_raw = (addr_data.get("state") or "").strip()
                if state_raw:
                    CountryState = get_model("CountryState")
                    state = await CountryState.filter(name__ilike=state_raw, country=country.id).first()
                    if not state:
                        state = await CountryState.filter(code__ilike=state_raw, country=country.id).first()
                    if state:
                        vals["state"] = state.id

        result = await Contact.create(**vals)
        return result[0]

    @route("/shop/checkout/confirm", methods=["POST"], auth="public")
    async def checkout_confirm(self, request: Request):
        """Process checkout: assign contact + addresses, initiate payment."""
        body = await request.json()

        with elevate():
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")
            Contact = get_model("Contact")

            website = await self._get_website_for_request(request)
            session_id = request.cookies.get("cart_session")

            # Get current user contact
            contact = None
            user = env.user
            if user:
                await user.fetch_related("contact")
            contact = user.contact if user else None

            cart = await SaleOrder.get_or_create_cart(
                session_id=session_id,
                contact=contact,
                website=website,
            )
            await cart.fetch_related("lines")

            if not cart.lines:
                return JSONResponse(
                    content={"error": "Cart is empty"},
                    status_code=400,
                )

            # For guest checkout, find or create the real contact
            if not contact:
                email = (body.get("email") or "").strip()
                name = (body.get("name") or "").strip()
                phone = (body.get("phone") or "").strip()

                if not email:
                    return JSONResponse(
                        content={"error": "Email is required"},
                        status_code=400,
                    )

                contact = await Contact.filter(email=email).first()
                if not contact:
                    contact = await Contact.create(
                        name=name or email,
                        email=email,
                        phone=phone,
                        entity_type="Person",
                    )
                    contact = contact[0]
                elif phone and not contact.phone:
                    await contact.update(phone=phone)

            # --- Resolve shipping (delivery) address ---
            # save_shipping=True → type="Delivery Address" (appears in saved addresses)
            # save_shipping=False → type="Other Address" (M2O satisfied, not listed next time)
            # Guests always use "Delivery Address" since they have no address book.
            save_shipping = body.get("save_shipping", True) or not contact
            shipping_type = "Delivery Address" if save_shipping else "Other Address"

            delivery_address_id = None
            existing_shipping_id = body.get("shipping_address_id")
            if existing_shipping_id:
                delivery_address_id = existing_shipping_id
            elif body.get("shipping"):
                addr = await self._build_address_contact(contact, body["shipping"], shipping_type)
                delivery_address_id = addr.id

            if not delivery_address_id:
                return JSONResponse(
                    content={"error": "Shipping address is required"},
                    status_code=400,
                )

            # --- Resolve billing (invoice) address ---
            save_billing = body.get("save_billing", True) or not contact
            billing_type = "Invoice Address" if save_billing else "Other Address"

            billing_address_id = None
            if body.get("billing_same_as_shipping", True):
                billing_address_id = delivery_address_id
            else:
                existing_billing_id = body.get("billing_address_id")
                if existing_billing_id:
                    billing_address_id = existing_billing_id
                elif body.get("billing"):
                    addr = await self._build_address_contact(contact, body["billing"], billing_type)
                    billing_address_id = addr.id

            await cart.set_checkout_contact(
                contact,
                shipping_address=delivery_address_id,
                billing_address=billing_address_id,
            )

            # Apply shipping method if selected
            shipping_method_id = body.get("shipping_method_id")
            if shipping_method_id:
                ShippingMethod = get_model("ShippingMethod")
                method = await ShippingMethod.filter(id=int(shipping_method_id), active=True).first()
                if method:
                    await method.fetch_related("product")
                    shipping_price = await method.get_shipping_price(cart)

                    # Remove existing shipping line(s)
                    SaleOrderLine = get_model("SaleOrderLine")
                    for line in cart.lines or []:
                        if line.is_shipping_line:
                            await line.delete()

                    # Get product variant for the line
                    product_variant = None
                    if method.product:
                        await method.product.fetch_related("variants")
                        variants = method.product.variants or []
                        if variants:
                            product_variant = variants[0]

                    # Create shipping line
                    await SaleOrderLine.create(
                        order=cart.id,
                        display_type="Product",
                        is_shipping_line=True,
                        product_variant=product_variant.id if product_variant else None,
                        description=method.name,
                        quantity=1.0,
                        unit_price=shipping_price,
                        discount=0.0,
                        sequence=9999,
                    )

                    await cart.update(shipping_method=method.id)

                    # Refresh cart to include new line in total
                    cart = await SaleOrder.filter(id=cart.id).prefetch_related("lines").first()

            # Store guest email for abandoned cart recovery
            if body.get("email"):
                await cart.update(guest_email=body["email"])

            # Initiate payment via existing SaleOrder flow
            try:
                result = await cart.action_pay_online(amount=cart.total)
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
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")

            website = await self._get_website_for_request(request)
            if not website:
                raise HTTPException(status_code=404, detail="Website not found")

            order = (
                await SaleOrder.filter(id=order_id)
                .prefetch_related("lines", "lines__product_variant", "contact")
                .first()
            )

            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            mock_page = self._create_mock_page(
                website=website,
                name="Order Confirmed",
                meta_title=f"Order Confirmed | {website.name}",
            )

            request_context = await self._get_request_context(request, path)
            render_context = await self._build_render_context(mock_page, [], request_context)

            currency_symbol = await self._get_currency_symbol(website)

            render_context.update(
                {
                    "order": order,
                    "website": website,
                    "currency_symbol": currency_symbol,
                }
            )

            template = checkout_jinja_env.get_template("checkout_thankyou.jinja")
            thankyou_content = template.render(**render_context)

            html_content = await self._render_page(mock_page, [thankyou_content], render_context)
            return await self._build_response(request, html_content, request_context)
