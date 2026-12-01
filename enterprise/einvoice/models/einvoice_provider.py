# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class EInvoiceProvider(Model):
    """The provider-agnostic e-invoicing transmission interface, declared on `Integration`.

    Access Point providers (a Tier-2 provider module) override these
    hooks — guarding with their own `_is_<provider>` and delegating to `super()` for other
    providers, exactly the pattern the payment / shipping / messaging integrations use. The
    base raises NotImplementedError, so an invoice can always be *generated* and *validated*
    locally even with no Access Point connected; only transmission needs a provider.

    Corners of the Peppol 4-corner model: this app is Corner 1 (sender); the provider is
    Corner 2 (the Access Point) and handles AS4 transport + SMP/SML discovery to Corner 3/4.
    """

    __inherit__ = "Integration"

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """Access Points run a test network alongside the live one, so the Mode / Sandbox URL
        controls (declared on `Integration`) apply to every e-invoicing provider."""
        await super().calc_supports_test_mode()
        await self.fetch_related("provides")
        for record in self:
            if await record.does_provide("e_invoicing"):
                record.supports_test_mode = True

    async def send_einvoice(self, document, xml_bytes: bytes, doc_format: str) -> dict:
        """Transmit a generated e-invoice. Returns ``{"message_id": str, "state": str}``
        where state is one of the FinancialDocument einvoice states (Sent/Delivered/Rejected).

        `document` is the FinancialDocument; `xml_bytes` the serialised UBL; `doc_format`
        the profile identifier (e.g. 'Peppol BIS Billing 3.0')."""
        raise NotImplementedError(f"{self.name}: this integration does not implement e-invoice transmission.")

    async def fetch_einvoice_status(self, message_id: str) -> dict:
        """Poll the delivery status of a previously-sent document.
        Returns ``{"state": str, "detail": str}``."""
        raise NotImplementedError(f"{self.name}: this integration does not implement status polling.")

    async def validate_einvoice(self, xml_bytes: bytes, doc_format: str) -> dict:
        """Optional provider-side Schematron validation. Returns
        ``{"valid": bool, "errors": [str]}``. Providers that expose a validation endpoint
        override this; otherwise local validation (einvoice._validation) is authoritative."""
        raise NotImplementedError(f"{self.name}: this integration does not implement validation.")

    async def receive_einvoices(self) -> list:
        """Inbound (Corner 4): fetch e-invoices delivered to us via the Access Point.
        Returns a list of ``{"message_id", "xml", "sender", "received_at"}`` dicts."""
        raise NotImplementedError(f"{self.name}: this integration does not implement inbound receipt.")

    async def resolve_einvoice_provider(cls):
        """The enabled e-invoicing Access Point integration, or None. Corner-2 resolution:
        a document is transmittable only when one is configured and enabled. An Access Point
        module declares `provides: [e_invoicing]` in its manifest."""
        providers = await get_model("Integration").providers("e_invoicing")
        return providers[0] if providers else None
