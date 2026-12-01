# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

import base64
import hashlib
import io
import math
import uuid


# UPS REST APIs, verified against UPS's published OpenAPI specs (github.com/UPS-API/
# api-documentation, Nov 2026). OAuth2 client-credentials (Basic-auth token endpoint) for
# a bearer token, cached per company in the valstore. The legacy access-key APIs are gone.
UPS_BASE_TEST = "https://wwwcie.ups.com"
UPS_BASE_LIVE = "https://onlinetools.ups.com"

# The current (only non-deprecated) version for Rating, Shipping and Void — every older
# one (v1 … v2205) is marked deprecated in the spec. Tracking (v1) and Address Validation
# (v2) are versioned separately below.
UPS_API_VERSION = "v2409"

# UPS requires the units of the SHIPPER's country: pounds and inches where that is
# imperial, kilograms and centimetres everywhere else.
_UPS_IMPERIAL_ORIGINS = frozenset({"US", "PR"})
_KG_PER_LB = 0.45359237
_CM_PER_IN = 2.54

# Street-level address validation covers these destinations only.
_UPS_XAV_COUNTRIES = frozenset({"US", "PR"})


def _up(value: float, places: int) -> float:
    """Round UP — UPS bills the declared size, so it must never be told less than it is."""
    factor = 10 ** places
    return math.ceil(round(value * factor, 6)) / factor

UPS_SERVICES = [
    {"code": "03", "name": "UPS Ground"},
    {"code": "02", "name": "UPS 2nd Day Air"},
    {"code": "01", "name": "UPS Next Day Air"},
    {"code": "12", "name": "UPS 3 Day Select"},
    {"code": "11", "name": "UPS Standard"},
    {"code": "07", "name": "UPS Worldwide Express"},
    {"code": "08", "name": "UPS Worldwide Expedited"},
]


