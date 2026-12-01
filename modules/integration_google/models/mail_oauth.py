# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._google import refresh_google_access_token, start_mail_connect, google_integration

# The authentication method a mail server picks. "Gmail" is what an admin recognises on the
# dropdown, so it stays the label even though the module now covers calendar too.
_AUTH_LABEL = "Gmail"

# Google's own SMTP/IMAP endpoints. Filled in when provisioning a mailbox so an admin never
# has to look them up — they are fixed for every Google account.
_SMTP = {"server": "smtp.gmail.com", "port": 465, "use_ssl": True}
_IMAP = {"server": "imap.gmail.com", "port": 993, "use_ssl": True}


async def _start_google_connect(server, model_name, pair_with=None):
    """Kick off the Google OAuth consent flow for a mail-server record. Returns a URL action
    the client opens; the /gmail_mail_auth callback writes the tokens back onto this record.

    `pair_with` carries the id of the opposite-direction server provisioned alongside it, so
    one consent authorizes both. The mail scope covers SMTP and IMAP alike, so asking an admin
    to consent twice for the same mailbox buys nothing. Which records the tokens land on is
    held server-side against a single-use state, never in the URL.
    """
    if not server.id:
        raise UserError(t("Save the mail server before connecting it to Google."))
    integ = await google_integration()
    if not integ.google_client_id or not integ.google_client_secret:
        raise UserError(t("Add the Google Client ID and Client Secret on the Google integration first."))
    url = await start_mail_connect(
        integ, model_name, server.id, pair_with=pair_with, return_url=get_request_ctx("current_url")
    )
    return {"type": "url", "url": url, "target": "self"}


class GoogleIntegrationMailbox(Model):
    """The Connect a Mailbox action on the Google provider screen."""

    _verbose_name = "Google Integration Mailbox"
    __inherit__ = "Integration"

    async def action_connect_google_mailbox(self):
        """Provision an outgoing + incoming server pair for one Google mailbox, then authorize
        both with a single consent.

        Creating the pair up front is what lets one consent cover both directions: the callback
        needs records to write tokens onto, and Google's SMTP/IMAP endpoints are fixed, so there
        is nothing for an admin to fill in first.
        """
        if self.identifier != "integration_google":
            raise UserError(t("This action belongs to the Google integration."))
        if not self.google_client_id or not self.google_client_secret:
            raise UserError(t("Add the Google Client ID and Client Secret above, then save, before connecting a mailbox."))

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
                name=t("Google mailbox"), auth_type=_AUTH_LABEL, **_SMTP
            ))[0]
            incoming = (await Incoming.create(
                name=t("Google mailbox"), auth_type=_AUTH_LABEL, **_IMAP
            ))[0]

        pair = ("IncomingMailServer", incoming.id) if incoming else None
        return await _start_google_connect(outgoing, "OutgoingMailServer", pair_with=pair)


class GoogleOutgoingMailServer(Model):
    _verbose_name = "Google Outgoing Mail Server"
    __inherit__ = "OutgoingMailServer"
    _selection_add = {"auth_type": [_AUTH_LABEL]}

    async def _resolve_access_token(self):
        if self.auth_type == _AUTH_LABEL:
            return await refresh_google_access_token(self)
        return await super()._resolve_access_token()

    async def connect_gmail(self):
        return await _start_google_connect(self, "OutgoingMailServer")


class GoogleIncomingMailServer(Model):
    _verbose_name = "Google Incoming Mail Server"
    __inherit__ = "IncomingMailServer"
    _selection_add = {"auth_type": [_AUTH_LABEL]}

    async def _resolve_access_token(self):
        if self.auth_type == _AUTH_LABEL:
            return await refresh_google_access_token(self)
        return await super()._resolve_access_token()

    async def connect_gmail(self):
        return await _start_google_connect(self, "IncomingMailServer")
