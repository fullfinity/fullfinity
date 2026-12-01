# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._shipment_helpers import build_shipment_from_transfer, carrier_amount_in

# A carrier's document format -> (MIME type, file extension).
_DOCUMENT_TYPES = {
    "PDF": ("application/pdf", "pdf"), "GIF": ("image/gif", "gif"), "PNG": ("image/png", "png"),
    "ZPL": ("text/plain", "zpl"), "EPL": ("text/plain", "epl"), "SPL": ("text/plain", "spl"),
}


class TransferCarrier(Model):
    """Carrier fulfilment on outbound transfers.

    Buy a shipping label from the linked carrier integration (storing the
    tracking number, label PDF and cost), track the shipment live, and void the
    label before dispatch. The Transfer *is* the delivery record, so tracking
    lives here and surfaces wherever the order's deliveries are shown.
    """

    __inherit__ = "Transfer"

    shipping_integration = ManyToOne(
        "Integration",
        related_name="transfers",
        description="Carrier",
        on_delete="SET NULL",
        hint="Carrier integration used to ship this delivery (defaulted from the sales order).",
        # Integrations also cover payment, messaging, banking and email — only a carrier
        # can book a collection.
        filter="Q(provides__code='shipping')",
    )
    carrier_service = ManyToOne(
        "CarrierService",
        related_name="transfers",
        on_delete="SET NULL",
        description="Carrier Service",
        hint="Service level to ship by (blank = the cheapest the carrier quotes).",
        filter="Q(integration=shipping_integration) & Q(active=True)",
    )
    # The booked shipment itself: one label, one tracking number, one charge, belonging to
    # the delivery it was bought for. `clone=False` on all of it — a duplicate has booked
    # nothing, and a copy carrying the original's tracking number would let two deliveries
    # be voided or tracked as one, against a label only one of them holds. The carrier and
    # service above ARE copied: those are the choice of how to ship, which is what a user
    # duplicating a delivery is repeating.
    tracking_number = Char(max_length=128, description="Tracking Number", index=True, clone=False)
    tracking_url = Char(url=True, max_length=500, description="Tracking URL", clone=False)
    carrier_shipment_id = Char(
        max_length=128,
        description="Carrier Shipment ID",
        hint="The carrier's own shipment identifier, used to void the label.",
        clone=False,
    )
    shipping_label = File(description="Shipping Label", clone=False)
    # In the delivery's COMPANY currency: the carrier's charge is converted from whatever
    # currency the carrier billed it in.
    shipping_cost = Monetary(
        default=0.0, description="Shipping Cost", clone=False, currency_field="company__currency"
    )

    async def _resolve_shipping_integration(self):
        """The carrier for this delivery: the one stamped on it, else the first
        enabled shipping integration.

        Callers run this, and the carrier call that follows, elevated. The integration is the
        company's configured connection — warehouse staff ship through it without being able
        to read it (its credentials included), and reading it as them refused every label."""
        await self.fetch_related("shipping_integration")
        if self.shipping_integration:
            return self.shipping_integration
        Integration = get_model("Integration")
        integration = await Integration.shipping_integration_for()
        if not integration:
            raise UserError(t("No enabled carrier integration is available for this delivery."))
        return integration

    async def _post_shipping_label(self, files, summary):
        """File the label — and any customs papers that came with it — in the delivery's
        history, quietly.

        A label that only exists as the browser download it arrived in is gone the moment
        someone closes the tab, and the warehouse prints it from a different machine than
        the one that booked the shipment. So it is kept on the record. A cross-border
        shipment's commercial invoice travels with the parcel, so it is filed beside it.

        As a **Note**, and deliberately without notifying the record's followers: printing
        a label is routine warehouse work, and a picking's followers include whoever it is
        assigned to plus the counterparty — nobody wants an inbox row, a websocket push
        and a web push each because a label was printed. It belongs in the record's
        history, which is what a Note with no recipients is.

        `files` is ``[(base64 data, filename), ...]``.
        """
        env = env_ctx.get()
        author = env.user.contact if env.user else None
        Attachment = get_model("Attachment")
        attachment_ids = [
            await Attachment.create_from_file(data, filename, model="Transfer", record=self.id)
            for data, filename in files
        ]
        await get_model("Message").create_message(
            body=summary,
            subject=t("Shipping label"),
            author=author,
            message_type="Note",
            model="Transfer",
            document=self.id,
            contacts=[],
            attachments=[["link", attachment_id] for attachment_id in attachment_ids],
        )

    async def action_buy_shipping_label(self):
        """Book the shipment with the carrier: store tracking + cost, and hand over the label."""
        if self.tracking_number:
            raise UserError(
                t("This delivery already has a label. Void it before generating another.")
            )
        shipment = await build_shipment_from_transfer(self)
        await self.fetch_related("carrier_service")
        # Blank means "let the carrier's default service apply" — the provider picks
        # its first service rather than failing the label.
        service_code = self.carrier_service.code if self.carrier_service else ""
        with elevate():  # the company's carrier connection — see _resolve_shipping_integration
            integration = await self._resolve_shipping_integration()
            result = await integration.create_label(shipment, service_code)

        label_value = None
        mime = filename = None
        label_data = result.get("label_data")
        if label_data:
            # Carriers return labels in different formats: PDF (DHL/FedEx/Royal Mail),
            # raster GIF/PNG (UPS), or thermal ZPL/EPL/SPL. Store each with the right
            # MIME so the download opens correctly.
            fmt = (result.get("label_format") or "PDF").upper()
            mime, ext = _DOCUMENT_TYPES.get(fmt, ("application/octet-stream", "bin"))
            filename = f"label_{self.name or self.id}.{ext}"
            label_value = f"{filename};data:{mime};base64,{label_data}"

        # Customs papers (a commercial invoice) the carrier produced for a cross-border
        # shipment: `[{"name", "data", "format"}]`. They must be printed and travel with
        # the parcel, so they are filed with the label rather than dropped.
        documents = [
            (doc["data"], f"{doc.get('name') or 'document'}_{self.name or self.id}."
                          f"{_DOCUMENT_TYPES.get((doc.get('format') or 'PDF').upper(), ('', 'bin'))[1]}")
            for doc in (result.get("documents") or []) if doc.get("data")
        ]

        tracking_number = result.get("tracking_number") or ""
        await self.fetch_related("company", "company__currency")
        cost = await carrier_amount_in(
            result.get("cost") or 0.0, result.get("currency"),
            self.company.currency if self.company else None, self.company_id,
        )
        await self.update(
            shipping_integration=integration.id,
            tracking_number=tracking_number,
            tracking_url=result.get("tracking_url") or "",
            carrier_shipment_id=result.get("carrier_shipment_id") or "",
            shipping_cost=cost,
            shipping_label=label_value,
        )

        message = (
            t("Tracking number {number}.", number=tracking_number)
            if tracking_number
            else t("The carrier booked the shipment.")
        )
        files = ([(label_data, filename)] if label_data else []) + documents
        if files:
            await self._post_shipping_label(files, message)
        # Hand over the label rather than filing it: the label IS the point of the action,
        # and something that has to be found in a tab afterwards reads as not having been
        # produced at all. It stays on the record (Shipping tab) for re-printing.
        if label_data:
            return {
                "type": "file_download",
                "content": label_data,
                "filename": filename,
                "mimetype": mime,
                "title": t("Label Ready"),
                "message": message,
                "reload": True,   # the tracking number and cost just changed on screen
            }
        return {
            "type": "notify",
            "title": t("Shipment Booked"),
            "message": message,
            "color": "green",
        }

    async def action_track_shipment(self):
        """Fetch live tracking status from the carrier."""
        if not self.tracking_number:
            raise UserError(t("No tracking number yet — buy a label first."))
        with elevate():
            integration = await self._resolve_shipping_integration()
            result = await integration.track_shipment(self.tracking_number)
        status = result.get("status") or t("Unknown")
        eta = result.get("estimated_delivery")
        msg = (
            t("Status: {status}. Estimated delivery: {eta}.", status=status, eta=eta)
            if eta else t("Status: {status}.", status=status)
        )
        return {
            "type": "notify",
            "title": t("Shipment Tracking"),
            "message": msg,
            "color": "blue",
            # A live status lookup — the carrier's answer goes to the toast, not to the
            # record — so there is nothing new to refetch, and refetching would discard
            # any edit in progress on the transfer.
            "reload": False,
        }

    async def action_void_label(self):
        """Cancel the shipment with the carrier and clear the label/tracking."""
        if not (self.carrier_shipment_id or self.tracking_number):
            raise UserError(t("Nothing to void — no label has been purchased."))
        with elevate():
            integration = await self._resolve_shipping_integration()
            result = await integration.cancel_shipment(self.carrier_shipment_id or self.tracking_number)
        if not result.get("success"):
            raise UserError(result.get("message") or t("The carrier could not void this shipment."))
        await self.update(
            tracking_number="",
            tracking_url="",
            carrier_shipment_id="",
            shipping_cost=0.0,
            shipping_label=None,
        )
        return {
            "type": "notify",
            "title": t("Label Voided"),
            "message": result.get("message") or t("Shipment cancelled with the carrier."),
            "color": "green",
        }
