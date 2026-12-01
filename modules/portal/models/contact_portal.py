# SPDX-License-Identifier: Apache-2.0
"""
Contact Portal Extension

Adds portal-specific fields to the Contact model.
"""

from fullfinity.engine.base import *


class ContactPortal(Model):
    """Extension of Contact to add portal-specific fields."""

    __inherit__ = "Contact"

    portal_access_enabled = Boolean(
        default=False,
        description="Portal Access",
        hint="Allow this contact to access the customer portal",
    )
    portal_last_login = Datetime(
        description="Last Portal Login",
        clone=False,
    )
