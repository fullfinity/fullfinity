# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

import hashlib
import math


# FedEx REST APIs (Ship v1, Rate v1, Track v1, Address Validation v1). OAuth2
# client-credentials at /oauth/token for a bearer token, cached per company in the
# valstore until just before it expires.
#
# FedEx issues PRODUCTION keys per developer-portal project, and a project using the Ship
# API must pass FedEx's Shipping Label Certification before its production key prints
# live labels (Address Validation needs FedEx's basic certification). Each customer
# connects their own project, so that certification is theirs to complete — the Test
# mode of this integration is what they generate the sample labels with.
FEDEX_BASE_TEST = "https://apis-sandbox.fedex.com"
FEDEX_BASE_LIVE = "https://apis.fedex.com"

FEDEX_SERVICES = [
    {"code": "FEDEX_GROUND", "name": "FedEx Ground"},
    {"code": "FEDEX_2_DAY", "name": "FedEx 2Day"},
    {"code": "STANDARD_OVERNIGHT", "name": "FedEx Standard Overnight"},
    {"code": "PRIORITY_OVERNIGHT", "name": "FedEx Priority Overnight"},
    {"code": "INTERNATIONAL_ECONOMY", "name": "FedEx International Economy"},
    {"code": "INTERNATIONAL_PRIORITY", "name": "FedEx International Priority"},
]


