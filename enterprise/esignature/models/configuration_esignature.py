# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationEsignature(Model):
    """Extends Configuration with e-signature settings."""

    __inherit__ = "Configuration"

    esignature_default_expiration_days = Integer(
        default=30,
        description="Default Validity (days)",
        hint="A new request's expiration date defaults this many days out. Signers can no longer act once it lapses.",
        company_scoped=True, groups=["esignature_manager"],
    )
    esignature_reminder_days = Integer(
        default=3,
        description="Reminder Cadence (days)",
        hint="How often to re-email signers who have not yet signed. Set to 0 to disable automatic reminders.",
        company_scoped=True, groups=["esignature_manager"],
    )
    esignature_consent_text = Text(
        default="I agree that my electronic signature is the legal equivalent of my handwritten signature.",
        description="Consent Statement",
        hint="Shown to signers on the signing page; they must accept it before signing.",
        company_scoped=True, groups=["esignature_manager"],
    )

    # === Features (standalone capability toggle) ===
    esignature_require_otp = Boolean(
        default=False,
        description="Verify Signer Email (OTP)",
        hint="Require each signer to enter a one-time code emailed to them before they can sign — a stronger authentication than the signing link alone.",
        groups=["esignature_manager"],
    )
