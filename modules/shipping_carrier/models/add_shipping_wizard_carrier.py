# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import format_monetary


class AddShippingWizardCarrier(Model):
    """Quote the carrier while the Add Shipping dialog is open.

    The base wizard prices a method through `compute_shipping_price`, which a live
    carrier method deliberately answers 0.0 for — the real quote needs addresses and
    parcel weights only the order can supply. That left the dialog showing a £0.00
    shipping cost and the first sight of a real price arriving as a line on the order
    *after* Apply, with no way to look before committing. So the quote runs here, on
    selection, and the dialog reports the price, the service the carrier actually
    quoted, and its transit time.

    A carrier that refuses is reported in the dialog rather than raised: this is a
    preview, and a quote failing is exactly what the user opened it to find out.
    Apply still raises, because at that point the failure blocks the thing they asked
    for.
    """

    __inherit__ = "AddShippingWizard"

    carrier_quote = Char(
        max_length=255,
        store=False,
        readonly=True,
        description="Carrier Quote",
        hint="What the carrier quoted for this shipment — the service it picked, or why it could not quote.",
    )

    @Model.ui_effect("shipping_method")
    async def on_shipping_method_change(self):
        await super().on_shipping_method_change()

        self.carrier_quote = ""
        if not self.shipping_method:
            return
        await self.fetch_related("shipping_method", "order", "order__currency")
        if self.shipping_method.delivery_type != "Live Carrier Rate" or not self.order:
            return

        try:
            price, _service_code, service_name = await self.order._resolve_live_rate(
                self.shipping_method
            )
        except UserError as exc:
            self.shipping_price = 0.0
            self.carrier_quote = str(exc)
            return

        # The free-over threshold is applied at Apply time, so say what the carrier
        # charges AND what the customer will be charged when those differ — a dialog
        # showing 0.00 with no explanation reads as a broken quote.
        self.shipping_price = price
        quoted = service_name or t("the cheapest service")
        if await self.order.shipping_is_free(self.shipping_method):
            self.shipping_price = 0.0
            self.carrier_quote = t(
                "{service} — {price} from the carrier, free for this order.",
                service=quoted,
                price=format_monetary(price, self.order.currency, locale=await ambient_number_locale()),
            )
        else:
            self.carrier_quote = t("Quoted by the carrier for {service}.", service=quoted)
