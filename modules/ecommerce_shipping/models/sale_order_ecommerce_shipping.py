# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderEcommerceShipping(Model):
    """Bridge: expose shipping methods in the online store checkout.

    Active only when both ecommerce (via ecommerce_inventory) and the shipping
    catalog (via sale_shipping) are installed. Overrides the base-ecommerce
    shipping hooks to surface real methods and apply the chosen one, reusing the
    order-side `apply_shipping_method` logic from sale_shipping.
    """

    __inherit__ = "SaleOrder"

    async def ecom_shipping_options(self):
        """Active shipping methods this order is ELIGIBLE for, ordered by sequence, each with
        what it charges this order: `[(method, price)]`, the price in the order's currency
        (None when it cannot be known before the method is applied — a live carrier quote
        that failed).

        `countries` is a restriction the merchant already declares on the method and which
        checkout ignored completely: every active method was offered to every buyer, so a
        courier limited to two countries was presented to a shopper in a third and only
        failed later, if at all.

        A method with no countries is available everywhere — the field means "restricted to",
        not "delivers to". An order with no delivery address yet cannot be judged, so nothing
        is filtered out: hiding options from a shopper who has not told us where they are
        would look like the shop simply has fewer couriers.

        Display only from here on: an add-on that stamps a preview price (live carrier
        rates) overrides THIS. Which methods are eligible is `_ecom_eligible_methods`, the
        one answer `ecom_apply_shipping` also asks. The price is `shipping_price_for`, the
        one the order's shipping line is given — it used to be the method's `fixed_price`
        as written, so a method in another currency showed the wrong amount, and a
        weight- or total-banded one showed "Free".
        """
        return [
            (method, await self.shipping_price_for(method))
            for method in await self._ecom_eligible_methods()
        ]

    async def _ecom_eligible_methods(self):
        """The shipping methods this order may be given — the ONE eligibility answer,
        shared by what checkout offers and what it will apply."""
        ShippingMethod = get_model("ShippingMethod")
        methods = await ShippingMethod.filter(active=True).order_by("sequence ASC").all()

        country_id = await self._ecom_delivery_country_id()
        inputs = await self._shipping_pricing_inputs()

        eligible = []
        for method in methods:
            if await self._ecom_method_is_eligible(method, country_id, inputs):
                eligible.append(method)
        return eligible

    async def _ecom_method_is_eligible(self, method, country_id, inputs) -> bool:
        """Can this order actually be delivered by this method?

        Three restrictions the merchant already declares and checkout offered right past:

        `company` — a method belonging to one legal entity is not the other's to offer.
        Blank means shared, the same as everywhere else in the system.

        `countries` — "empty = all countries", so the field means restricted-to, not
        delivers-to. Only judged once the order has an address; a shopper who has not said
        where they are gets the full list rather than a silently shortened one.

        Rule COVERAGE — the one with teeth. A weight/total/quantity method prices from its
        rules, and `_get_price_from_rules` returns 0 when none of them contains the order's
        value (as does `compute_shipping_price` when a rule-based method has no rules at
        all). So a courier banded 0–10kg, offered on a 30kg order, did not fail loudly: it
        quoted FREE DELIVERY and the shop ate the carriage. A method that cannot price this
        order is not an option for it.
        """
        if method.company_id and self.company_id and method.company_id != self.company_id:
            return False

        if country_id is not None:
            await method.fetch_related("countries")
            allowed = method.countries or []
            if allowed and not any(c.id == country_id for c in allowed):
                return False

        # The same band lookup the price uses — one answer, so a method is offered exactly
        # when it can price this order (its money put in the method's currency first).
        if not await method.can_price(**inputs):
            return False

        return True

    async def _ecom_delivery_country_id(self):
        """Where this order ships to, or None while the buyer has not said."""
        await self.fetch_related("delivery_address")
        address = self.delivery_address
        if address is None:
            return None
        await address.fetch_related("country")
        return address.country.id if address.country else None

    async def ecom_apply_shipping(self, method_id):
        """Apply the chosen method to this cart. Returns the shipping price when applied,
        or None when the method is not one this cart is offered.

        The id arrives in a public request, so "an active method" is not enough: a method
        restricted to other countries, another company, or weight/total bands that do not
        cover this order (which prices at 0) would otherwise be accepted by naming its id.
        Only a method the eligibility check itself returns can be applied.
        """
        if isinstance(method_id, bool):
            return None
        try:
            wanted = int(method_id)
        except (TypeError, ValueError):
            return None
        for method in await self._ecom_eligible_methods():
            if method.id == wanted:
                return await self.apply_shipping_method(method)
        return None

    async def ecom_selected_shipping_id(self):
        """The method already applied to this cart — `apply_shipping_method` records it
        on the order, so checkout can show the buyer their own choice."""
        return self.shipping_method_id
