# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._microsoft import refresh_microsoft_access_token, start_mail_connect, microsoft_integration

_AUTH_LABEL = "Microsoft 365"

# Microsoft 365's own SMTP/IMAP endpoints. Filled in when provisioning a mailbox so an admin
# never has to look them up — they are the same for every Microsoft 365 tenant. SMTP is
# submission on 587 upgraded with STARTTLS (Microsoft offers no implicit-TLS SMTP port).
_SMTP = {"server": "smtp.office365.com", "port": 587, "use_ssl": False}
_IMAP = {"server": "outlook.office365.com", "port": 993, "use_ssl": True}


async def _start_microsoft_connect(server, model_name, pair_with=None):
    """Kick off the Microsoft 365 OAuth consent flow for a mail-server record. Returns a URL
    action the client opens; the /microsoft_mail_auth callback writes tokens back to the record.

    `pair_with` carries the opposite-direction server provisioned alongside it, so one consent
    authorizes both — the requested scopes cover SMTP and IMAP alike. Which records the
    tokens land on is held server-side against a single-use state, never in the URL."""
    if not server.id:
        raise UserError(t("Save the mail server before connecting Microsoft 365."))
    integ = await microsoft_integration()
    if not integ.microsoft_client_id or not integ.microsoft_client_secret:
        raise UserError(t("Set the Microsoft 365 Client ID and Client Secret on the integration first."))
    url = await start_mail_connect(
        integ, model_name, server.id, pair_with=pair_with, return_url=get_request_ctx("current_url")
    )
    return {"type": "url", "url": url, "target": "self"}


class MicrosoftIntegrationMailbox(Model):
    """The Connect a Mailbox action on the Microsoft 365 provider screen."""

    _verbose_name = "Microsoft 365 Integration Mailbox"
    __inherit__ = "Integration"

    async def action_connect_microsoft365_mailbox(self):
        """Provision an outgoing + incoming server pair for one Microsoft 365 mailbox, then
        authorize both with a single consent.

        Creating the pair up front is what lets one consent cover both directions: the callback
        needs records to write tokens onto, and Microsoft's SMTP/IMAP endpoints are fixed, so
        there is nothing for an admin to fill in first.
        """
        if self.identifier != "integration_microsoft365":
            raise UserError(t("This action belongs to the Microsoft 365 integration."))
        if not self.microsoft_client_id or not self.microsoft_client_secret:
            raise UserError(
                t("Add the Microsoft 365 Client ID and Client Secret above, then save, before connecting a mailbox.")
            )

        Outgoing = get_model("OutgoingMailServer")
        Incoming = get_model("IncomingMailServer")
        # A mailbox that has not been authorized yet is the one to resume, so a half-finished
        # attempt is continued rather than piling up another empty pair on every click.
        pending = await Outgoing.filter(auth_type=_AUTH_LABEL, oauth_refresh_token__isnull=True).first()
        if pending:
            outgoing = pending
            incoming = await Incoming.filter(auth_type=_AUTH_LABEL, oauth_refresh_token__isnull=True).first()
        else:
            outgoing = (await Outgoing.create(
                name=t("Microsoft 365 mailbox"), auth_type=_AUTH_LABEL, **_SMTP
            ))[0]
            incoming = (await Incoming.create(
                name=t("Microsoft 365 mailbox"), auth_type=_AUTH_LABEL, **_IMAP
            ))[0]

        pair = ("IncomingMailServer", incoming.id) if incoming else None
        return await _start_microsoft_connect(outgoing, "OutgoingMailServer", pair_with=pair)


class MicrosoftOutgoingMailServer(Model):
    _verbose_name = "Microsoft 365 Outgoing Mail Server"
    __inherit__ = "OutgoingMailServer"
    _selection_add = {"auth_type": [_AUTH_LABEL]}

    async def _resolve_access_token(self):
        if self.auth_type == _AUTH_LABEL:
            return await refresh_microsoft_access_token(self)
        return await super()._resolve_access_token()

    async def connect_microsoft365(self):
        return await _start_microsoft_connect(self, "OutgoingMailServer")


class MicrosoftIncomingMailServer(Model):
    _verbose_name = "Microsoft 365 Incoming Mail Server"
    __inherit__ = "IncomingMailServer"
    _selection_add = {"auth_type": [_AUTH_LABEL]}

    async def _resolve_access_token(self):
        if self.auth_type == _AUTH_LABEL:
            return await refresh_microsoft_access_token(self)
        return await super()._resolve_access_token()

    async def connect_microsoft365(self):
        return await _start_microsoft_connect(self, "IncomingMailServer")
