# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

# outbound: the transport only — each carrier resolves its host through api_base_url, which refuses a Live carrier in a copy.
import httpx

from ._shipment_helpers import crosses_customs_border as _crosses_border


class ShippingIntegration(Model):
    """Declares the provider-agnostic carrier-shipping interface on `Integration`.

    Carrier providers (shipping_dhl / shipping_fedex / shipping_ups /
    shipping_royal_mail) override these hooks, guarding with their own
    `_is_<carrier>` and delegating to `super()` for other providers — exactly
    the pattern the payment and messaging integrations use. The base returns the
    not-supported defaults / raises NotImplementedError, so rating and
    fulfilment stay safe even with no carrier installed.

    Shipment dicts passed to the hooks are provider-agnostic::

        {
          "ship_from":   <address dict>,
          "ship_to":     <address dict>,
          "packages":    [{"weight", "length", "width", "height", "value"}],
          "total_value": float,
          "currency":    str,
          "reference":   str,   # e.g. the delivery/transfer name
          "customs": {          # the goods, as customs sees them (always present)
            "required":       bool,  # origin/destination cross a customs border
            "currency":       str,   # ISO code every unit_value is in
            "invoice_number": str,   # the commercial invoice reference (order/delivery)
            "invoice_date":   str,   # ISO date
            "incoterm":       str,   # e.g. "DAP" (the order's, else DAP)
            "export_reason":  str,   # "Sale" | "Gift" | "Sample" | "Return" | "Other"
            "lines": [{"product", "description", "hs_code", "origin_country",
                       "quantity", "unit_value", "weight"}],   # weight: net kg, whole line
          },
        }

    A carrier declares `customs` when `crosses_customs_border(shipment)` says goods
    cross a border (or on any international shipment, if the carrier requires that), and
    reads it through `customs_declaration(shipment)`, which refuses — naming the product —
    a line customs could not accept.

    An address dict is
    ``{name, company, street, street2, city, state, zip, country_code, phone, email}``
    (weights in kg, dimensions in cm — the provider converts to the carrier's units).
    """

    __inherit__ = "Integration"

    # What the form's carrier-only controls key their visibility on. A `visible:` rule is
    # answered in the browser, which cannot walk a to-many relation (`provides__code`), so
    # the answer `does_provide("shipping")` gives is handed to it as a plain Boolean.
    is_shipping_carrier = Boolean(
        calculate="calc_is_shipping_carrier",
        store=False,
        description="Shipping Carrier",
        hint="Whether this integration ships parcels (declared by its module).",
    )

    @Model.calculate()
    async def calc_is_shipping_carrier(self):
        await self.fetch_related("provides")
        for record in self:
            record.is_shipping_carrier = await record.does_provide("shipping")

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """Every bundled carrier publishes a sandbox, so the Mode / Sandbox URL controls
        (declared on `Integration`) apply to every carrier."""
        await super().calc_supports_test_mode()
        await self.fetch_related("provides")
        for record in self:
            if await record.does_provide("shipping"):
                record.supports_test_mode = True

    # =========================================================================
    # Discovery helpers (mirror messaging_integration / get_payment_integrations)
    # =========================================================================
    async def available_shipping_integrations(cls):
        """Enabled shipping integrations for the active company. `enabled` is
        company_scoped, so this is already per-company.

        Elevated: which carriers the company has connected is configuration that the
        people shipping through them — a salesperson validating an address, a storekeeper
        printing a label — hold no read on."""
        with elevate():
            return await get_model("Integration").providers("shipping")

    async def shipping_integration_for(cls, integration_id=None):
        """Resolve a specific enabled shipping integration (by id), else the first."""
        integrations = await cls.available_shipping_integrations()
        if integration_id:
            for integ in integrations:
                if integ.id == integration_id:
                    return integ
            return None
        return integrations[0] if integrations else None

    # =========================================================================
    # Service catalog
    # =========================================================================
    async def enable_integration(self):
        """Enabling a carrier also stocks its service catalog.

        The services are what a shipping method is configured against, so making the
        user hunt for a separate "sync" button before the picker has anything in it
        would just be a second step with one correct answer. Providers validate their
        credentials in their own override before delegating here.
        """
        await super().enable_integration()
        if await self.supports_shipping():
            await get_model("CarrierService").sync_for(self)

    async def action_sync_carrier_services(self):
        """Re-read the carrier's service catalog (three-dot menu on the integration)."""
        if not await self.supports_shipping():
            raise UserError(t("{carrier} does not ship, so it has no services.", carrier=self.name))
        count = await get_model("CarrierService").sync_for(self)
        return {
            "type": "notify",
            "title": t("Services Updated"),
            "message": t_plural("{count} service is available from {carrier}.",
                     "{count} services are available from {carrier}.", count=count, carrier=self.name),
            "color": "green",
        }

    # =========================================================================
    # Talking to the carrier
    # =========================================================================
    async def carrier_request(self, method: str, url: str, **kwargs):
        """Call a carrier endpoint and return its parsed JSON.

        Every provider routes its HTTP through here so that a carrier saying "no"
        reaches the user as a message they can act on. Left to itself an httpx
        error is an unhandled 500: the traceback modal names `raise_for_status`
        and a URL, which tells the person who pressed Add Shipping nothing about
        the key they typed being wrong. `timeout`, `auth` and `headers` pass
        straight through to httpx.
        """
        timeout = kwargs.pop("timeout", 40.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.request(method, url, **kwargs)
                resp.raise_for_status()
                return resp.json() if resp.content else {}
        except httpx.HTTPStatusError as exc:
            raise UserError(self._carrier_error_message(exc)) from exc
        except httpx.TimeoutException as exc:
            raise UserError(
                t("{carrier} did not respond in time. Try again in a moment.", carrier=self.name)
            ) from exc
        except httpx.RequestError as exc:
            raise UserError(
                t("Could not reach {carrier}. Check this server's network access.", carrier=self.name)
            ) from exc

    def _carrier_error_message(self, exc) -> str:
        """Plain-language text for a carrier HTTP failure, with the carrier's own
        reason appended when it gave one worth reading.

        The status is what tells the user *which* thing to go fix — bad credentials
        and a bad address are the same traceback but completely different repairs.
        """
        status = exc.response.status_code
        if status in (401, 403):
            hint = t(
                "the carrier rejected these credentials. Check the API key, secret and "
                "account number on this integration, and that Shipping Mode matches them "
                "— sandbox credentials only work in Test."
            )
        elif status == 404:
            hint = t("the carrier has no record of that shipment or account.")
        elif status in (400, 422):
            hint = t(
                "the carrier rejected the shipment details. Check the sender and delivery "
                "addresses, the weights, and the selected service."
            )
        elif status == 429:
            hint = t("the carrier is rate-limiting these requests. Try again shortly.")
        elif status >= 500:
            hint = t("the carrier's service is currently failing. Try again shortly.")
        else:
            hint = t("the carrier rejected this request (HTTP {status}).", status=status)

        message = t("{carrier}: {hint}", carrier=self.name, hint=hint)
        detail = self._carrier_error_detail(exc.response)
        return f"{message}\n\n{detail}" if detail else message

    def _carrier_error_detail(self, response) -> str:
        """Pull the carrier's own explanation out of the error body.

        Carriers disagree on where they put it, so read the shapes they use and
        fall back to nothing rather than pasting a raw JSON blob into a toast.
        Providers override to reach a house-specific shape.
        """
        try:
            body = response.json()
        except ValueError:
            return ""
        if not isinstance(body, dict):
            return ""
        for key in ("detail", "message", "error_description", "title", "errorDescription"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        # A list of per-field errors: name a few rather than every one (a bad address
        # can produce dozens, and the toast has to stay readable).
        for key in ("errors", "additionalDetails", "messages"):
            values = body.get(key)
            if isinstance(values, list) and values:
                texts = []
                for item in values:
                    if isinstance(item, str):
                        texts.append(item)
                    elif isinstance(item, dict):
                        text = item.get("message") or item.get("detail") or item.get("description")
                        if text:
                            texts.append(str(text))
                if texts:
                    return summarize_list(texts, separator="; ")
        return ""

    # =========================================================================
    # Customs (shared by every carrier — one answer to "must this be declared?")
    # =========================================================================
    def crosses_customs_border(self, shipment: dict) -> bool:
        """Whether this shipment's goods must be declared to customs: different countries,
        not both inside the EU customs union."""
        return _crosses_border(
            (shipment.get("ship_from") or {}).get("country_code") or "",
            (shipment.get("ship_to") or {}).get("country_code") or "",
        )

    def customs_declaration(self, shipment: dict) -> dict:
        """The shipment's customs block, checked complete enough to book a label with.

        Every goods line needs an HS code and a country of origin — a declaration without
        them is refused at the border, or worse, accepted wrong. The refusal names the
        products, so the fix (the product form's HS Code and Country of Origin) is one step.
        """
        customs = shipment.get("customs") or {}
        lines = customs.get("lines") or []
        if not lines:
            raise UserError(t(
                "{carrier}: this shipment crosses a customs border, but it lists no goods to "
                "declare.", carrier=self.name,
            ))
        no_hs = [line["product"] for line in lines if not line.get("hs_code")]
        no_origin = [line["product"] for line in lines if not line.get("origin_country")]
        if no_hs or no_origin:
            problems = []
            if no_hs:
                problems.append(t("no HS code on {products}",
                                  products=summarize_list(sorted(set(no_hs)))))
            if no_origin:
                problems.append(t("no country of origin on {products}",
                                  products=summarize_list(sorted(set(no_origin)))))
            raise UserError(t(
                "{carrier}: this shipment must be declared to customs, and there is {problems}. "
                "Set them on the product form, then try again.",
                carrier=self.name, problems="; ".join(problems),
            ))
        if not customs.get("currency"):
            raise UserError(t("{carrier}: the customs declaration has no currency.", carrier=self.name))
        return customs

    # =========================================================================
    # Capability probes (providers override; safe base defaults)
    # =========================================================================
    async def supports_shipping(self) -> bool:
        """Whether this integration can rate/label/track shipments."""
        return False

    async def carrier_services(self) -> list:
        """Service levels this carrier offers as ``[{"code", "name"}]`` — the name
        is shown to users, the code is what `get_rates`/`create_label` key on."""
        return []

    async def supports_address_validation(self) -> bool:
        return False

    # =========================================================================
    # Core hooks (providers override; base raises NotImplementedError)
    # =========================================================================
    async def get_rates(self, shipment: dict) -> list:
        """Live rate shopping. Returns a list of
        ``{"service", "service_name", "price", "currency", "transit_days"}``."""
        raise NotImplementedError(f"{self.name}: this integration does not implement rating.")

    async def create_label(self, shipment: dict, service: str) -> dict:
        """Buy a shipping label. Returns ``{"tracking_number", "label_data" (base64),
        "label_format", "cost", "currency", "carrier_shipment_id"}``."""
        raise NotImplementedError(f"{self.name}: this integration does not implement label creation.")

    async def track_shipment(self, tracking_number: str) -> dict:
        """Fetch tracking. Returns
        ``{"status", "checkpoints": [...], "estimated_delivery"}``."""
        raise NotImplementedError(f"{self.name}: this integration does not implement tracking.")

    async def cancel_shipment(self, carrier_shipment_id: str) -> dict:
        """Void a shipment/label. Returns ``{"success": bool, "message": str}``."""
        raise NotImplementedError(f"{self.name}: this integration does not implement cancellation.")

    async def validate_address(self, address: dict) -> dict:
        """Validate/normalize an address. Returns
        ``{"valid": bool, "normalized": {...} | None, "messages": [...]}``."""
        raise NotImplementedError(f"{self.name}: this integration does not implement address validation.")
