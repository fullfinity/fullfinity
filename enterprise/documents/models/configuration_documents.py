# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationDocuments(Model):
    """Extends Configuration with Documents settings."""

    __inherit__ = "Configuration"

    documents_max_upload_mb = Integer(
        default=50,
        description="Max Upload Size (MB)",
        hint="Reject uploads larger than this. Set to 0 to allow any size.",
        company_scoped=True,
        groups=["documents_manager"],
    )

    # === Features (standalone capability toggles) ===
    documents_allow_portal_upload = Boolean(
        default=False,
        description="Portal Uploads",
        hint="Let signed-in customers upload documents into folders shared with them via the portal.",
        groups=["documents_manager"],
    )
