# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class GoogleIntegration(Model):
    """Extends Integration with the one Google Cloud OAuth app this deployment uses.

    One app covers both capabilities: mail authenticates SMTP/IMAP with it, and each user's
    calendar authorizes against it too. They ask for different scopes and hold different
    tokens, but there is a single client to register and a single pair of credentials to
    paste — which is why mail and calendar are one module rather than two.

    Install-wide, not company_scoped: one Google app serves every company's mailboxes, and
    the background send/refresh path must read these without a company in context. The
    per-mailbox and per-user tokens live on the records they belong to, never here.
    """

    _verbose_name = "Google Integration"
    __inherit__ = "Integration"

    google_client_id = Char(
        max_length=255,
        description="Client ID",
        hint="The OAuth 2.0 Client ID (type Web application) from your Google Cloud project. Add this server's /gmail_mail_auth and /google_auth addresses as authorized redirect URIs, and set the consent screen to Internal (Google Workspace) or publish it to Production — in Testing, Google expires connections after 7 days.",
    )
    google_client_secret = Encrypted(
        description="Client Secret",
        hint="The OAuth 2.0 Client Secret from the same Google Cloud credential.",
    )

    @Model.calculate()
    async def calc_supports_enable(self):
        # Configured by connecting a mailbox or a calendar, not by a switch — nothing reads
        # `enabled` for this provider, so Enable would toggle a value with no effect.
        await super().calc_supports_enable()
        for record in self:
            if record.identifier == "integration_google":
                record.supports_enable = False
