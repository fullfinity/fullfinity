# SPDX-License-Identifier: Apache-2.0
"""
Portal Action Model

Defines portal document types with their list and detail views.
Similar to WindowAction but for customer-facing portal pages.
"""

from fullfinity.engine.base import *


class PortalAction(Model):
    """
    Portal action - ties together list and detail views for a portal document type.

    Similar to WindowAction but for the customer portal. Each PortalAction represents
    a document type accessible in the portal (e.g., Quotes, Invoices).
    """

    _verbose_name = "Portal Action"
    _order_by = ["sequence ASC"]

    name = Char(
        max_length=255,
        required=True,
        description="Display Name",
        hint="Name shown in portal navigation",
    )
    model = ManyToOne(
        "ModelRegistry",
        related_name="portal_actions",
        on_delete="CASCADE",
        required=True,
        description="Model",
    )
    module = Char(max_length=255, required=True)
    icon = Char(
        max_length=100,
        default="bi-file-text",
        description="Icon",
        hint="Bootstrap Icons class (e.g., bi-cart, bi-receipt)",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
        hint="Order in portal navigation",
    )
    contact_field = Char(
        max_length=100,
        default="contact",
        description="Contact Field",
        hint="Field used to filter records by logged-in contact",
    )
    audience = Selection(
        ["Company", "Person"],
        default="Company",
        required=True,
        description="Visible To",
        hint="Company: a customer sees these records for their whole company (orders, invoices). "
        "Person: only the records naming the signed-in person themselves (their own training).",
    )
    global_filter = Text(
        description="Global Filter",
        hint="Q expression to filter records (e.g., Q(type__eq='Quote'))",
    )
    list_view = ManyToOne(
        "UiView",
        related_name="portal_list_actions",
        on_delete="SET NULL",
        description="List View",
        hint="UiView with type=PortalList",
    )
    detail_view = ManyToOne(
        "UiView",
        related_name="portal_detail_actions",
        on_delete="SET NULL",
        description="Detail View",
        hint="UiView with type=PortalDetail",
    )
    groups = ManyToMany(
        "Group",
        related_name="portal_actions",
        through="FkPortalActionGroup",
        description="Access Groups",
    )
    create_url = Char(
        max_length=255,
        description="Raise New URL",
        hint=(
            "Address of the page where a customer raises a new document of this type "
            "(e.g. /portal/tickets/new). When set, the portal list page and its empty "
            "state offer a button to it. Blank — the default — means this document type "
            "is read-only in the portal: an invoice or a delivery is raised by the "
            "business, never by its customer."
        ),
    )
    create_label = Char(
        max_length=100,
        description="Raise New Label",
        hint="Caption on that button. Defaults to 'New'.",
    )
    allowed_actions = JSON(
        default=lambda self: [],
        description="Portal-callable Actions",
        hint=(
            "Allowlist of method names a portal user may invoke on this "
            "document type via /portal/<type>/<id>/action/<method>. A method "
            "not listed here cannot be called from the portal, so new model "
            "methods are not silently exposed (safe-by-default)."
        ),
    )
    always_visible = Boolean(
        default=False,
        description="Always Show",
        hint=(
            "Keep this entry in the portal navigation even when the customer has "
            "nothing of this type yet. Off by default: a card reading '0 documents' "
            "tells a customer nothing and buries the types that do have something. "
            "Turn it on for a type the customer is meant to START rather than "
            "receive — support requests being the case it exists for."
        ),
    )
    attention_filter = Text(
        description="Needs Attention When",
        hint=(
            "A filter for the documents of this type that wait on the customer — a quote to "
            "accept, an invoice due. They are listed on the portal home under Needs your "
            "attention. Leave blank when nothing of this type ever waits on them."
        ),
    )
    attention_label = Char(
        max_length=64,
        description="Attention Note",
        hint="What the attention list says about such a document, e.g. Awaiting your acceptance.",
    )
    active = Boolean(
        default=True,
        description="Active",
    )

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result


class FkPortalActionGroup(Model):
    """Through table for PortalAction groups."""

    portal_action = ManyToOne("PortalAction", related_name="action_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_portal_actions", on_delete="CASCADE")
