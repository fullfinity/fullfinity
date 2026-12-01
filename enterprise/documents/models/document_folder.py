# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class DocumentFolder(Model):
    """A container in the document tree. Root folders act as workspaces; there is
    one self-referential hierarchy rather than a separate workspace/folder split.
    Folder-level access is granted by `access_groups` (empty = every Documents
    user); documents inherit their folder's reach."""

    _verbose_name = "Folder"
    # Show the parent-qualified path ("Legal / Contracts") everywhere a node
    # appears outside the tree so same-named folders stay distinguishable.
    _name_field = "complete_name"
    _parent_field = "parent"
    _order_by = ["complete_name ASC"]
    _track = True
    _collaborate = True
    _follow_fields = ["owner"]

    name = Char(max_length=255, required=True, description="Folder Name", translate=True)
    parent = ManyToOne(
        "DocumentFolder",
        related_name="children",
        on_delete="SET NULL",
        description="Parent Folder",
    )
    complete_name = Char(
        max_length=1024,
        calculate="compute_complete_name",
        store=True,
        description="Full Path",
    )
    company = ManyToOne(
        "Company",
        related_name="document_folders",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    owner = ManyToOne(
        "User",
        related_name="owned_document_folders",
        on_delete="SET NULL",
        description="Owner",
        default=lambda self: (env_ctx.get().user.id if env_ctx.get().user else None),
        filter="Q(groups__identifier='core_internal')",
    )
    access_groups = ManyToMany(
        "Group",
        through="FkDocumentFolderAccessGroup",
        related_name="accessible_document_folders",
        description="Restricted To",
    )
    # Stored mirror of "does this folder restrict access to specific groups" so the record
    # rules can gate visibility with a plain boolean check (reliable) rather than probing the
    # access_groups M2M for emptiness inside a rule. Empty access_groups = unrestricted.
    is_restricted = Boolean(
        calculate="compute_is_restricted",
        track=True,
        store=True,
        default=False,
        description="Restricted",
        hint="Set automatically when access is limited to specific groups.",
    )
    default_tags = ManyToMany(
        "DocumentTag",
        through="FkDocumentFolderDefaultTag",
        related_name="default_for_folders",
        description="Auto-Applied Tags",
    )
    # The customer/vendor who sees this folder in their portal ("Shared Folders"): its files
    # to download, and — when the folder allows it and Portal Uploads is on — a place to
    # upload. One contact, like every portal document (an invoice has one customer): the
    # portal's scoping, emailed links and record rules all read a single contact field, and
    # a company shares with everyone at that company. A file for two customers belongs in
    # each one's folder, never in one folder both can browse.
    portal_contact = ManyToOne(
        "Contact",
        related_name="portal_document_folders",
        on_delete="SET NULL",
        description="Shared With",
        hint="The customer or vendor who sees this folder's documents in their portal. "
        "Sharing with a company shares with everyone at it. Subfolders are shared separately.",
    )
    allow_portal_upload = Boolean(
        default=False,
        description="Allow Portal Upload",
        hint="Let the contacts it is shared with upload files into it from their portal "
        "(needs Portal Uploads turned on in Documents setup).",
    )
    # Auto-archive documents left untouched in this folder for this many days
    # (0 = keep forever). Enforced by the retention cron.
    retention_days = Integer(default=0, description="Auto-Archive After (days)")
    color = Char(max_length=20, description="Color")
    icon = Char(max_length=50, default="Folder", description="Icon")
    active = Boolean(default=True, description="Active")

    documents = OneToMany("Document", "folder", description="Documents")
    document_count = Integer(
        aggregate=Count("documents", filter=Q(active=True)),
        store=False,
        description="Documents",
    )

    async def accepts_portal_uploads(self) -> bool:
        """Whether a contact this folder is shared with may upload into it: the folder allows
        it AND the install's Portal Uploads setting is on. One answer for the page that
        offers the upload and the route that takes it."""
        if not self.allow_portal_upload:
            return False
        return bool(await get_model("Configuration").get_config("documents_allow_portal_upload"))

    @Model.calculate("name", "parent", "parent__complete_name")
    async def compute_complete_name(self):
        for record in self:
            if record.parent:
                parent_name = record.parent.complete_name or record.parent.name or ""
                record.complete_name = (
                    f"{parent_name} / {record.name}" if parent_name else record.name
                )
            else:
                record.complete_name = record.name or ""

    @Model.calculate("access_groups")
    async def compute_is_restricted(self):
        for record in self:
            record.is_restricted = bool(record.access_groups)
