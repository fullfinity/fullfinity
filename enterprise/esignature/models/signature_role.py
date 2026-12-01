# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# Default colour swatches (hex) — a role gets the next one automatically, and the
# form exposes these as a ColorInput's presets. Restrained, non-green, on-brand.
_ROLE_PALETTE = ["#4f46e5", "#2563eb", "#7c3aed", "#b45309",
                 "#e11d48", "#475569", "#c026d3", "#0284c7"]


class SignatureRole(Model):
    """A named party slot on a request — "Customer", "Employee", "Witness".
    Every field is assigned to a role, and every signer fills exactly one role.
    Roles are request-scoped (not a global config model) so a saved template
    carries its own role set and cloning a request clones its roles verbatim."""

    _verbose_name = "Signature Role"
    _name_field = "name"
    _order_by = ["sequence ASC", "id ASC"]

    # A role is part of the document's setup: frozen with it once the document is sent.
    _controlled_edits = [{
        "condition": "Q(request__state__in=['Sent', 'Partially Signed', 'Completed', 'Declined', 'Cancelled', 'Expired'])",
        "exclusions": [],
    }]
    request = ManyToOne(
        "SignatureRequest",
        related_name="roles",
        required=True,
        description="Request",
        on_delete="CASCADE",
    )
    # Follows its document, so company isolation and cross-company write checks apply:
    # without it, signer names, emails and IPs, roles and placed fields of every company's
    # documents were readable to a user whose selection was one company.
    company = ManyToOne(
        "Company",
        related_name="signature_roles_company",
        description="Company",
        related_field="request__company",
        # STORED: read isolation keys on a company column, and skips a non-stored one.
        store=True,
        on_delete="SET NULL",
    )
    name = Char(max_length=64, required=True, description="Role")
    sequence = Integer(default=1, description="Order")
    # Hex colour used to tint a role's fields consistently across pages. Assigned
    # automatically (cycling the palette by how many roles the request already has);
    # the form surfaces it as a ColorInput swatch picker, never free text.
    color = Char(max_length=16, default="#4f46e5", description="Colour")

    fields = OneToMany("SignatureField", related_name="role")
    signers = OneToMany("SignatureSigner", related_name="role")

    async def create(cls, records):
        for vals in records:
            if not vals.get("color") and vals.get("request"):
                request = vals["request"]
                request_id = request.id if isinstance(request, Model) else request
                existing = await get_model("SignatureRole").filter(request=request_id).count()
                vals["color"] = _ROLE_PALETTE[existing % len(_ROLE_PALETTE)]
        return await super().create(records)
