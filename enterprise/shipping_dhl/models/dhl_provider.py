# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

import math
import uuid
from datetime import datetime, timedelta, timezone


# DHL Express — MyDHL API (REST), verified against the published OpenAPI spec
# `dpdhl-express-api` 3.3.1 (released 2026-06-28). HTTP Basic auth with the API key/secret;
# test and production share a host, differing only in the `/test` path segment.
DHL_BASE_TEST = "https://express.api.dhl.com/mydhlapi/test"
DHL_BASE_LIVE = "https://express.api.dhl.com/mydhlapi"

# DHL Express global product codes for GOODS (non-document) shipments — everything this
# integration ships comes off a delivery, so it is never a documents-only envelope. The
# document twins (D, K, T, X) price and label differently and are deliberately absent.
DHL_SERVICES = [
    {"code": "P", "name": "DHL Express Worldwide"},
    {"code": "U", "name": "DHL Express Worldwide (EU)"},
    {"code": "E", "name": "DHL Express 9:00"},
    {"code": "Y", "name": "DHL Express 12:00"},
    {"code": "H", "name": "DHL Economy Select"},
    {"code": "W", "name": "DHL Economy Select (EU)"},
    {"code": "N", "name": "DHL Express Domestic"},
    {"code": "I", "name": "DHL Express Domestic 9:00"},
    {"code": "1", "name": "DHL Express Domestic 12:00"},
]


def _up(value: float, places: int) -> float:
    """Round UP to `places` decimals — a carrier billing on weight/size must never be told
    less than the parcel really is (truncating 2.04 kg to 2.0 under-declares it)."""
    factor = 10 ** places
    return math.ceil(round(value * factor, 6)) / factor


