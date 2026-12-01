# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from datetime import datetime


# Royal Mail spans two APIs for what a carrier integration needs:
#   • Click & Drop API  — create orders + labels + cancel (Bearer token).
#   • Tracking API v2    — live tracking events (IBM-gateway client id/secret headers).
# Royal Mail exposes no live rate-quote endpoint and no address-validation endpoint on
# either, so rating uses a published weight-band estimate and address validation is off.
ROYAL_MAIL_CND_BASE = "https://api.parcel.royalmail.com/api/v1"
ROYAL_MAIL_TRACKING_BASE = "https://api.royalmail.net"

# Royal Mail service codes (Click & Drop `postageDetails.serviceCode` / offering).
ROYAL_MAIL_SERVICES = [
    {"code": "TPN", "name": "Royal Mail Tracked 24"},
    {"code": "TPS", "name": "Royal Mail Tracked 48"},
    {"code": "SD1", "name": "Special Delivery Guaranteed by 1pm"},
    {"code": "SD9", "name": "Special Delivery Guaranteed by 9am"},
    {"code": "OLA", "name": "International Tracked & Signed"},
]

# Royal Mail exposes no live rate-quote endpoint; prices are per-account contract rates
# confirmed when the order is created. These published retail weight bands (GBP) give a
# checkout estimate. Bands are (max_kg, price); the last entry is the catch-all.
_RM_PRICE_BANDS = {
    "TPS": [(2, 3.29), (5, 5.29), (10, 8.95), (999, 12.85)],
    "TPN": [(2, 4.19), (5, 6.55), (10, 10.75), (999, 15.05)],
    "SD1": [(2, 8.15), (10, 12.60), (999, 20.40)],
    "SD9": [(2, 9.35), (10, 15.10), (999, 24.00)],
    "OLA": [(2, 11.65), (5, 18.90), (999, 32.50)],
}


