# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from fullfinity.enterprise.einvoice.models._cii import build_cii, FACTURX_EN16931_GUIDELINE_ID

_PROFILE = "Factur-X (France)"


class FacturXDocument(Model):
    _verbose_name = "Factur-X Document"
    __inherit__ = "FinancialDocument"
    _selection_add = {"einvoice_profile": [_PROFILE]}

    async def _einvoice_customization_id(self):
        if self.einvoice_profile == _PROFILE:
            return FACTURX_EN16931_GUIDELINE_ID
        return await super()._einvoice_customization_id()

    async def _einvoice_render(self):
        # Factur-X is CII syntax (not UBL) — build the Cross Industry Invoice instead.
        if self.einvoice_profile == _PROFILE:
            cii = await build_cii(self)
            return cii.decode("utf-8"), _PROFILE
        return await super()._einvoice_render()

    async def _einvoice_hybrid_level(self):
        if self.einvoice_profile == _PROFILE:
            return "EN 16931"
        return await super()._einvoice_hybrid_level()

    async def _einvoice_profile_validation(self):
        errors = await super()._einvoice_profile_validation()
        if self.einvoice_profile != _PROFILE:
            return errors
        await self.fetch_related("company", "company__country")
        company = self.company
        # A French seller is identified by its SIRET (kept in the company registry field).
        if company and company.country and company.country.iso_alpha_2() == "FR" and not company.company_registry:
            errors.append(t("Factur-X: the seller SIRET is required for a French seller — set the Company Registry."))
        # Payment means for the hybrid document.
        if not (company and company.iban):
            errors.append(t("Factur-X: a company IBAN is required for the payment means."))
        return errors