class DhlIntegration(Model):
    """DHL Express provider (MyDHL API). Extends Integration with the carrier
    hooks, guarding with `_is_dhl` and delegating to `super()` for other
    providers — the same cooperative-override pattern the payment providers use."""

    __inherit__ = "Integration"

    dhl_api_key = Encrypted(description="API Key", hint="MyDHL API username/key", company_scoped=True)
    dhl_api_secret = Encrypted(description="API Secret", hint="MyDHL API password/secret", company_scoped=True)
    dhl_account_number = Char(max_length=32, description="Account Number", hint="DHL Express account number", company_scoped=True)

    async def _is_dhl(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "shipping_dhl"

    async def _dhl_base_url(self) -> str:
        return await self.api_base_url(DHL_BASE_TEST, DHL_BASE_LIVE)

    async def _dhl_request(self, method, path, **kwargs):
        headers = kwargs.pop("headers", {})
        headers.setdefault("Content-Type", "application/json")
        headers.setdefault("Accept", "application/json")
        # Echoed back by DHL and quoted by DHL support when tracing a call.
        headers.setdefault("Message-Reference", uuid.uuid4().hex)
        # `carrier_request` (shipping_carrier) turns a DHL refusal into a message the
        # user can act on instead of an unhandled httpx traceback.
        return await self.carrier_request(
            method,
            f"{(await self._dhl_base_url())}{path}",
            headers=headers,
            auth=(self.dhl_api_key or "", self.dhl_api_secret or ""),
            **kwargs,
        )

    # ------------------------------------------------------------------ lifecycle
    async def enable_integration(self):
        if await self._is_dhl():
            if not (self.dhl_api_key and self.dhl_api_secret):
                raise UserError(t("Enter your DHL API key and secret before enabling."))
            if not self.dhl_account_number:
                raise UserError(t("Enter your DHL account number before enabling."))
        await super().enable_integration()

    # ------------------------------------------------------------------ capabilities
    async def supports_shipping(self) -> bool:
        if not await self._is_dhl():
            return await super().supports_shipping()
        return True

    async def carrier_services(self) -> list:
        if not await self._is_dhl():
            return await super().carrier_services()
        return list(DHL_SERVICES)

    async def supports_address_validation(self) -> bool:
        if not await self._is_dhl():
            return await super().supports_address_validation()
        return True

    # ------------------------------------------------------------------ payload builders
    def _dhl_address(self, addr: dict, *, for_rating: bool = False) -> dict:
        """A postal address in MyDHL's shape and field limits (city/lines 45, postcode 12).

        Rating takes the place only; a shipment also needs the street, and `addressLine1`
        is required there — an address with no street is refused by DHL, not guessed at."""
        out = {
            "postalCode": (addr.get("zip") or "")[:12],
            "cityName": (addr.get("city") or "")[:45],
            "countryCode": (addr.get("country_code") or "")[:2],
        }
        if addr.get("state"):
            out["provinceCode"] = addr["state"][:35]
        if for_rating:
            return out
        out["addressLine1"] = (addr.get("street") or addr.get("street2") or "")[:45]
        if addr.get("street") and addr.get("street2"):
            out["addressLine2"] = addr["street2"][:45]
        return out

    def _dhl_contact(self, addr: dict) -> dict:
        """`fullName`, `companyName` and `phone` are all required by DHL. A blank phone is
        sent blank (and refused by DHL, naming the field) rather than a made-up number
        printed on a real waybill."""
        name = addr.get("name") or ""
        contact = {
            "fullName": name[:255],
            "companyName": (addr.get("company") or name)[:100],
            "phone": (addr.get("phone") or "")[:70],
        }
        if addr.get("email"):
            contact["email"] = addr["email"][:70]
        return contact

    def _dhl_packages(self, packages: list) -> list:
        """Metric: kg (3 decimals) and cm. Rounded UP — DHL bills the declared size."""
        out = []
        for p in packages or [{}]:
            pkg = {"weight": max(_up(p.get("weight") or 0.0, 3), 0.001)}
            if p.get("length") and p.get("width") and p.get("height"):
                pkg["dimensions"] = {
                    "length": _up(p["length"], 1),
                    "width": _up(p["width"], 1),
                    "height": _up(p["height"], 1),
                }
            out.append(pkg)
        return out

    def _planned_date(self) -> str:
        """Tomorrow, 10:00 UTC, in DHL's `YYYY-MM-DDTHH:MM:SSGMT+HH:MM` form. Rating sets
        `nextBusinessDay`, so a weekend date still quotes the next working day."""
        dt = datetime.now(timezone.utc) + timedelta(days=1)
        return dt.strftime("%Y-%m-%dT10:00:00GMT+00:00")

    # Why goods are exported (the shipment's readable reason) -> DHL's `exportReasonType`.
    _DHL_EXPORT_REASONS = {
        "Sale": "commercial_purpose_or_sale", "Gift": "gift", "Sample": "sample",
        "Return": "return", "Other": "permanent",
    }
    # MyDHL's incoterm enum; anything else is declared as DAP (DHL's standard term).
    _DHL_INCOTERMS = frozenset({"EXW", "FCA", "CPT", "CIP", "DPU", "DAP", "DDP", "FAS", "FOB",
                                "CFR", "CIF", "DAF", "DAT", "DDU", "DEQ", "DES"})

    def _dhl_incoterm(self, shipment: dict) -> str:
        code = ((shipment.get("customs") or {}).get("incoterm") or "").upper()
        return code if code in self._DHL_INCOTERMS else "DAP"

    def _dhl_goods_description(self, shipment: dict) -> str:
        """What is in the box (70 characters) — the goods when the shipment lists them, as
        customs reads this line; the delivery reference otherwise."""
        lines = (shipment.get("customs") or {}).get("lines") or []
        names = [line["description"] or line["product"] for line in lines]
        text = ", ".join(dict.fromkeys(n for n in names if n)) if names else ""
        return (text or shipment.get("reference") or "Goods")[:70]

    def _dhl_declared_value(self, shipment: dict) -> tuple:
        """(value, currency) of the goods: the customs lines when there are any, else the
        shipment total."""
        customs = shipment.get("customs") or {}
        lines = customs.get("lines") or []
        if lines:
            return (round(sum(l["quantity"] * l["unit_value"] for l in lines), 2),
                    customs.get("currency") or shipment.get("currency") or "")
        return round(shipment.get("total_value") or 0.0, 2), shipment.get("currency") or ""

    def _dhl_export_declaration(self, customs: dict) -> dict:
        """`content.exportDeclaration` — a line per product with its HS code, origin,
        quantity, unit price and net weight, plus the commercial invoice it is printed on.

        DHL counts whole pieces (`quantity.value` is an integer); a fractional quantity is
        declared as the nearest whole count with the unit price spread so the line's value
        is unchanged."""
        reason = customs.get("export_reason") or "Other"
        reason_type = self._DHL_EXPORT_REASONS.get(reason, "permanent")
        items = []
        for number, line in enumerate(customs["lines"], start=1):
            pieces = max(1, round(line["quantity"]))
            line_value = line["quantity"] * line["unit_value"]
            weight = max(_up(line["weight"], 3), 0.001)
            items.append({
                "number": number,
                "description": (line["description"] or line["product"])[:512],
                "price": round(line_value / pieces, 3),
                "quantity": {"value": pieces, "unitOfMeasurement": "PCS"},
                "commodityCodes": [{"typeCode": "outbound", "value": line["hs_code"][:18]}],
                "exportReasonType": reason_type,
                "manufacturerCountry": line["origin_country"][:2],
                "weight": {"netValue": weight, "grossValue": weight},
            })
        return {
            "lineItems": items,
            "invoice": {"number": customs.get("invoice_number") or "-",
                        "date": customs.get("invoice_date")},
            "exportReason": reason[:30],
            "exportReasonType": reason_type,
            "shipmentType": "commercial" if reason in ("Sale", "Sample", "Return") else "personal",
        }

    @staticmethod
    def _dhl_billing_price(prices: list) -> dict:
        """The price in the BILLING currency. DHL returns the same charge up to three times
        (BILLC billing, PULCL public-rate, BASEC base EUR/USD) in no promised order; taking
        the first can quote the base-currency figure as if it were the customer's bill."""
        prices = prices or []
        return next((p for p in prices if p.get("currencyType") == "BILLC"), prices[0] if prices else {})

    # ------------------------------------------------------------------ hooks
    async def get_rates(self, shipment: dict) -> list:
        if not await self._is_dhl():
            return await super().get_rates(shipment)
        dutiable = self.crosses_customs_border(shipment)
        body = {
            "customerDetails": {
                "shipperDetails": self._dhl_address(shipment.get("ship_from", {}), for_rating=True),
                "receiverDetails": self._dhl_address(shipment.get("ship_to", {}), for_rating=True),
            },
            "accounts": [{"typeCode": "shipper", "number": self.dhl_account_number}],
            "plannedShippingDateAndTime": self._planned_date(),
            "unitOfMeasurement": "metric",
            # A dutiable shipment prices as GOODS (and is offered the goods products);
            # declared non-dutiable it would be quoted as documents.
            "isCustomsDeclarable": dutiable,
            "nextBusinessDay": True,
            "packages": self._dhl_packages(shipment.get("packages", [])),
        }
        if dutiable:
            value, currency = self._dhl_declared_value(shipment)
            if value > 0 and currency:
                body["monetaryAmount"] = [{"typeCode": "declaredValue", "value": value, "currency": currency}]
        data = await self._dhl_request("POST", "/rates", json=body)
        rates = []
        for product in data.get("products", []) or []:
            price = self._dhl_billing_price(product.get("totalPrice"))
            transit = (product.get("deliveryCapabilities", {}) or {}).get("totalTransitDays")
            rates.append(
                {
                    "service": product.get("productCode", ""),
                    "service_name": product.get("productName", ""),
                    "price": price.get("price", 0.0),
                    "currency": price.get("priceCurrency", ""),
                    "transit_days": transit,
                }
            )
        return rates

    async def create_label(self, shipment: dict, service: str) -> dict:
        if not await self._is_dhl():
            return await super().create_label(shipment, service)
        dutiable = self.crosses_customs_border(shipment)
        # Refuses (naming the products) a declaration customs could not accept.
        customs = self.customs_declaration(shipment) if dutiable else None
        product_code = service or DHL_SERVICES[0]["code"]
        ship_from = shipment.get("ship_from", {}) or {}
        ship_to = shipment.get("ship_to", {}) or {}
        body = {
            "plannedShippingDateAndTime": self._planned_date(),
            "pickup": {"isRequested": False},
            "productCode": product_code,
            # A request-body flag (not a query parameter): without it the response carries
            # no `shipmentCharges`, and every label would record a cost of zero.
            "getRateEstimates": True,
            "accounts": [{"typeCode": "shipper", "number": self.dhl_account_number}],
            "customerDetails": {
                "shipperDetails": {
                    "postalAddress": self._dhl_address(ship_from),
                    "contactInformation": self._dhl_contact(ship_from),
                },
                "receiverDetails": {
                    "postalAddress": self._dhl_address(ship_to),
                    "contactInformation": self._dhl_contact(ship_to),
                },
            },
            "content": {
                "unitOfMeasurement": "metric",
                "isCustomsDeclarable": dutiable,
                # Required on every shipment, dutiable or not: the order's term, else DAP
                # (DHL's standard — the shipper pays carriage, the receiver any duties).
                "incoterm": self._dhl_incoterm(shipment),
                "description": self._dhl_goods_description(shipment),
                "packages": self._dhl_packages(shipment.get("packages", [])),
            },
            "outputImageProperties": {
                "imageOptions": [{"typeCode": "label", "templateName": "ECOM26_84_001"}]
            },
        }
        if customs:
            value, currency = self._dhl_declared_value(shipment)
            body["content"]["declaredValue"] = value
            body["content"]["declaredValueCurrency"] = currency
            body["content"]["exportDeclaration"] = self._dhl_export_declaration(customs)
            # DHL renders the commercial invoice from the declaration; it travels with
            # the parcel, so it is returned with the label.
            body["outputImageProperties"]["imageOptions"].append({
                "typeCode": "invoice", "templateName": "COMMERCIAL_INVOICE_P_10",
                "isRequested": True, "invoiceType": "commercial",
            })
        data = await self._dhl_request("POST", "/shipments", json=body)
        # `documents` is a mixed list — DHL describes typeCode as "invoice, proforma,
        # label or receipt" — so the label has to be picked by type. Taking the first
        # document stores whatever DHL happened to put first (a customs invoice, on a
        # declarable shipment) as the shipping label.
        documents = data.get("documents", []) or []
        label = next(
            (d for d in documents if (d.get("typeCode") or "").lower() == "label"),
            documents[0] if documents else {},
        )
        charge = self._dhl_billing_price(data.get("shipmentCharges"))
        tracking_number = data.get("shipmentTrackingNumber", "")
        invoices = [d for d in documents if (d.get("typeCode") or "").lower() == "invoice" and d.get("content")]
        if customs and not invoices:
            raise UserError(t(
                "{carrier}: DHL booked shipment {number} but returned no commercial invoice. "
                "Print it from MyDHL+ before the parcel is collected.",
                carrier=self.name, number=tracking_number or "-",
            ))
        return {
            "documents": [{"name": "commercial_invoice", "data": d["content"],
                           "format": d.get("imageFormat") or "PDF"} for d in invoices],
            "tracking_number": tracking_number,
            "label_data": label.get("content", ""),
            "label_format": label.get("imageFormat", "PDF"),
            "cost": charge.get("price", 0.0),
            "currency": charge.get("priceCurrency", ""),
            "carrier_shipment_id": tracking_number,
            "tracking_url": f"https://www.dhl.com/track?tracking-id={tracking_number}" if tracking_number else "",
        }

    async def track_shipment(self, tracking_number: str) -> dict:
        if not await self._is_dhl():
            return await super().track_shipment(tracking_number)
        data = await self._dhl_request("GET", f"/shipments/{tracking_number}/tracking")
        shipments = data.get("shipments", []) or []
        if not shipments:
            return {"status": t("Unknown"), "checkpoints": [], "estimated_delivery": None}
        s = shipments[0]
        # A tracking event carries `date` + `time` as separate fields (there is no single
        # timestamp), and its place is a `serviceArea` list — DHL has no `location.address`
        # on this response, so reading one returned every checkpoint with no time and no
        # place. Verified against the MyDHL API spec (dpdhl-express-api 3.3.1).
        events = s.get("events", []) or []
        checkpoints = []
        for ev in events:
            areas = ev.get("serviceArea", []) or []
            checkpoints.append(
                {
                    "timestamp": " ".join(x for x in (ev.get("date"), ev.get("time")) if x) or None,
                    "description": ev.get("description"),
                    "location": areas[0].get("description") if areas else None,
                }
            )
        # `shipments[].status` is the status of the LOOKUP ("Success"), not of the parcel —
        # shown as the tracking status it told every user their parcel was "Success". The
        # parcel's state is its latest event.
        latest = max(events, key=lambda ev: (ev.get("date") or "", ev.get("time") or ""), default=None)
        return {
            "status": (latest or {}).get("description") or t("No tracking events yet"),
            "checkpoints": checkpoints,
            "estimated_delivery": s.get("estimatedDeliveryDate"),
        }

    async def cancel_shipment(self, carrier_shipment_id: str) -> dict:
        if not await self._is_dhl():
            return await super().cancel_shipment(carrier_shipment_id)
        # DHL Express provides no API operation to void a shipment or its label —
        # only a booked *pickup* can be cancelled (DELETE /pickups/{dispatchConfirmationNumber}),
        # and this integration books shipments without a scheduled pickup. An unused DHL
        # Express waybill is not billed, so the honest answer is that there is nothing to
        # void through the API.
        return {
            "success": False,
            "message": t(
                "DHL Express does not support voiding a shipment or label via the API. "
                "Contact DHL to arrange the cancellation."
            ),
        }

    async def validate_address(self, address: dict) -> dict:
        if not await self._is_dhl():
            return await super().validate_address(address)
        params = {
            "type": "delivery",
            "countryCode": address.get("country_code", ""),
            "postalCode": address.get("zip", ""),
            "cityName": address.get("city", ""),
        }
        try:
            data = await self._dhl_request("GET", "/address-validate", params=params)
        except UserError as e:
            # An unverifiable address is an answer, not a failure — report it as one
            # rather than aborting whatever the caller was doing.
            return {"valid": False, "normalized": None, "messages": [str(e)]}
        matches = data.get("address", []) or []
        if not matches:
            return {"valid": False, "normalized": None, "messages": [t("No matching address found.")]}
        m = matches[0]
        return {
            "valid": True,
            "normalized": {
                "city": m.get("cityName"),
                "zip": m.get("postalCode"),
                "country_code": m.get("countryCode"),
            },
            "messages": [],
        }
