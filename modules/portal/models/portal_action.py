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
    active = Boolean(
        default=True,
        description="Active",
    )


class FkPortalActionGroup(Model):
    """Through table for PortalAction groups."""

    portal_action = ManyToOne("PortalAction", related_name="action_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_portal_actions", on_delete="CASCADE")
