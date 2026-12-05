# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ._pdf_overlay import FIELD_TYPES


class SignatureField(Model):
    """A field placed on the document by dragging a box over a rendered page.

    Coordinates are stored as **page fractions** (0..1, top-left origin), never
    pixels or points — that is what makes a placed field land in the same spot
    at any zoom or DPI (see `_pdf_overlay`). Each field belongs to one role; the
    signer filling that role provides its value. Text/Date land in `value_text`;
    a drawn or typed signature lands in `value_signature` (an Attachment PNG);
    a checkbox uses `value_checked`."""

    _verbose_name = "Signature Field"
    _name_field = "label"
    _order_by = ["page ASC", "id ASC"]

    # A placed field is setup, frozen with the document once it is sent — except the values
    # the signer fills in, which `submit_signature` writes on a sent request.
    _controlled_edits = [{
        "condition": "Q(request__state__in=['Sent', 'Partially Signed', 'Completed', 'Declined', 'Cancelled', 'Expired'])",
        "exclusions": ["value_text", "value_checked", "value_signature", "filled"],
    }]
    request = ManyToOne(
        "SignatureRequest",
        related_name="fields",
        required=True,
        description="Request",
        on_delete="CASCADE",
    )
    # Follows its document, so company isolation and cross-company write checks apply:
    # without it, signer names, emails and IPs, roles and placed fields of every company's
    # documents were readable to a user whose selection was one company.
    company = ManyToOne(
        "Company",
        related_name="signature_fields_company",
        description="Company",
        related_field="request__company",
        # STORED: read isolation keys on a company column, and skips a non-stored one.
        store=True,
        on_delete="SET NULL",
    )
    # Only this document's roles (see SignatureSigner.role).
    role = ManyToOne(
        "SignatureRole",
        related_name="fields",
        description="Role",
        on_delete="SET NULL",
        filter="Q(request=request)",
    )
    field_type = Selection(
        choices=FIELD_TYPES,
        default="Signature",
        required=True,
        description="Type",
    )
    page = Integer(default=0, description="Page")
    # Normalized position — fractions of the page, top-left origin.
    pos_x = Float(default=0.0, description="X")
    pos_y = Float(default=0.0, description="Y")
    width = Float(default=0.2, description="Width")
    height = Float(default=0.04, description="Height")

    required = Boolean(default=True, description="Required")
    label = Char(max_length=128, description="Label")

    # Captured value once signed. Signature/Initials store a PRIVATE PNG in the
    # filestore (File field → attachment id); Text/Date use value_text; Checkbox
    # uses value_checked. Never copied: a duplicated request copies the field's PLACEMENT
    # (its layout), but the value is one signer's answer on that request — copied, the
    # duplicate would arrive pre-signed.
    value_text = Text(description="Value", clone=False)
    value_checked = Boolean(default=False, description="Checked", clone=False)
    value_signature = File(description="Signature Image", clone=False)
    filled = Boolean(default=False, description="Filled", clone=False)