class UpsIntegration(Model):
    """UPS provider (REST API). Extends Integration with the carrier hooks,
    guarding with `_is_ups` and delegating to `super()` for other providers."""

    __inherit__ = "Integration"

    ups_client_id = Char(max_length=128, description="Client ID", company_scoped=True)
    ups_client_secret = Encrypted(description="Client Secret", company_scoped=True)
    ups_account_number = Char(max_length=32, description="Account Number (Shipper Number)", company_scoped=True)

    async def _is_ups(self) -> bool:
        await self.fetch_related("module")
        return self.module and self.module.identifier == "shipping_ups"

    async def _ups_base_url(self) -> str:
        return await self.api_base_url(UPS_BASE_TEST, UPS_BASE_LIVE)

    async def _ups_access_token(self) -> str:
        env = env_ctx.get()
        store = env.valstore("shipping_ups")
        # Keyed on the client id and host too, so a changed key or mode never keeps sending
        # a token minted for the old one. Hashed: the cache key names no credential.
        fingerprint = hashlib.sha256(
            f"{self.ups_client_id or ''}|{(await self._ups_base_url())}".encode()
        ).hexdigest()[:16]
        key = f"token:{env.company_id}:{fingerprint}"
        cached = await store.get(key)
        if cached:
            return cached
        basic = base64.b64encode(f"{self.ups_client_id or ''}:{self.ups_client_secret or ''}".encode()).decode()
        token_data = await self.carrier_request(
            "POST",
            f"{(await self._ups_base_url())}/security/v1/oauth/token",
            timeout=30.0,
            data={"grant_type": "client_credentials"},
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        token = token_data.get("access_token", "")
        if not token:
            raise UserError(t("{carrier}: UPS issued no access token. Check the client ID and secret.",
                              carrier=self.name))
        ttl = max(int(token_data.get("expires_in", 3600)) - 60, 60)
        await store.set(key, token, ttl=ttl)
        return token

    async def _ups_request(self, method, path, **kwargs):
        token = await self._ups_access_token()
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token}"
        headers.setdefault("Content-Type", "application/json")
        # UPS requires a per-request transaction id and a source label (mandatory
        # on Tracking, accepted everywhere).
        headers.setdefault("transId", uuid.uuid4().hex)
        headers.setdefault("transactionSrc", "fullfinity")
        # `carrier_request` (shipping_carrier) turns a UPS refusal into a message the
        # user can act on instead of an unhandled httpx traceback.
        return await self.carrier_request(method, f"{(await self._ups_base_url())}{path}", headers=headers, **kwargs)

    # ------------------------------------------------------------------ lifecycle
    async def enable_integration(self):
        if await self._is_ups():
            if not (self.ups_client_id and self.ups_client_secret):
                raise UserError(t("Enter your UPS client ID and secret before enabling."))
            if not self.ups_account_number:
                raise UserError(t("Enter your UPS account (shipper) number before enabling."))
        await super().enable_integration()

    # ------------------------------------------------------------------ capabilities
    async def supports_shipping(self) -> bool:
        if not await self._is_ups():
            return await super().supports_shipping()
        return True

    async def carrier_services(self) -> list:
        if not await self._is_ups():
            return await super().carrier_services()
        return list(UPS_SERVICES)

    async def supports_address_validation(self) -> bool:
        if not await self._is_ups():
            return await super().supports_address_validation()
        return True

    def _carrier_error_detail(self, response) -> str:
        """UPS nests its reason as `{"response": {"errors": [{"code", "message"}]}}`, which
        the shared reader (top-level keys) does not reach. Read by SHAPE, so it is safe on
        every provider's responses; anything else falls through to the shared reader."""
        detail = super()._carrier_error_detail(response)
        if detail:
            return detail
        try:
            body = response.json()
        except ValueError:
            return ""
        nested = body.get("response") if isinstance(body, dict) else None
        errors = nested.get("errors") if isinstance(nested, dict) else None
        if isinstance(errors, list):
            texts = [str(e.get("message")) for e in errors if isinstance(e, dict) and e.get("message")]
            return summarize_list(texts, separator="; ")
        return ""

    # ------------------------------------------------------------------ payload builders
    def _ups_address(self, addr: dict) -> dict:
        lines = [x[:35] for x in [addr.get("street") or "", addr.get("street2") or ""] if x]
        out = {
            "AddressLine": lines,
            "City": (addr.get("city") or "")[:30],
            "PostalCode": (addr.get("zip") or "")[:9],
            "CountryCode": (addr.get("country_code") or "")[:2],
        }
        if addr.get("state"):
            out["StateProvinceCode"] = addr["state"][:5]
        return out

    def _ups_packages(self, packages: list, origin_country: str, *, packaging_key: str) -> list:
        """Packages in the units UPS accepts for this origin, rounded UP (weight to one
        decimal, dimensions to two). The Rating API names the box type `PackagingType`,
        the Shipping API `Packaging` — the same element under two names."""
        imperial = origin_country in _UPS_IMPERIAL_ORIGINS
        weight_unit, dim_unit = ("LBS", "IN") if imperial else ("KGS", "CM")
        out = []
        for p in packages or [{}]:
            weight = (p.get("weight") or 0.0) / (_KG_PER_LB if imperial else 1.0)
            pkg = {
                packaging_key: {"Code": "02"},  # customer-supplied package
                "PackageWeight": {
                    "UnitOfMeasurement": {"Code": weight_unit},
                    "Weight": str(max(_up(weight, 1), 0.1)),
                },
            }
            if p.get("length") and p.get("width") and p.get("height"):
                factor = _CM_PER_IN if imperial else 1.0
                pkg["Dimensions"] = {
                    "UnitOfMeasurement": {"Code": dim_unit},
                    "Length": str(_up(p["length"] / factor, 2)),
                    "Width": str(_up(p["width"] / factor, 2)),
                    "Height": str(_up(p["height"] / factor, 2)),
                }
            out.append(pkg)
        return out

    def _ups_party(self, addr: dict, **extra) -> dict:
        """Shipper / ShipTo / ShipFrom. `Name` is required (35); a missing phone is left
        out for UPS to name, never replaced by a made-up number on a real label."""
        name = addr.get("company") or addr.get("name") or ""
        party = {"Name": name[:35], "Address": self._ups_address(addr)}
        if addr.get("name"):
            party["AttentionName"] = addr["name"][:35]
        if addr.get("phone"):
            party["Phone"] = {"Number": addr["phone"][:15]}
        party.update(extra)
        return party

    # The shipment's readable export reason -> UPS `ReasonForExport`.
    _UPS_EXPORT_REASONS = {"Sale": "SALE", "Gift": "GIFT", "Sample": "SAMPLE",
                           "Return": "RETURN", "Other": "SALE"}
    # UPS `TermsOfShipment` values; anything else is left for UPS's default.
    _UPS_INCOTERMS = frozenset({"CFR", "CIF", "CIP", "CPT", "DAF", "DDP", "DDU", "DEQ", "DES",
                                "EXW", "FAS", "FCA", "FOB"})

    @staticmethod
    def _ups_invoice_line_total(shipment: dict) -> dict:
        """`Shipment.InvoiceLineTotal` — required by UPS for US -> Canada / Puerto Rico and
        accepted nowhere else (whole currency units, 1 … 99999999)."""
        origin = (shipment.get("ship_from") or {}).get("country_code")
        destination = (shipment.get("ship_to") or {}).get("country_code")
        if origin != "US" or destination not in ("CA", "PR"):
            return {}
        customs = shipment.get("customs") or {}
        lines = customs.get("lines") or []
        total = sum(l["quantity"] * l["unit_value"] for l in lines) if lines else (shipment.get("total_value") or 0.0)
        return {"InvoiceLineTotal": {
            "CurrencyCode": customs.get("currency") or shipment.get("currency") or "",
            "MonetaryValue": str(min(max(math.ceil(total), 1), 99999999)),
        }}

    def _ups_international_forms(self, customs: dict, ship_to: dict) -> dict:
        """`ShipmentServiceOptions.InternationalForms`: the commercial invoice (form 01) —
        a product per line with its HS code, origin, quantity and unit value, sold to the
        receiver. UPS returns the rendered invoice (PDF) beside the label."""
        products = []
        for line in customs["lines"]:
            pieces = max(1, round(line["quantity"]))
            products.append({
                "Description": [(line["description"] or line["product"])[:35]],
                "Unit": {
                    "Number": str(pieces),
                    "Value": f"{line['quantity'] * line['unit_value'] / pieces:.2f}",
                    "UnitOfMeasurement": {"Code": "PCS"},
                },
                "CommodityCode": line["hs_code"][:15],
                "OriginCountryCode": line["origin_country"][:2],
            })
        invoice_date = (customs.get("invoice_date") or "").replace("-", "")
        forms = {
            "FormType": ["01"],
            "InvoiceNumber": (customs.get("invoice_number") or "")[:35],
            "InvoiceDate": invoice_date,
            "ReasonForExport": self._UPS_EXPORT_REASONS.get(customs.get("export_reason"), "SALE"),
            "CurrencyCode": customs.get("currency") or "",
            "Contacts": {"SoldTo": self._ups_party(ship_to)},
            "Product": products,
        }
        incoterm = (customs.get("incoterm") or "").upper()
        if incoterm in self._UPS_INCOTERMS:
            forms["TermsOfShipment"] = incoterm
        return forms

    @staticmethod
    def _ups_charge(container: dict) -> dict:
        """The NEGOTIATED total when UPS returns one (what this account pays), else the
        published total. A negotiated-rate account quoted the published price overcharges
        every customer."""
        negotiated = (container.get("NegotiatedRateCharges", {}) or {}).get("TotalCharge") or {}
        if negotiated.get("MonetaryValue"):
            return negotiated
        return (container.get("TotalCharges") or (container.get("ShipmentCharges", {}) or {})
                .get("TotalCharges") or {})

    @staticmethod
    def _ups_labels_as_one(images: list) -> tuple:
        """One label per box, as the single document a delivery stores: the GIF itself
        for one box, a multi-page PDF for several (one page per box)."""
        if len(images) == 1:
            return images[0], "GIF"
        from PIL import Image

        pages = [Image.open(io.BytesIO(base64.b64decode(img))).convert("RGB") for img in images]
        buffer = io.BytesIO()
        pages[0].save(buffer, "PDF", save_all=True, append_images=pages[1:])
        return base64.b64encode(buffer.getvalue()).decode(), "PDF"

    # ------------------------------------------------------------------ hooks
    async def get_rates(self, shipment: dict) -> list:
        if not await self._is_ups():
            return await super().get_rates(shipment)
        ship_from = shipment.get("ship_from", {}) or {}
        origin = ship_from.get("country_code") or ""
        body = {
            "RateRequest": {
                "Request": {"RequestOption": "Shop"},
                "Shipment": {
                    "Shipper": {"ShipperNumber": self.ups_account_number, "Address": self._ups_address(ship_from)},
                    "ShipTo": {"Address": self._ups_address(shipment.get("ship_to", {}) or {})},
                    "ShipFrom": {"Address": self._ups_address(ship_from)},
                    # Presence asks for the account's negotiated (contract) rates.
                    "ShipmentRatingOptions": {"NegotiatedRatesIndicator": ""},
                    "Package": self._ups_packages(shipment.get("packages", []), origin,
                                                  packaging_key="PackagingType"),
                    **self._ups_invoice_line_total(shipment),
                },
            }
        }
        data = await self._ups_request("POST", f"/api/rating/{UPS_API_VERSION}/Shop", json=body)
        rated = (data.get("RateResponse", {}) or {}).get("RatedShipment", []) or []
        if isinstance(rated, dict):
            rated = [rated]
        by_code = {s["code"]: s["name"] for s in UPS_SERVICES}
        rates = []
        for rs in rated:
            service_code = (rs.get("Service", {}) or {}).get("Code", "")
            charges = self._ups_charge(rs)
            guaranteed = (rs.get("GuaranteedDelivery", {}) or {}).get("BusinessDaysInTransit")
            rates.append(
                {
                    "service": service_code,
                    "service_name": by_code.get(service_code, f"UPS {service_code}"),
                    "price": float(charges.get("MonetaryValue") or 0.0),
                    "currency": charges.get("CurrencyCode", ""),
                    "transit_days": int(guaranteed) if guaranteed else None,
                }
            )
        return rates

    async def create_label(self, shipment: dict, service: str) -> dict:
        if not await self._is_ups():
            return await super().create_label(shipment, service)
        # Refuses (naming the products) a declaration customs could not accept.
        customs = self.customs_declaration(shipment) if self.crosses_customs_border(shipment) else None
        service_code = service or UPS_SERVICES[0]["code"]
        ship_from = shipment.get("ship_from", {}) or {}
        ship_to = shipment.get("ship_to", {}) or {}
        origin = ship_from.get("country_code") or ""
        body = {
            "ShipmentRequest": {
                # Required. `nonvalidate` still checks postcode/state; street-level
                # validation is the separate Address Validation call.
                "Request": {"RequestOption": "nonvalidate"},
                "Shipment": {
                    "Description": (shipment.get("reference") or "Goods")[:50],
                    "Shipper": self._ups_party(ship_from, ShipperNumber=self.ups_account_number),
                    "ShipTo": self._ups_party(ship_to),
                    "ShipFrom": self._ups_party(ship_from),
                    "PaymentInformation": {
                        "ShipmentCharge": [
                            {"Type": "01", "BillShipper": {"AccountNumber": self.ups_account_number}}
                        ]
                    },
                    "Service": {"Code": service_code},
                    "ShipmentRatingOptions": {"NegotiatedRatesIndicator": ""},
                    "Package": self._ups_packages(shipment.get("packages", []), origin,
                                                  packaging_key="Packaging"),
                },
                # UPS labels are raster (GIF) or thermal (ZPL/EPL/SPL) — "PDF" is NOT a
                # valid label image code. Request GIF; the label is returned base64.
                "LabelSpecification": {
                    "LabelImageFormat": {"Code": "GIF"},
                    "HTTPUserAgent": "Mozilla/4.5",
                    "LabelStockSize": {"Height": "6", "Width": "4"},
                },
            }
        }
        shipment_body = body["ShipmentRequest"]["Shipment"]
        shipment_body.update(self._ups_invoice_line_total(shipment))
        if customs:
            lines = customs["lines"]
            names = ", ".join(dict.fromkeys(l["description"] or l["product"] for l in lines))
            # Customs reads this as the goods' description, not a delivery reference.
            shipment_body["Description"] = (names or shipment_body["Description"])[:50]
            shipment_body["ShipmentServiceOptions"] = {
                "InternationalForms": self._ups_international_forms(customs, ship_to)}
        data = await self._ups_request("POST", f"/api/shipments/{UPS_API_VERSION}/ship", json=body)
        results = (data.get("ShipmentResponse", {}) or {}).get("ShipmentResults", {}) or {}
        shipment_id = results.get("ShipmentIdentificationNumber", "")
        packages = results.get("PackageResults", []) or []
        if isinstance(packages, dict):
            packages = [packages]
        tracking_number = packages[0].get("TrackingNumber", "") if packages else shipment_id
        images = [
            (pkg.get("ShippingLabel", {}) or {}).get("GraphicImage")
            for pkg in packages
            if (pkg.get("ShippingLabel", {}) or {}).get("GraphicImage")
        ]
        if not images or len(images) != len(packages):
            raise UserError(t(
                "{carrier}: UPS booked shipment {number} but did not return a label for every "
                "box. Void it on ups.com before trying again.",
                carrier=self.name, number=shipment_id or "-",
            ))
        label_data, label_format = self._ups_labels_as_one(images)
        total = self._ups_charge(results)
        form = ((results.get("Form") or {}).get("Image") or {})
        if customs and not form.get("GraphicImage"):
            raise UserError(t(
                "{carrier}: UPS booked shipment {number} but returned no commercial invoice. "
                "Print it on ups.com before the parcel is collected.",
                carrier=self.name, number=shipment_id or "-",
            ))
        return {
            "documents": [{
                "name": "commercial_invoice", "data": form["GraphicImage"],
                "format": ((form.get("ImageFormat") or {}).get("Code") or "PDF"),
            }] if form.get("GraphicImage") else [],
            "tracking_number": tracking_number,
            "label_data": label_data,
            "label_format": label_format,
            "cost": float(total.get("MonetaryValue") or 0.0),
            "currency": total.get("CurrencyCode", ""),
            "carrier_shipment_id": shipment_id,
            "tracking_url": f"https://www.ups.com/track?tracknum={tracking_number}" if tracking_number else "",
        }

    async def track_shipment(self, tracking_number: str) -> dict:
        if not await self._is_ups():
            return await super().track_shipment(tracking_number)
        data = await self._ups_request("GET", f"/api/track/v1/details/{tracking_number}")
        unknown = {"status": t("Unknown"), "checkpoints": [], "estimated_delivery": None}
        shipments = (data.get("trackResponse", {}) or {}).get("shipment", []) or []
        if not shipments:
            return unknown
        packages = shipments[0].get("package", []) or []
        if not packages:
            return unknown
        pkg = packages[0]
        # Activities come newest first.
        activities = pkg.get("activity", []) or []
        current = (pkg.get("currentStatus", {}) or {}).get("description")
        status = current or (
            (activities[0].get("status", {}) or {}).get("description") if activities else None
        ) or t("Unknown")
        checkpoints = [
            {
                "timestamp": f"{a.get('date', '')} {a.get('time', '')}".strip() or None,
                "description": (a.get("status", {}) or {}).get("description"),
                "location": ((a.get("location", {}) or {}).get("address", {}) or {}).get("city"),
            }
            for a in activities
        ]
        delivery = pkg.get("deliveryDate", []) or []
        eta = delivery[0].get("date") if delivery else None
        return {"status": status, "checkpoints": checkpoints, "estimated_delivery": eta}

    async def cancel_shipment(self, carrier_shipment_id: str) -> dict:
        if not await self._is_ups():
            return await super().cancel_shipment(carrier_shipment_id)
        try:
            data = await self._ups_request("DELETE", f"/api/shipments/{UPS_API_VERSION}/void/cancel/{carrier_shipment_id}")
        except UserError as e:
            # cancel_shipment reports its outcome; the caller decides whether to raise.
            return {"success": False, "message": str(e)}
        status = (
            (data.get("VoidShipmentResponse", {}) or {}).get("SummaryResult", {}) or {}
        ).get("Status", {}) or {}
        ok = status.get("Code") == "1"
        return {
            "success": ok,
            "message": t("UPS shipment voided.") if ok
            else t("UPS did not confirm the void."),
        }

    async def validate_address(self, address: dict) -> dict:
        if not await self._is_ups():
            return await super().validate_address(address)
        country = address.get("country_code") or ""
        if country not in _UPS_XAV_COUNTRIES:
            # UPS validates against the USPS database: anything else is not checked at all,
            # which is not the same as invalid.
            return {"valid": False, "normalized": None, "messages": [
                t("UPS checks addresses in the United States and Puerto Rico only.")]}
        body = {
            "XAVRequest": {
                "AddressKeyFormat": {
                    "AddressLine": [x for x in [address.get("street") or "", address.get("street2") or ""] if x],
                    "PoliticalDivision2": address.get("city") or "",
                    "PoliticalDivision1": address.get("state") or "",
                    "PostcodePrimaryLow": address.get("zip") or "",
                    "CountryCode": country,
                }
            }
        }
        try:
            data = await self._ups_request("POST", "/api/addressvalidation/v2/1", json=body)
        except UserError as e:
            return {"valid": False, "normalized": None, "messages": [str(e)]}
        resp = data.get("XAVResponse", {}) or {}
        valid = "ValidAddressIndicator" in resp
        candidates = resp.get("Candidate", []) or []
        if isinstance(candidates, dict):
            candidates = [candidates]
        normalized = None
        if candidates:
            akf = candidates[0].get("AddressKeyFormat", {}) or {}
            lines = akf.get("AddressLine")
            normalized = {
                "street": " ".join(lines) if isinstance(lines, list) else lines,
                "city": akf.get("PoliticalDivision2"),
                "state": akf.get("PoliticalDivision1"),
                "zip": akf.get("PostcodePrimaryLow"),
                "country_code": akf.get("CountryCode"),
            }
        if valid:
            messages = []
        elif "AmbiguousAddressIndicator" in resp:
            messages = [t("UPS found several possible matches for this address.")]
        else:
            messages = [t("UPS found no match for this address.")]
        return {"valid": bool(valid), "normalized": normalized, "messages": messages}