class FedexIntegration(Model):
    """FedEx provider (REST API). Extends Integration with the carrier hooks,
    guarding with `_is_fedex` and delegating to `super()` for other providers."""

    __inherit__ = "Integration"

    fedex_client_id = Char(
        max_length=128, description="Client ID (API Key)", company_scoped=True,
        hint="The API key of your FedEx Developer Portal project. FedEx prints live labels "
             "for a production key only after the project passes FedEx's label certification, "
             "for which you submit sample labels made in Test mode.",
    )
    fedex_client_secret = Encrypted(description="Client Secret", company_scoped=True)
    fedex_account_number = Char(max_length=32, description="Account Number", company_scoped=True)

    async def _is_fedex(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "shipping_fedex"

    async def _fedex_base_url(self) -> str:
        return await self.api_base_url(FEDEX_BASE_TEST, FEDEX_BASE_LIVE)

    async def _fedex_access_token(self) -> str:
        """Client-credentials bearer token, cached per company until ~1 min before expiry.

        Keyed on the client id and the host as well as the company: a token minted for the
        old key (or the sandbox) must not keep being sent for an hour after the key or the
        mode is changed. The id is hashed — the cache key names no credential."""
        env = env_ctx.get()
        store = env.valstore("shipping_fedex")
        fingerprint = hashlib.sha256(
            f"{self.fedex_client_id or ''}|{(await self._fedex_base_url())}".encode()
        ).hexdigest()[:16]
        key = f"token:{env.company_id}:{fingerprint}"
        cached = await store.get(key)
        if cached:
            return cached
        token_data = await self.carrier_request(
            "POST",
            f"{(await self._fedex_base_url())}/oauth/token",
            timeout=30.0,
            data={
                "grant_type": "client_credentials",
                "client_id": self.fedex_client_id or "",
                "client_secret": self.fedex_client_secret or "",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        token = token_data.get("access_token", "")
        if not token:
            raise UserError(t("{carrier}: FedEx issued no access token. Check the client ID and secret.",
                              carrier=self.name))
        ttl = max(int(token_data.get("expires_in", 3600)) - 60, 60)
        await store.set(key, token, ttl=ttl)
        return token

    async def _fedex_request(self, method, path, **kwargs):
        token = await self._fedex_access_token()
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token}"
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("X-locale", "en_US")
        # `carrier_request` (shipping_carrier) turns a FedEx refusal into a message the
        # user can act on instead of an unhandled httpx traceback.
        return await self.carrier_request(method, f"{(await self._fedex_base_url())}{path}", headers=headers, **kwargs)

    # ------------------------------------------------------------------ lifecycle
    async def enable_integration(self):
        if await self._is_fedex():
            if not (self.fedex_client_id and self.fedex_client_secret):
                raise UserError(t("Enter your FedEx client ID and secret before enabling."))
            if not self.fedex_account_number:
                raise UserError(t("Enter your FedEx account number before enabling."))
        await super().enable_integration()

    # ------------------------------------------------------------------ capabilities
    async def supports_shipping(self) -> bool:
        if not await self._is_fedex():
            return await super().supports_shipping()
        return True

    async def carrier_services(self) -> list:
        if not await self._is_fedex():
            return await super().carrier_services()
        return list(FEDEX_SERVICES)

    async def supports_address_validation(self) -> bool:
        if not await self._is_fedex():
            return await super().supports_address_validation()
        return True

    # ------------------------------------------------------------------ payload builders
    def _fedex_address(self, addr: dict, is_residential=False) -> dict:
        # Up to three street lines of 35; an empty second line is omitted, not sent blank.
        lines = [x[:35] for x in (addr.get("street") or "", addr.get("street2") or "") if x]
        out = {
            "streetLines": lines,
            "city": (addr.get("city") or "")[:35],
            "postalCode": (addr.get("zip") or "")[:10],
            "countryCode": (addr.get("country_code") or "")[:2],
            "residential": is_residential,
        }
        if addr.get("state"):
            out["stateOrProvinceCode"] = addr["state"][:2]
        return {"address": out}

    def _fedex_packages(self, packages: list) -> list:
        """KG + CM (FedEx pairs the two systems; it accepts either for any origin). Weight
        to two decimals and whole-centimetre dimensions, both rounded UP — FedEx bills the
        declared size, so truncating 20.4 cm to 20 under-declares the box."""
        out = []
        for p in packages or [{}]:
            weight = math.ceil(round((p.get("weight") or 0.0) * 100, 6)) / 100
            item = {"weight": {"units": "KG", "value": max(weight, 0.01)}}
            if p.get("length") and p.get("width") and p.get("height"):
                item["dimensions"] = {
                    "length": math.ceil(p["length"]),
                    "width": math.ceil(p["width"]),
                    "height": math.ceil(p["height"]),
                    "units": "CM",
                }
            out.append(item)
        return out

    # The shipment's readable export reason -> FedEx `commercialInvoice.shipmentPurpose`.
    _FEDEX_PURPOSES = {"Sale": "SOLD", "Gift": "GIFT", "Sample": "SAMPLE",
                       "Return": "REPAIR_AND_RETURN", "Other": "NOT_SOLD"}

    @staticmethod
    def _fedex_is_international(shipment: dict) -> bool:
        """FedEx wants `customsClearanceDetail` on EVERY international shipment — inside
        the EU customs union too — not only where duty is due."""
        origin = (shipment.get("ship_from", {}) or {}).get("country_code") or ""
        destination = (shipment.get("ship_to", {}) or {}).get("country_code") or ""
        return bool(origin and destination and origin != destination)

    def _fedex_customs(self, customs: dict) -> dict:
        """`customsClearanceDetail`: a commodity per product (HS code, country of
        manufacture, quantity, unit and total value, net weight) and the commercial
        invoice's purpose, terms and number. Duties fall to the receiver unless the
        terms are DDP."""
        currency = customs.get("currency") or ""
        commodities = []
        total = 0.0
        for line in customs.get("lines") or []:
            value = round(line["quantity"] * line["unit_value"], 2)
            total += value
            pieces = max(1, round(line["quantity"]))
            commodity = {
                "description": (line["description"] or line["product"])[:450],
                "countryOfManufacture": (line.get("origin_country") or "")[:2],
                "quantity": pieces,
                "quantityUnits": "PCS",
                "numberOfPieces": 1,
                "unitPrice": {"amount": round(value / pieces, 6), "currency": currency},
                "customsValue": {"amount": value, "currency": currency},
                "weight": {"units": "KG", "value": max(math.ceil(round(line["weight"] * 100, 6)) / 100, 0.01)},
            }
            if line.get("hs_code"):
                commodity["harmonizedCode"] = line["hs_code"][:14]
            commodities.append(commodity)
        incoterm = (customs.get("incoterm") or "DAP").upper()
        detail = {
            "dutiesPayment": {"paymentType": "SENDER" if incoterm == "DDP" else "RECIPIENT"},
            "isDocumentOnly": False,
            "commercialInvoice": {
                "shipmentPurpose": self._FEDEX_PURPOSES.get(customs.get("export_reason"), "NOT_SOLD"),
                "termsOfSale": incoterm,
            },
            "commodities": commodities,
            "totalCustomsValue": {"amount": round(total, 2), "currency": currency},
        }
        if customs.get("invoice_number"):
            detail["commercialInvoice"]["customerReferences"] = [
                {"customerReferenceType": "INVOICE_NUMBER", "value": customs["invoice_number"][:30]}]
        return detail

    @staticmethod
    def _fedex_account_rate(rated: list) -> dict:
        """The ACCOUNT rate — what this account is billed. FedEx returns it beside the LIST
        (published) rate and others, in no promised order; quoting the first can charge a
        customer the list price while the merchant pays a discounted one, or the reverse.
        Rate quotes name it `ACCOUNT`; a booked shipment's rating names it
        `PAYOR_ACCOUNT_SHIPMENT` (or `RATED_ACCOUNT_SHIPMENT`)."""
        rated = rated or []
        for wanted in ("ACCOUNT", "PAYOR_ACCOUNT_SHIPMENT", "RATED_ACCOUNT_SHIPMENT"):
            match = next((r for r in rated if r.get("rateType") == wanted), None)
            if match:
                return match
        return rated[0] if rated else {}

    @staticmethod
    def _fedex_transit_days(detail: dict):
        """Whole business days in transit, when FedEx states them (`ONE_DAY` … `TWENTY_DAYS`
        on `operationalDetail.transitTime`, or a `commit.transitDays.minimumTransitTime`)."""
        words = {
            "ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5, "SIX": 6, "SEVEN": 7,
            "EIGHT": 8, "NINE": 9, "TEN": 10, "ELEVEN": 11, "TWELVE": 12, "THIRTEEN": 13,
            "FOURTEEN": 14, "FIFTEEN": 15, "SIXTEEN": 16, "SEVENTEEN": 17, "EIGHTEEN": 18,
            "NINETEEN": 19, "TWENTY": 20,
        }
        commit = detail.get("commit", {}) or {}
        transit = commit.get("transitDays")
        candidates = [
            (detail.get("operationalDetail", {}) or {}).get("transitTime"),
            transit.get("minimumTransitTime") if isinstance(transit, dict) else None,
        ]
        for value in candidates:
            if isinstance(value, str) and (value.endswith("_DAYS") or value == "ONE_DAY"):
                days = words.get(value.split("_")[0])
                if days:
                    return days
        return None

    # ------------------------------------------------------------------ hooks
    async def get_rates(self, shipment: dict) -> list:
        if not await self._is_fedex():
            return await super().get_rates(shipment)
        body = {
            "accountNumber": {"value": self.fedex_account_number},
            "requestedShipment": {
                "shipper": self._fedex_address(shipment.get("ship_from", {})),
                "recipient": self._fedex_address(shipment.get("ship_to", {}), is_residential=True),
                "pickupType": "USE_SCHEDULED_PICKUP",
                "rateRequestType": ["ACCOUNT", "LIST"],
                "requestedPackageLineItems": self._fedex_packages(shipment.get("packages", [])),
            },
        }
        if self._fedex_is_international(shipment) and (shipment.get("customs") or {}).get("lines"):
            # A quote prices the goods' value and duties terms; HS codes are not needed to
            # rate, so they are only enforced when the label is bought.
            body["requestedShipment"]["customsClearanceDetail"] = self._fedex_customs(shipment["customs"])
        data = await self._fedex_request("POST", "/rate/v1/rates/quotes", json=body)
        rates = []
        for detail in (data.get("output", {}) or {}).get("rateReplyDetails", []) or []:
            rated = self._fedex_account_rate(detail.get("ratedShipmentDetails"))
            rates.append(
                {
                    "service": detail.get("serviceType", ""),
                    "service_name": detail.get("serviceName", detail.get("serviceType", "")),
                    "price": rated.get("totalNetCharge", 0.0),
                    "currency": rated.get("currency", ""),
                    "transit_days": self._fedex_transit_days(detail),
                }
            )
        return rates

    async def create_label(self, shipment: dict, service: str) -> dict:
        if not await self._is_fedex():
            return await super().create_label(shipment, service)
        # Refuses (naming the products) a declaration customs could not accept.
        customs = self.customs_declaration(shipment) if self._fedex_is_international(shipment) else None
        service_type = service or FEDEX_SERVICES[0]["code"]
        ship_from = shipment.get("ship_from", {}) or {}
        ship_to = shipment.get("ship_to", {}) or {}

        def contact(addr, block):
            # personName/phoneNumber are required by FedEx. A missing phone is sent blank
            # so FedEx names it, never replaced by a made-up number on a real label.
            name = addr.get("name") or ""
            block["contact"] = {
                "personName": name[:70],
                "phoneNumber": (addr.get("phone") or "")[:15],
                "companyName": (addr.get("company") or name)[:35],
            }
            if addr.get("email"):
                block["contact"]["emailAddress"] = addr["email"][:80]
            return block

        body = {
            "labelResponseOptions": "LABEL",
            "accountNumber": {"value": self.fedex_account_number},
            "requestedShipment": {
                "shipper": contact(ship_from, self._fedex_address(ship_from)),
                "recipients": [contact(ship_to, self._fedex_address(ship_to, is_residential=True))],
                "serviceType": service_type,
                "packagingType": "YOUR_PACKAGING",
                "pickupType": "USE_SCHEDULED_PICKUP",
                "shippingChargesPayment": {"paymentType": "SENDER"},
                "labelSpecification": {"imageType": "PDF", "labelStockType": "PAPER_4X6"},
                # One label per box. Merged, they come back as ONE document (in
                # `shipmentDocuments`) — the only way a multi-box shipment's labels all
                # reach the single label this delivery stores.
                "mergeLabelDocOption": "LABELS_ONLY",
                "rateRequestType": ["ACCOUNT"],
                "requestedPackageLineItems": self._fedex_packages(shipment.get("packages", [])),
            },
        }
        if customs:
            body["requestedShipment"]["customsClearanceDetail"] = self._fedex_customs(customs)
            # FedEx renders the commercial invoice; it is printed and travels with the
            # parcel, so it is returned beside the label.
            body["requestedShipment"]["shippingDocumentSpecification"] = {
                "shippingDocumentTypes": ["COMMERCIAL_INVOICE"],
                "commercialInvoiceDetail": {"documentFormat": {"docType": "PDF", "stockType": "PAPER_LETTER"}},
            }
        data = await self._fedex_request("POST", "/ship/v1/shipments", json=body)
        transactions = (data.get("output", {}) or {}).get("transactionShipments", []) or []
        tracking_number = ""
        label_data = ""
        cost = 0.0
        currency = ""
        invoices = []
        if transactions:
            tx = transactions[0]
            pieces = tx.get("pieceResponses", []) or []
            tracking_number = tx.get("masterTrackingNumber", "") or (
                pieces[0].get("trackingNumber", "") if pieces else ""
            )
            merged = next(
                (d for d in tx.get("shipmentDocuments", []) or []
                 if d.get("encodedLabel") and "LABEL" in (d.get("contentType") or "")),
                None,
            )
            piece_labels = [
                doc.get("encodedLabel")
                for piece in pieces
                for doc in (piece.get("packageDocuments", []) or [])
                if doc.get("encodedLabel") and (doc.get("contentType") or "LABEL") == "LABEL"
            ]
            invoices = [
                d["encodedLabel"] for d in tx.get("shipmentDocuments", []) or []
                if d.get("encodedLabel") and d.get("contentType") == "COMMERCIAL_INVOICE"
            ]
            if merged:
                label_data = merged["encodedLabel"]
            elif len(piece_labels) == 1:
                label_data = piece_labels[0]
            elif piece_labels:
                # Several boxes and no merged document: storing the first would leave every
                # other box without a label and nobody told.
                raise UserError(t(
                    "{carrier}: FedEx booked shipment {number} but returned its labels "
                    "separately. Print them from FedEx Ship Manager.",
                    carrier=self.name, number=tracking_number or "-",
                ))
            completed = tx.get("completedShipmentDetail", {}) or {}
            rating = (completed.get("shipmentRating", {}) or {}).get("shipmentRateDetails", []) or []
            rate = self._fedex_account_rate(rating)
            cost = rate.get("totalNetCharge", 0.0)
            currency = rate.get("currency", "")
        if not label_data:
            raise UserError(t(
                "{carrier}: FedEx booked shipment {number} but returned no label. Cancel it in "
                "FedEx Ship Manager before trying again.",
                carrier=self.name, number=tracking_number or "-",
            ))
        if customs and not invoices:
            raise UserError(t(
                "{carrier}: FedEx booked shipment {number} but returned no commercial invoice. "
                "Print it from FedEx Ship Manager before the parcel is collected.",
                carrier=self.name, number=tracking_number or "-",
            ))
        return {
            "documents": [{"name": "commercial_invoice", "data": doc, "format": "PDF"} for doc in invoices],
            "tracking_number": tracking_number,
            "label_data": label_data,
            "label_format": "PDF",
            "cost": cost,
            "currency": currency,
            "carrier_shipment_id": tracking_number,
            "tracking_url": f"https://www.fedex.com/fedextrack/?trknbr={tracking_number}" if tracking_number else "",
        }

    async def track_shipment(self, tracking_number: str) -> dict:
        if not await self._is_fedex():
            return await super().track_shipment(tracking_number)
        body = {"includeDetailedScans": True, "trackingInfo": [{"trackingNumberInfo": {"trackingNumber": tracking_number}}]}
        data = await self._fedex_request("POST", "/track/v1/trackingnumbers", json=body)
        unknown = {"status": t("Unknown"), "checkpoints": [], "estimated_delivery": None}
        complete = (data.get("output", {}) or {}).get("completeTrackResults", []) or []
        if not complete:
            return unknown
        results = complete[0].get("trackResults", []) or []
        if not results:
            return unknown
        r = results[0]
        # A number FedEx cannot find still answers HTTP 200, with the reason on the result.
        error = r.get("error") or {}
        if error:
            raise UserError(t("{carrier}: {reason}", carrier=self.name,
                              reason=error.get("message") or error.get("code") or t("tracking failed.")))
        status = (r.get("latestStatusDetail", {}) or {}).get("description") or t("Unknown")
        checkpoints = [
            {
                "timestamp": ev.get("date"),
                "description": ev.get("eventDescription"),
                "location": (ev.get("scanLocation", {}) or {}).get("city"),
            }
            for ev in (r.get("scanEvents", []) or [])
        ]
        eta = None
        edw = r.get("estimatedDeliveryTimeWindow")
        if isinstance(edw, dict):
            window = edw.get("window", {}) or {}
            eta = window.get("ends") or window.get("begins")
        return {"status": status, "checkpoints": checkpoints, "estimated_delivery": eta}

    async def cancel_shipment(self, carrier_shipment_id: str) -> dict:
        if not await self._is_fedex():
            return await super().cancel_shipment(carrier_shipment_id)
        body = {
            "accountNumber": {"value": self.fedex_account_number},
            "trackingNumber": carrier_shipment_id,
            # The label covers every box (it is the master tracking number), so every box
            # is cancelled with it.
            "deletionControl": "DELETE_ALL_PACKAGES",
            "emailShipment": False,
        }
        try:
            data = await self._fedex_request("PUT", "/ship/v1/shipments/cancel", json=body)
        except UserError as e:
            # cancel_shipment reports its outcome; the caller decides whether to raise.
            return {"success": False, "message": str(e)}
        cancelled = (data.get("output", {}) or {}).get("cancelledShipment", False)
        return {
            "success": bool(cancelled),
            "message": t("FedEx shipment cancelled.") if cancelled
            else t("FedEx did not confirm the cancellation."),
        }

    async def validate_address(self, address: dict) -> dict:
        if not await self._is_fedex():
            return await super().validate_address(address)
        body = {"addressesToValidate": [self._fedex_address(address)]}
        body["addressesToValidate"][0]["address"].pop("residential", None)
        try:
            data = await self._fedex_request("POST", "/address/v1/addresses/resolve", json=body)
        except UserError as e:
            return {"valid": False, "normalized": None, "messages": [str(e)]}
        resolved = (data.get("output", {}) or {}).get("resolvedAddresses", []) or []
        if not resolved:
            return {"valid": False, "normalized": None, "messages": [t("No matching address found.")]}
        a = resolved[0]
        attributes = a.get("attributes", {}) or {}
        valid = str(attributes.get("Resolved", "false")).lower() == "true"
        lines = a.get("streetLinesToken") or []
        return {
            "valid": valid,
            "normalized": {
                "street": " ".join(lines) if lines else address.get("street"),
                "city": a.get("city") or address.get("city"),
                "state": a.get("stateOrProvinceCode") or address.get("state"),
                "zip": a.get("postalCode") or address.get("zip"),
                "country_code": a.get("countryCode") or address.get("country_code"),
            },
            "messages": [] if valid else [t("FedEx could not confirm this address.")],
        }
