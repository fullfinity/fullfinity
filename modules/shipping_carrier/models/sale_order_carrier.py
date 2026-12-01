# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._shipment_helpers import (
    build_packages_from_sale_lines, build_sale_customs, carrier_amount_in, contact_to_address,
)


class SaleOrderCarrier(Model):
    """Live carrier rating on sales orders.

    Extends the sale_shipping bridge: when the chosen ShippingMethod is a
    "Live Carrier Rate" method, the price comes from the carrier's `get_rates`
    (which needs the ship-to/ship-from addresses and parcel weight this model
    can supply) instead of a static rule. Also propagates the carrier onto the
    outbound delivery so the warehouse can buy a label, and validates the
    delivery address against the carrier.
    """

    __inherit__ = "SaleOrder"

    async def _build_shipment(self) -> dict:
        """Assemble the provider-agnostic shipment dict for this order."""
        await self.fetch_related("lines", "delivery_address", "contact", "warehouse", "currency")
        ship_to = await contact_to_address(self.delivery_address or self.contact)
        ship_from = {}
        if self.warehouse:
            await self.warehouse.fetch_related("contact")
            ship_from = await contact_to_address(self.warehouse.contact)
        packages = await build_packages_from_sale_lines(self.lines)
        customs = await build_sale_customs(
            self, self.lines, ship_from.get("country_code", ""), ship_to.get("country_code", ""))
        return {
            "ship_from": ship_from,
            "ship_to": ship_to,
            "packages": packages,
            "total_value": self.total,
            "currency": self.currency.name if self.currency else "",
            "reference": self.name or "",
            "customs": customs,
        }

    async def _resolve_live_rate(self, method, shipment=None):
        """Return (price, service_code, service_name) for a live-rate method by
        quoting the carrier and picking the configured service (or the cheapest).

        The price is in the ORDER's currency, converted from whatever the carrier quoted
        in. The one answer to "what does this method cost on this order" — checkout's
        preview asks it too (passing a `shipment` it already built for several methods)."""
        await method.fetch_related("shipping_integration", "carrier_service")
        integration = method.shipping_integration
        if not integration:
            raise UserError(t("This shipping method has no carrier integration configured."))
        if shipment is None:
            shipment = await self._build_shipment()
        rates = await integration.get_rates(shipment)
        if not rates:
            raise UserError(t("The carrier returned no rates for this shipment."))
        chosen = None
        if method.carrier_service:
            code = method.carrier_service.code
            chosen = next((r for r in rates if r.get("service") == code), None)
            if not chosen:
                raise UserError(
                    t(
                        "{carrier} did not quote {service} for this shipment. "
                        "Pick another service on the shipping method, or clear it to take the cheapest quote.",
                        carrier=integration.name,
                        service=method.carrier_service.name,
                    )
                )
        if not chosen:
            # Cheapest in ONE currency: a carrier may quote services in different ones.
            converted = [
                (await carrier_amount_in(r.get("price", 0.0), r.get("currency"), self.currency, self.company_id), r)
                for r in rates
            ]
            price, chosen = min(converted, key=lambda pair: pair[0])
            return price, chosen.get("service"), chosen.get("service_name")
        price = await carrier_amount_in(
            chosen.get("price", 0.0), chosen.get("currency"), self.currency, self.company_id)
        return price, chosen.get("service"), chosen.get("service_name")

    async def apply_shipping_method(self, method):
        # Static delivery types keep the shared bridge behaviour.
        if method.delivery_type != "Live Carrier Rate":
            price = await super().apply_shipping_method(method)
        else:
            self.check_shipping_editable()
            price, service_code, service_name = await self._resolve_live_rate(method)

            # The free-over threshold is offered on every priced method, so it has to hold
            # for a live rate too: the carrier still ships (and still gets rated for the
            # service), the customer just isn't charged for it.
            if method.free_over > 0 and (self.total) >= method.free_over:
                price = 0.0

            label = f"{method.name} — {service_name}" if service_name else method.name
            await self._replace_shipping_line(method, price, label)

        # A confirmed order already has its deliveries: the method changing now must reach
        # the ones still to be shipped, or the warehouse books the label with the old carrier.
        if self.state == "Confirmed":
            await self._stamp_carrier_on_deliveries(method_changed=True)
        return price

    async def _create_deliveries(self):
        """After the base creates the delivery, stamp the carrier onto it so the
        warehouse can buy a label without re-selecting the carrier."""
        await super()._create_deliveries()
        await self._stamp_carrier_on_deliveries()

    async def _stamp_carrier_on_deliveries(self, method_changed=False):
        """Put this order's carrier on its outbound deliveries that have not shipped and have
        no label booked yet. A delivery that is done, cancelled or already labelled keeps
        what it has.

        With no live carrier on the order, a delivery is left as it is — the warehouse may
        have picked one by hand — unless the order's method has just CHANGED to one without
        a carrier, when the carrier the old method stamped is taken off: it is no longer
        how the customer was told the goods would travel."""
        await self.fetch_related("shipping_method")
        method = self.shipping_method
        integration_id = service_id = None
        if method and method.delivery_type == "Live Carrier Rate":
            await method.fetch_related("shipping_integration")
            if method.shipping_integration:
                integration_id = method.shipping_integration.id
                service_id = method.carrier_service_id
        if integration_id is None and not method_changed:
            return
        # The seller changes the ORDER; the carrier on its deliveries follows on the system's
        # authority — a sales user holds no read on the warehouse's transfers.
        Transfer = get_model("Transfer")
        with elevate():
            transfers = await Transfer.filter(
                origin=self.name,
                transfer_type__direction="Outbound",
                state__nin=["Done", "Cancelled"],
            ).all()
            for transfer in transfers:
                if transfer.tracking_number:
                    continue
                if (transfer.shipping_integration_id == integration_id
                        and transfer.carrier_service_id == service_id):
                    continue
                await transfer.update(shipping_integration=integration_id, carrier_service=service_id)

    async def action_validate_delivery_address(self):
        """Validate the delivery address against an enabled carrier that supports it."""
        Integration = get_model("Integration")
        integration = None
        for integ in await Integration.available_shipping_integrations():
            if await integ.supports_address_validation():
                integration = integ
                break
        if not integration:
            raise UserError(t("No enabled carrier supports address validation."))

        await self.fetch_related("delivery_address", "contact")
        address = await contact_to_address(self.delivery_address or self.contact)
        result = await integration.validate_address(address)
        if result.get("valid"):
            return {
                "type": "notify",
                "title": t("Address Valid"),
                "message": t("The delivery address was validated by the carrier."),
                "color": "green",
                # The check only reports — the address is not rewritten from the
                # carrier's answer. Refetching here would throw away the address the
                # user is in the middle of correcting, which is why they clicked.
                "reload": False,
            }
        # The carrier decides how many messages come back, so bound what reaches the toast.
        msgs = summarize_list(result.get("messages") or [], separator="; ") or t(
            "Address could not be validated."
        )
        return {
            "type": "notify",
            "title": t("Address Check"),
            "message": msgs,
            "color": "orange",
            # Same as the valid branch: reported, not stored.
            "reload": False,
        }
