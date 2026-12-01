# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid

from fullfinity.engine.base import *


class SignatureSigner(Model):
    """One person on a request, filling one role. Holds the per-signer access
    token that authenticates the public signing page (no login), the signing
    order for sequential flows, and the captured audit facts (when/where signed)."""

    _verbose_name = "Signer"
    _name_field = "name"
    _order_by = ["signing_order ASC", "id ASC"]

    # Freeze a signed/declined signer — the captured audit facts (signed_at, signed_ip,
    # user_agent, consent, auth method) are legal e-signature evidence and must be
    # immutable once recorded. Only `state` stays writable; the sign/decline step writes
    # every evidence/timestamp field in the SAME update that flips state (evaluated
    # against the pre-flip Viewed/Sent state, not yet frozen), so those need no
    # exclusion — nothing rewrites a signer after it reaches Signed/Declined.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Signed', 'Declined'])",
    }]

    request = ManyToOne(
        "SignatureRequest",
        related_name="signers",
        required=True,
        description="Request",
        on_delete="CASCADE",
    )
    # Follows its document, so company isolation and cross-company write checks apply:
    # without it, signer names, emails and IPs, roles and placed fields of every company's
    # documents were readable to a user whose selection was one company.
    company = ManyToOne(
        "Company",
        related_name="signature_signers_company",
        description="Company",
        related_field="request__company",
        # STORED: read isolation keys on a company column, and skips a non-stored one.
        store=True,
        on_delete="SET NULL",
    )
    # A role belongs to ONE document, so the picker offers that document's roles only —
    # unscoped it listed every document's "Company", and a signer put on another
    # document's role left this one's role with nobody to fill it.
    role = ManyToOne(
        "SignatureRole",
        related_name="signers",
        description="Role",
        on_delete="SET NULL",
        filter="Q(request=_parent.id)",
    )
    contact = ManyToOne(
        "Contact",
        related_name="signature_signers",
        description="Contact",
        on_delete="SET NULL",
    )
    name = Char(
        max_length=255, required=True, calculate="compute_from_contact", store=True, readonly=False,
        description="Name",
    )
    email = Char(
        max_length=255, required=True, calculate="compute_from_contact", store=True, readonly=False,
        description="Email",
    )

    # Sequential signing: lower order signs first. Ignored when the request is
    # "All at once".
    signing_order = Integer(default=1, description="Order")

    state = Selection(
        choices=["Pending", "Sent", "Viewed", "Signed", "Declined"],
        default="Pending",
        description="Status",
    )
    # Authenticates the public /sign/<token> page. Opaque, unguessable, unique.
    access_token = Char(max_length=64, index=True, description="Access Token")

    sent_at = Datetime(description="Sent")
    # When the last reminder went out — automatic reminders are spaced from it (or from
    # `sent_at` before the first one) by the company's Reminder Cadence.
    reminded_at = Datetime(description="Last Reminded")
    viewed_at = Datetime(description="First Viewed")
    signed_at = Datetime(description="Signed")
    signed_ip = Char(max_length=64, description="Signed From IP")
    decline_reason = Text(description="Decline Reason")

    # Authenticity evidence captured at signing (surfaced on the completion cert).
    auth_method = Selection(
        choices=["Email link", "Email OTP"],
        default="Email link",
        description="Authentication",
    )
    otp_verified = Boolean(default=False, description="Email Verified")
    consent_text = Text(description="Consent Statement")
    consented_at = Datetime(description="Consented At")
    user_agent = Char(max_length=512, description="Browser")

    @Model.calculate("contact")
    async def compute_from_contact(self):
        """The signer's name and email come from the contact picked, on every path — the form
        (a signer picked in the grid shows them before it is saved), the API and code. Typed
        values stand until the contact changes; a contact with no email keeps the one typed."""
        await self.fetch_related("contact")
        for signer in self:
            contact = signer.contact
            signer.name = contact.name if contact else signer.name
            signer.email = contact.email if contact and contact.email else signer.email

    @Model.validate("role", "request")
    async def validate_role_is_this_documents(self):
        """The picker's scope is an affordance; this is the rule. A signer whose role is
        another document's would get no fields to fill on the signing page."""
        if not self.role_id or not self.request_id:
            return
        await self.fetch_related("role")
        if self.role and self.role.request_id != self.request_id:
            raise ValidationError(t(
                "The role '{role}' belongs to another document. Pick one of this document's roles.",
                role=self.role.name,
            ))

    async def create(cls, records):
        for vals in records:
            if not vals.get("access_token"):
                vals["access_token"] = uuid.uuid4().hex
        return await super().create(records)