class RoyalMailIntegration(Model):
    """Royal Mail provider. Create/label/cancel go through the Click & Drop API
    (Bearer token); tracking goes through the Tracking API v2 (IBM headers).
    Extends Integration with the carrier hooks, guarding with `_is_royal_mail` and
    delegating to `super()` for other providers. Royal Mail offers no live rate
    quote or address validation, so those stay estimate-only / off."""

    __inherit__ = "Integration"

    # Click & Drop API key (Bearer) — required for create/label/cancel.
    royalmail_api_key = Encrypted(description="Click & Drop API Key", company_scoped=True,
                                  hint="Bearer token from Click & Drop → Settings → Integrations")
    # Tracking API v2 (IBM gateway) — optional; only needed for live tracking status.
    royalmail_client_id = Char(max_length=128, description="Tracking Client ID", company_scoped=True,
                               hint="Royal Mail Tracking API v2 client id (optional — for live tracking)")
    royalmail_client_secret = Encrypted(description="Tracking Client Secret", company_scoped=True,
                                        hint="Royal Mail Tracking API v2 client secret (optional)")

    async def _is_royal_mail(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "shipping_royal_mail"

    async def _cnd_base(self) -> str:
        # Royal Mail has no separate sandbox host, so both sides of the override are the
        # live base — a stub replaces it, nothing else does.
        return await self.api_base_url(ROYAL_MAIL_CND_BASE, ROYAL_MAIL_CND_BASE)

    async def _tracking_base(self) -> str:
        # The two APIs live on different hosts but different path spaces, so one stub can
        # stand in for both.
        return await self.api_base_url(ROYAL_MAIL_TRACKING_BASE, ROYAL_MAIL_TRACKING_BASE)

    async def _cnd_request(self, method, path, **kwargs):
        """Click & Drop API call (Bearer auth)."""
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.royalmail_api_key or ''}"
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("Accept", "application/json")
        # `carrier_request` (shipping_carrier) turns a Royal Mail refusal into a message
        # the user can act on instead of an unhandled httpx traceback.
        return await self.carrier_request(method, f"{(await self._cnd_base())}{path}", headers=headers, **kwargs)

    async def _tracking_request(self, method, path, **kwargs):
        """Tracking API v2 call (IBM-gateway client id/secret headers)."""
        headers = kwargs.pop("headers", {})
        headers["X-IBM-Client-Id"] = self.royalmail_client_id or ""
        headers["X-IBM-Client-Secret"] = self.royalmail_client_secret or ""
        headers.setdefault("Accept", "application/json")
        return await self.carrier_request(method, f"{(await self._tracking_base())}{path}", headers=headers, **kwargs)

    # ------------------------------------------------------------------ lifecycle
    async def enable_integration(self):
        if await self._is_royal_mail():
            if not self.royalmail_api_key:
                raise UserError(t("Enter your Royal Mail Click & Drop API key before enabling."))
        await super().enable_integration()

    # ------------------------------------------------------------------ capabilities
    async def supports_shipping(self) -> bool:
        if not await self._is_royal_mail():
            return await super().supports_shipping()
        return True

    async def carrier_services(self) -> list:
        if not await self._is_royal_mail():
            return await super().carrier_services()
        return list(ROYAL_MAIL_SERVICES)

    async def supports_address_validation(self) -> bool:
        if not await self._is_royal_mail():
            return await super().supports_address_validation()
        return False  # Royal Mail has no address-validation endpoint on these APIs.

    # ------------------------------------------------------------------ helpers
    def _total_weight(self, packages: list) -> float:
        return sum((p.get("weight", 0.0) or 0.0) for p in packages) or 1.0

    @staticmethod
    def _rm_package_format(weight_grams: int) -> str:
        """Click & Drop's `packageFormatIdentifier` — a small parcel tops out at 2 kg, a
        medium one at 20 kg. Sending `smallParcel` for everything was refused for any
        parcel over 2 kg."""
        if weight_grams <= 2000:
            return "smallParcel"
        if weight_grams <= 20000:
            return "mediumParcel"
        return "parcel"

    @staticmethod
    def _rm_error_texts(errors) -> list:
        """A failed order's errors are `{errorCode, errorMessage, fields}` (swagger v1); a
        label error or a delete error is `{code, message}`. Read both."""
        texts = []
        for e in errors or []:
            if isinstance(e, dict):
                text = e.get("errorMessage") or e.get("message") or e.get("errorCode") or e.get("code")
                if text:
                    texts.append(str(text))
        return texts

    def _estimate_price(self, service_code: str, weight: float) -> float:
        for max_kg, price in _RM_PRICE_BANDS.get(service_code, []):
            if weight <= max_kg:
                return price
        return 0.0

    # ------------------------------------------------------------------ hooks
    async def get_rates(self, shipment: dict) -> list:
        if not await self._is_royal_mail():
            return await super().get_rates(shipment)
        weight = self._total_weight(shipment.get("packages", []))
        rates = []
        for svc in ROYAL_MAIL_SERVICES:
            if svc["code"] not in _RM_PRICE_BANDS:
                continue
            rates.append(
                {
                    "service": svc["code"],
                    "service_name": svc["name"],
                    "price": self._estimate_price(svc["code"], weight),
                    "currency": "GBP",
                    "transit_days": 1 if svc["code"] in ("TPN", "SD1", "SD9") else 2,
                }
            )
        return rates

    async def create_label(self, shipment: dict, service: str) -> dict:
        if not await self._is_royal_mail():
            return await super().create_label(shipment, service)
        service_code = service or ROYAL_MAIL_SERVICES[1]["code"]
        ship_to = shipment.get("ship_to", {})
        weight_grams = max(1, min(int(self._total_weight(shipment.get("packages", [])) * 1000), 30000))
        value = round(shipment.get("total_value", 0.0) or 0.0, 2)
        order = {
            "orderReference": (shipment.get("reference", "") or "")[:40],
            "recipient": {
                "address": {
                    "fullName": (ship_to.get("name", "") or "N/A")[:210],
                    "addressLine1": (ship_to.get("street", "") or "N/A")[:100],
                    "addressLine2": (ship_to.get("street2", "") or "")[:100],
                    "city": (ship_to.get("city", "") or "")[:100],
                    "postcode": (ship_to.get("zip", "") or "")[:20],
                    "countryCode": (ship_to.get("country_code", "") or "GB")[:3],
                },
                "phoneNumber": (ship_to.get("phone", "") or "")[:25],
                "emailAddress": (ship_to.get("email", "") or "")[:254],
            },
            "packages": [{"weightInGrams": weight_grams,
                          "packageFormatIdentifier": self._rm_package_format(weight_grams)}],
            "postageDetails": {"serviceCode": service_code[:10]},
            "orderDate": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "subtotal": value,
            "shippingCostCharged": 0.0,
            "total": value,
            "label": {"includeLabelInResponse": True},
        }
        data = await self._cnd_request("POST", "/orders", json={"items": [order]})
        created = data.get("createdOrders", []) or []
        if not created:
            failed = data.get("failedOrders", []) or []
            texts = self._rm_error_texts((failed[0].get("errors") or []) if failed else [])
            msg = summarize_list(texts, separator="; ") or t("no order was created")
            raise UserError(t("Royal Mail did not create the order: {error}", error=msg))
        first = created[0]
        order_id = first.get("orderIdentifier")
        if not first.get("label"):
            # The order exists but has no label — Click & Drop generates labels through the
            # API for Online Business Account customers only, and reports why on
            # `labelErrors`. Remove the order rather than leave an unlabelled one behind
            # that a retry would duplicate.
            reason = summarize_list(self._rm_error_texts(first.get("labelErrors")), separator="; ")
            if order_id is not None:
                try:
                    await self._cnd_request("DELETE", f"/orders/{order_id}")
                except UserError:
                    pass  # the refusal below is the message that matters
            raise UserError(t(
                "Royal Mail created no label for this order: {reason}",
                reason=reason or t("label generation through the API needs a Royal Mail Online Business Account."),
            ))
        return {
            "tracking_number": first.get("trackingNumber", "") or "",
            "label_data": first.get("label", "") or "",
            "label_format": "PDF",
            "cost": 0.0,  # Click & Drop does not return the postage charge on create.
            "currency": "GBP",
            "carrier_shipment_id": str(order_id) if order_id is not None else "",
            "tracking_url": f"https://www.royalmail.com/track-your-item#/tracking-results/{first.get('trackingNumber', '')}"
            if first.get("trackingNumber")
            else "",
        }

    async def track_shipment(self, tracking_number: str) -> dict:
        if not await self._is_royal_mail():
            return await super().track_shipment(tracking_number)
        if not (self.royalmail_client_id and self.royalmail_client_secret):
            return {"status": t("Tracking not configured"), "checkpoints": [], "estimated_delivery": None}
        data = await self._tracking_request("GET", f"/mailpieces/v2/{tracking_number}/events")
        pieces = data.get("mailPieces", {}) or {}
        summary = pieces.get("summary", {}) or {}
        events = pieces.get("events", []) or []
        checkpoints = [
            {
                "timestamp": ev.get("eventDateTime"),
                "description": ev.get("eventName"),
                "location": ev.get("locationName"),
            }
            for ev in events
        ]
        # `estimatedDelivery` is a sibling of `summary` on the mail piece, not a field
        # inside it, and it is an object carrying a date and a delivery window — read as
        # a summary field it was always absent, so nothing ever showed an ETA.
        estimated = pieces.get("estimatedDelivery", {}) or {}
        return {
            "status": summary.get("summaryLine") or summary.get("statusDescription") or "Unknown",
            "checkpoints": checkpoints,
            "estimated_delivery": estimated.get("date") or estimated.get("startOfEstimatedWindow"),
        }

    async def cancel_shipment(self, carrier_shipment_id: str) -> dict:
        if not await self._is_royal_mail():
            return await super().cancel_shipment(carrier_shipment_id)
        try:
            data = await self._cnd_request("DELETE", f"/orders/{carrier_shipment_id}")
            deleted = data.get("deletedOrders", []) or []
            if deleted:
                return {"success": True, "message": t("Royal Mail order cancelled (label voided).")}
            # Same shape as a failed create: `{orderIdentifier, code, message}`.
            texts = self._rm_error_texts(data.get("errors"))
            return {
                "success": False,
                "message": summarize_list(texts, separator="; ")
                or t("Royal Mail has no record of that order."),
            }
        except UserError as e:
            # cancel_shipment reports its outcome; the caller decides whether to raise.
            return {"success": False, "message": str(e)}
