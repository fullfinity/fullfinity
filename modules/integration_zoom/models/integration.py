# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ZoomIntegration(Model):
    """Extends Integration with the one Zoom app this deployment uses.

    Install-wide, not company_scoped: one Zoom app serves every company, and each person
    authorizes it for their own Zoom account. Their tokens live on their User, never here.
    """

    _verbose_name = "Zoom Integration"
    __inherit__ = "Integration"

    zoom_client_id = Char(
        max_length=255,
        description="Zoom Client ID",
        hint="From a General app (user-managed) in the Zoom App Marketplace. Add this server's "
        "/zoom_auth address as its OAuth redirect URL, and give it the scopes to create, update "
        "and delete the user's own meetings and to read the user's own profile.",
    )
    zoom_client_secret = Encrypted(
        description="Zoom Client Secret",
        hint="The Client Secret from the same Zoom app.",
    )
    zoom_webhook_secret = Encrypted(
        description="Zoom Secret Token",
        hint="The app's webhook Secret Token. Zoom signs its deauthorization notice with it — "
        "sent to this server's /zoom/deauthorize address when someone removes the app — and "
        "their connection is then forgotten here.",
    )

    @Model.calculate()
    async def calc_supports_enable(self):
        # Configured by each person connecting their own Zoom account, not by a switch —
        # nothing reads `enabled` for this provider, so Enable would toggle a value with no effect.
        await super().calc_supports_enable()
        for record in self:
            if record.identifier == "integration_zoom":
                record.supports_enable = False
