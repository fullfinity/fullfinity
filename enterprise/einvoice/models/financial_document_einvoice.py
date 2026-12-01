# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import datetime, timezone

from ._ubl import build_ubl, DOC_FORMAT, CUSTOMIZATION_ID
from ._hybrid_pdf import render_hybrid_pdf
from ._validation import validate_document

# E-invoicing applies to the documents this company ISSUES as the seller: customer invoices
# and the credit notes that correct them. A "Debit Note" here is the purchase-side refund
# raised against a vendor bill — the vendor is the seller of that supply, so it is theirs to
# issue the legal document (a credit note); sending ours as a seller's 383 debit note would
# claim the opposite of what it books.
_EINVOICE_TYPES = ("Customer Invoice", "Credit Note")
# States in which the legal document has left this system. From here on it can neither be
# rebuilt nor sent again — a second transmission under the same number is a duplicate
# invoice, and a rebuilt one says something the recipient never received. A correction is a
# credit note. "Rejected" is not here: a rejected document was never accepted, so fixing it
# and sending it again is the legal flow.
_TRANSMITTED_STATES = ("Sent", "Delivered")


class FinancialDocumentEInvoice(Model):
    _verbose_name = "Financial Document (E-Invoice)"
    __inherit__ = "FinancialDocument"

    einvoice_state = Selection(
        choices=["Not Generated", "Generated", "Sent", "Delivered", "Rejected"],
        default="Not Generated",
        max_length=20,
        description="E-Invoice Status",
        clone=False,
    )
    # The document profile. Base ships Peppol BIS Billing 3.0; national-profile modules
    # (e.g. l10n_de_einvoice for XRechnung) extend the choices via _selection_add.
    einvoice_profile = Selection(
        choices=["Peppol BIS Billing 3.0"],
        default="Peppol BIS Billing 3.0",
        max_length=48,
        description="E-Invoice Profile",
        hint="The standard/national profile to generate. Peppol BIS reaches the whole network.",
    )
    einvoice_format = Char(max_length=64, description="E-Invoice Format", clone=False)
    einvoice_xml = Text(description="E-Invoice XML", clone=False)
    einvoice_message_id = Char(max_length=128, description="Access Point Message ID", clone=False)
    einvoice_error = Text(description="E-Invoice Errors", clone=False)
    einvoice_sent_date = Datetime(description="E-Invoice Sent On", clone=False)
    # Which Access Point carried it: its status is asked of that one, even after the company
    # has moved to another provider.
    einvoice_provider = ManyToOne(
        "Integration",
        related_name="einvoice_documents",
        on_delete="SET NULL",
        description="Access Point",
        clone=False,
    )

    # Whether an Access Point is enabled for this document's company. Send E-Invoice is shown
    # only then: with no provider it can do nothing but raise, and none ships today — an
    # always-visible button that always fails is a feature the product does not have.
    einvoice_can_send = Boolean(
        calculate="calc_einvoice_can_send",
        store=False,
        description="Can Send E-Invoice",
    )

    @Model.calculate()
    async def calc_einvoice_can_send(self):
        """One provider lookup per distinct company on the page, not per row."""
        Integration = get_model("Integration")
        by_company = {}
        for company_id in {record.company_id for record in self}:
            with as_company(company_id):
                by_company[company_id] = bool(await Integration.resolve_einvoice_provider())
        for record in self:
            record.einvoice_can_send = by_company.get(record.company_id, False)

    # Whether the document's profile is a hybrid PDF (Factur-X / ZUGFeRD) — drives the
    # Download E-Invoice PDF button.
    einvoice_hybrid = Boolean(
        calculate="calc_einvoice_hybrid",
        store=False,
        description="Hybrid PDF Profile",
    )

    @Model.calculate("einvoice_profile")
    async def calc_einvoice_hybrid(self):
        for record in self:
            record.einvoice_hybrid = bool(await record._einvoice_hybrid_level())

    def _assert_einvoiceable(self):
        if self.type not in _EINVOICE_TYPES:
            raise UserError(t("E-invoicing applies to customer invoices and credit/debit notes only."))
        if self.state != "Posted":
            raise UserError(t("Post the invoice before generating its e-invoice."))

    def _assert_not_transmitted(self):
        if self.einvoice_state in _TRANSMITTED_STATES:
            raise UserError(
                t(
                    "This e-invoice has already been transmitted, so it cannot be generated or "
                    "sent again. Issue a credit note to correct it."
                )
            )

    async def cancel(self):
        """A transmitted e-invoice is a legal document the recipient (and, for clearance
        regimes, the tax authority) already holds; cancelling only our copy would leave the
        books saying the sale never happened while the issued invoice stands. Its correction
        is a credit note. An e-invoice that never left (Generated, Rejected) is discarded with
        the document, so a reset and re-post builds a fresh one from what is then posted
        instead of transmitting the stale XML."""
        if self.type in _EINVOICE_TYPES and self.einvoice_state in _TRANSMITTED_STATES:
            raise UserError(
                t(
                    "{number} was transmitted as an e-invoice and cannot be cancelled. "
                    "Issue a credit note to reverse it.",
                    number=self.number or self.display_name,
                )
            )
        result = await super().cancel()
        if self.einvoice_state != "Not Generated" or self.einvoice_xml:
            await self.update(
                einvoice_state="Not Generated",
                einvoice_xml=None,
                einvoice_format=None,
                einvoice_message_id=None,
                einvoice_error=None,
            )
        return result

    async def _einvoice_customization_id(self):
        """The UBL cbc:CustomizationID for this document's profile. Base = Peppol BIS Billing
        3.0; national-profile modules override per `einvoice_profile` (via __inherit__ + super)."""
        return CUSTOMIZATION_ID

    async def _einvoice_profile_validation(self):
        """Profile-specific rule checks on top of the core EN 16931 set. Base = none;
        national-profile modules override to add their national rules (e.g. BR-DE for XRechnung)."""
        return []

    async def _einvoice_augment_ubl(self, root):
        """Hook for national profiles to inject/adjust UBL elements on the built document
        (e.g. an identifier a national scheme requires). Base = no-op. `root` is the lxml Invoice
        element; mutate it in place. Called by build_ubl before serialization, so it applies
        whether the UBL is stored or transmitted via an Access Point."""
        return None

    async def _einvoice_render(self):
        """Produce the stored/transmittable document for this profile as ``(xml_text, format)``.
        Base = Peppol BIS UBL. A CII-syntax profile (e.g. Factur-X) overrides this to build CII
        instead — the XML syntax differs, so it's a render hook, not just a CustomizationID."""
        xml_bytes = await build_ubl(self)
        return xml_bytes.decode("utf-8"), (self.einvoice_profile or DOC_FORMAT)

    async def _einvoice_hybrid_level(self):
        """The Factur-X / ZUGFeRD conformance level (`fx:ConformanceLevel`, e.g. "EN 16931")
        when this document's profile is delivered as a hybrid PDF, else None. Base = none; a
        hybrid profile's module answers for its own profile (via __inherit__ + super)."""
        return None

    async def _einvoice_hybrid_pdf(self):
        """The hybrid PDF of this document — its printed invoice as PDF/A-3 with the profile's
        XML inside — or None when its profile has none. Carries the stored e-invoice once one
        was generated (what was sent is what the PDF holds); before that, a freshly built one,
        refused while the document fails the rules."""
        level = await self._einvoice_hybrid_level()
        if not level:
            return None
        self._assert_einvoiceable()
        if self.einvoice_state != "Not Generated" and self.einvoice_xml:
            xml_bytes = self.einvoice_xml.encode("utf-8")
        else:
            errors = await self._einvoice_all_errors()
            if errors:
                raise UserError(
                    t(
                        "Cannot build the e-invoice PDF — fix these first:\n{errors}",
                        errors=summarize_list(errors, limit=5, separator="\n"),
                    )
                )
            xml_text, _fmt = await self._einvoice_render()
            xml_bytes = xml_text.encode("utf-8")
        return await render_hybrid_pdf(self, xml_bytes, level)

    async def action_download_einvoice_pdf(self):
        """Open the hybrid PDF (the invoice PDF with its e-invoice XML inside)."""
        self._assert_einvoiceable()
        if not await self._einvoice_hybrid_level():
            raise UserError(t("This document's e-invoice profile is not delivered as a PDF."))
        return {"type": "url", "url": f"/einvoice/pdf/{self.id}", "target": "new"}

    async def _einvoice_all_errors(self):
        """Core EN 16931 rules + the active profile's national rules."""
        return await validate_document(self) + await self._einvoice_profile_validation()

    async def action_validate_einvoice(self):
        """Check the invoice against the core EN 16931 / Peppol rules (plus profile rules) and
        surface anything to fix."""
        self._assert_einvoiceable()
        errors = await self._einvoice_all_errors()
        if errors:
            # The full list goes on the record; the toast names the first few and counts
            # the rest, so a document failing thirty rules stays readable. Reported, not
            # raised: a raise rolls the request back, and the list written on the record
            # with it — the one place the whole list was meant to stay.
            await self.update(einvoice_error="\n".join(errors))
            return {
                "type": "notify",
                "color": "red",
                "message": t("E-invoice not valid yet:\n{errors}", errors=summarize_list(errors, limit=5, separator="\n")),
            }
        await self.update(einvoice_error=None)
        return {"type": "notify", "message": t("E-invoice passes the {profile} rules.", profile=self.einvoice_profile)}

    async def action_generate_einvoice(self):
        """Validate, then build and store the UBL for this invoice's profile."""
        failure = await self._generate_einvoice()
        if failure:
            return failure
        return {"type": "notify", "message": t("E-invoice generated.")}

    async def _generate_einvoice(self):
        """Build and store the document, or record why it can't be built. Returns None on
        success, else the notify result naming the failures.

        A failed rule check is REPORTED, never raised: the failures are written to
        `einvoice_error` so they stay on the invoice, and a raise would roll the request
        back and take that write with it — the error list the user is told to read would
        never have been saved."""
        self._assert_einvoiceable()
        self._assert_not_transmitted()
        errors = await self._einvoice_all_errors()
        if errors:
            await self.update(einvoice_error="\n".join(errors))
            return {
                "type": "notify",
                "color": "red",
                "message": t(
                    "Cannot generate — fix these first:\n{errors}",
                    errors=summarize_list(errors, limit=5, separator="\n"),
                ),
            }
        xml_text, fmt = await self._einvoice_render()
        await self.update(
            einvoice_xml=xml_text,
            einvoice_format=fmt,
            einvoice_state="Generated",
            einvoice_error=None,
        )
        return None

    async def action_send_einvoice(self):
        """Transmit through the configured Access Point provider (Corner 2)."""
        self._assert_einvoiceable()
        self._assert_not_transmitted()
        # Always rebuilt right before it leaves: a stored draft can predate a fix to the
        # buyer's endpoint or the company's identity (a Rejected one usually does), and what
        # is transmitted must be what is stored.
        failure = await self._generate_einvoice()
        if failure:
            return failure
        await self.fetch_related("company")  # refresh after update

        # Resolve the provider AND its company_scoped credentials against THIS invoice's
        # company: each company may plug in its own access point account (own API key,
        # entity, even a different provider). `as_company` is the verb for acting on a
        # company you were handed — it loads that company's enabled flag + credentials and
        # makes it the acting company, so nothing the transmit resolves falls back to the
        # sender's own company. A falsy id is a no-op, so an unscoped document needs no branch.
        with as_company(self.company_id):
            provider = await get_model("Integration").resolve_einvoice_provider()
            if not provider:
                raise UserError(
                    t("No e-invoicing Access Point is configured. Install and enable a provider integration first.")
                )
            # Transmitting files the invoice with the tax network, which cannot be taken back.
            # Asked here rather than left to each provider, because there is no provider to
            # forget: a future Access Point inherits it. A sandbox Access Point still works.
            if provider.integration_mode == "Live":
                await provider.refuse_unless_live()
            xml_bytes = (self.einvoice_xml or "").encode("utf-8")
            try:
                result = await provider.send_einvoice(self, xml_bytes, self.einvoice_format or DOC_FORMAT)
            except NotImplementedError as e:
                raise UserError(t("The configured provider cannot transmit e-invoices: {error}", error=str(e)))

        await self.update(
            einvoice_state=result.get("state", "Sent"),
            einvoice_message_id=result.get("message_id"),
            einvoice_sent_date=datetime.now(timezone.utc),
            einvoice_provider=provider.id,
            einvoice_error=None,
        )
        return {"type": "notify", "message": t("E-invoice transmitted.")}

    async def cron_poll_einvoice_status(cls):
        """Scheduled: ask the Access Point what became of every e-invoice still in flight,
        so Sent moves on to Delivered or Rejected without anyone opening the document.

        Each document is asked of the provider that SENT it (a company that later switched
        Access Point still has its earlier invoices with the old one), for its own company
        — that provider's credentials are company-scoped — and in its own savepoint, so one
        provider being down or one odd answer leaves the rest of the run intact."""
        in_flight = await cls.filter(
            Q(einvoice_state="Sent")
            & Q(einvoice_message_id__isnull=False)
            & Q(type__in=list(_EINVOICE_TYPES))
        ).all()
        for document_id, company_id in [(d.id, d.company_id) for d in in_flight]:
            try:
                with as_company(company_id):
                    async with savepoint():
                        document = await cls.filter(id=document_id).first()
                        await document._poll_einvoice_status()
            except NotImplementedError:
                continue  # this provider has no status endpoint; the state stays as sent
            except Exception:
                logger.exception("e-invoice status poll failed for document %s", document_id)

    async def _poll_einvoice_status(self):
        await self.fetch_related("einvoice_provider")
        provider = self.einvoice_provider or await get_model("Integration").resolve_einvoice_provider()
        if not provider:
            return
        status = await provider.fetch_einvoice_status(self.einvoice_message_id)
        state = status.get("state")
        if state == "Delivered":
            await self.update(einvoice_state="Delivered", einvoice_error=None)
        elif state == "Rejected":
            # The legal document was refused, so it was never issued: the reason goes on the
            # record, and the invoice can be corrected and sent again.
            await self.update(
                einvoice_state="Rejected",
                einvoice_error=status.get("detail") or t("The Access Point rejected this e-invoice."),
            )
