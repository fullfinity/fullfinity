# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class MicrosoftIntegration(Model):
    """Extends Integration with the Microsoft 365 (Azure AD) OAuth client-app credentials.

    One Azure app registration per deployment authorizes every company's mailboxes; the
    credentials are install-wide (not company_scoped) so the background send/refresh path
    reads them without a company context. Per-mailbox tokens live on the mail-server records."""

    _verbose_name = "Microsoft 365 Integration"
    __inherit__ = "Integration"

    microsoft_client_id = Char(
        max_length=255,
        description="Application (Client) ID",
        hint="The Application (client) ID of your Microsoft Entra app registration. Add this server's /microsoft_mail_auth and /microsoft_calendar_auth addresses as Web redirect URIs.",
    )
    microsoft_client_secret = Encrypted(
        description="Client Secret",
        hint="A client secret value from the Azure app registration's Certificates & secrets.",
    )
    microsoft_tenant = Char(
        max_length=255,
        default="common",
        description="Directory (Tenant) ID",
        hint="Your directory (tenant) ID. 'common' also lets accounts from other organisations sign in, which Microsoft only allows for an app with a verified publisher.",
    )

    @Model.calculate()
    async def calc_supports_enable(self):
        # Configured by connecting a mailbox or a calendar, not by a switch — nothing reads
        # `enabled` for this provider, so Enable would toggle a value with no effect.
        await super().calc_supports_enable()
        for record in self:
            if record.identifier == "integration_microsoft365":
                record.supports_enable = False
