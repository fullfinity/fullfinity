# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from fullfinity.enterprise.einvoice.models._cii import build_cii, FACTURX_EN16931_GUIDELINE_ID

from ._br_de import xrechnung_errors

# XRechnung 3.0 is an EN 16931 CIUS carried by either syntax EN 16931 binds to: UBL (the Peppol
# BIS layout) or CII. Its specification identifier (BT-24) is the one the KoSIT validator
# configuration matches a document by; any other is "no scenario" and rejected.
XRECHNUNG_CUSTOMIZATION_ID = "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0"
_PROFILE = "XRechnung 3.0"
_PROFILE_CII = "XRechnung 3.0 (CII)"
# ZUGFeRD 2.x, EN 16931 profile: the hybrid PDF German B2B invoicing accepts — the same
# specification as Factur-X, so the same CII and the same PDF/A-3 envelope.
_PROFILE_ZUGFERD = "ZUGFeRD (EN 16931)"
_XRECHNUNG_PROFILES = (_PROFILE, _PROFILE_CII)
_CII_PROFILES = (_PROFILE_CII, _PROFILE_ZUGFERD)


class XRechnungDocument(Model):
    _verbose_name = "XRechnung Document"
    __inherit__ = "FinancialDocument"
    _selection_add = {"einvoice_profile": [_PROFILE, _PROFILE_CII, _PROFILE_ZUGFERD]}

    async def _einvoice_customization_id(self):
        if self.einvoice_profile in _XRECHNUNG_PROFILES:
            return XRECHNUNG_CUSTOMIZATION_ID
        if self.einvoice_profile == _PROFILE_ZUGFERD:
            return FACTURX_EN16931_GUIDELINE_ID
        return await super()._einvoice_customization_id()

    async def _einvoice_render(self):
        if self.einvoice_profile in _CII_PROFILES:
            cii = await build_cii(self)
            return cii.decode("utf-8"), self.einvoice_profile
        return await super()._einvoice_render()

    async def _einvoice_hybrid_level(self):
        if self.einvoice_profile == _PROFILE_ZUGFERD:
            return "EN 16931"
        return await super()._einvoice_hybrid_level()

    async def _einvoice_profile_validation(self):
        errors = await super()._einvoice_profile_validation()
        if self.einvoice_profile not in _XRECHNUNG_PROFILES:
            return errors
        # The BR-DE rules the user's data decides — see `_br_de` for every rule and how it
        # is met (by the generator, or by this check).
        return errors + await xrechnung_errors(self)
