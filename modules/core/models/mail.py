# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import imaplib
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.mime.base import MIMEBase
from email import encoders
import os
import mimetypes
import email
from email.header import decode_header
import base64
import re
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.jinja_filters import install_translation_global, template_bytecode_cache

from ._email_layouts import EMAIL_LAYOUTS
from fullfinity.engine.numbering import after_numbering

# Email branding template environment (persistent with bytecode caching)
_email_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_email_jinja_env = install_translation_global(
    Environment(
        loader=FileSystemLoader(_email_template_dir),
        bytecode_cache=template_bytecode_cache(),
        autoescape=True,
    )
)

#: Content-ID of the company logo carried inline in a branded email. Fixed rather than
#: generated: it is referenced from the template's `cid:` src, and exactly one logo travels
#: with any one message, so a unique id per send would buy nothing and drift from the body.
_LOGO_CID = "companylogo"

#: Largest logo that may travel inside every message, in bytes. An inline part is paid on
#: each recipient of every send — a campaign to 100k addresses ships it 100k times — so a
#: logo past this size links instead of embedding. 256 KB comfortably covers a real letterhead
#: logo, and anything larger is an unprocessed original that would bloat the message.
_MAX_INLINE_LOGO_BYTES = 256 * 1024

#: Lifetime of the signed filestore URL used for a logo too large to embed. Far longer than
#: the hour a browser-facing URL gets: the image is fetched when the mail is OPENED, not when
#: it is sent, so a short expiry leaves a broken logo for everyone who didn't read it at once.
#: The signature guards one already-outbound company logo, so the long window costs nothing.
#: (`build_file_url` quantizes, so real validity lands between 90 and 180 days.)
EMAIL_IMAGE_URL_TTL = 90 * 24 * 3600


def is_auto_reply_email(msg):
    """Loop guard: True for auto-responders / out-of-office / bounces / bulk mail,
    which must never create a ticket or thread a reply (otherwise the system and an
    auto-responder bounce mail back and forth forever). Generic — protects every
    alias route, not just helpdesk."""
    auto = (msg.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    precedence = (msg.get("Precedence") or "").strip().lower()
    if precedence in ("bulk", "auto_reply"):
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond") or msg.get("X-Auto-Response-Suppress"):
        return True
    sender = (msg.get("From") or "").lower()
    if sender.startswith("mailer-daemon") or "postmaster@" in sender:
        return True
    return False


def decode_mime_words(text):
    """
    Decodes MIME encoded words (like =?utf-8?Q?...)
    """
    decoded_fragments = decode_header(text)
    decoded_string = ""
    for fragment, encoding in decoded_fragments:
        if isinstance(fragment, bytes):
            decoded_string += fragment.decode(encoding or "utf-8")
        else:
            decoded_string += fragment
    return decoded_string


def extract_sender_email_from_raw_data(email_data):
    # Parse the raw email data to extract the sender's email
    msg = email.message_from_string(email_data)
    return email.utils.parseaddr(msg["From"])[1]


def extract_actual_reply(email_body):
    """
    Extract the actual reply from the email body by removing the quoted content.
    """
    patterns = [
        r"On\s.+\swrote:",  # Gmail/Apple Mail pattern "On [date], [name] wrote:"
        r"From:\s.+\nSent:",  # Outlook "From: [name] \n Sent: [date/time]"
        r"Sent:\s.+",  # Outlook pattern "Sent: [date/time]"
        r"^-----Original Message-----",  # Outlook's "Original Message" separator
        r"^----- Forwarded message -----",  # Gmail's forwarded message separator
        r"^From:\s.+",  # Generic "From:" header used by several clients
        r"^Date:\s.+",  # Generic "Date:" header used by some clients
        r"^To:\s.+",  # Generic "To:" header used in replies
        r"^Subject:\s.+",  # Generic "Subject:" header
        r"^>+",  # Lines starting with ">" (used for quoting in plain text emails)
        r"^\s*-{2,}\s*$",  # Pattern for separators like "-----" (generic)
        r"^__+\s*$",  # Common signature separator (e.g., "__")
        r"^(>?\s*On\s.+,?\s?.+wrote:)",  # Another pattern for "On [date], [name] wrote:"
        r"^\s*-+\s*Forwarded\smessage\s*-+",  # Pattern for forwarded messages
        r"^________________________________",  # Separator used in some clients
    ]

    combined_pattern = re.compile("|".join(patterns), re.IGNORECASE | re.MULTILINE)

    match = combined_pattern.search(email_body)
    if match:
        email_body = email_body[: match.start()].strip()  # Return content before the quoted text
        formatted_content = email_body.replace("\r\n", "<br>").replace("\n", "<br>").replace("\r", "<br>")
        return formatted_content
    return email_body.strip()  # If no match, return the whole body


# ---------------------------------------------------------------------------
# OAuth2 (XOAUTH2) authentication for SMTP/IMAP
#
# Gmail and Microsoft 365 have both disabled Basic Auth (username+password) for
# SMTP and IMAP, so a mailbox on either provider authenticates with a short-lived
# OAuth access token via the SASL XOAUTH2 mechanism. The provider modules
# (integration_google / integration_microsoft365) own the client credentials and
# token-refresh; core owns the transport plumbing below and a `_resolve_access_token`
# hook the providers override. Password auth is untouched — it is the default and
# remains byte-for-byte identical.
# ---------------------------------------------------------------------------


def _xoauth2_string(user_email, access_token):
    """Build the SASL XOAUTH2 initial-client-response (RFC 7628 / Google/MS format)."""
    return f"user={user_email}\x01auth=Bearer {access_token}\x01\x01"


def _smtp_xoauth2_login(server, user_email, access_token):
    """Authenticate an (already-connected, EHLO'd, TLS-secured) smtplib server via XOAUTH2."""
    auth_b64 = base64.b64encode(_xoauth2_string(user_email, access_token).encode()).decode()
    code, resp = server.docmd("AUTH", "XOAUTH2 " + auth_b64)
    if code == 334:
        # Server returned a base64 error challenge; send an empty line to elicit the
        # final status code (and a readable error) instead of leaving the socket mid-exchange.
        code, resp = server.docmd("")
    if code != 235:
        detail = resp.decode(errors="ignore") if isinstance(resp, bytes) else str(resp)
        raise UserError(t("OAuth authentication failed ({code}): {detail}", code=code, detail=detail))


#: The standard port for each connection type, used when a server's Port is left blank.
SMTP_SSL_PORT, SMTP_SUBMISSION_PORT = 465, 587
IMAP_SSL_PORT, IMAP_PLAIN_PORT = 993, 143


def _unencrypted_login_refused():
    return UserError(
        t(
            "This mail server does not offer an encrypted connection on this port, so the "
            "password would be sent in clear text. Turn on Use SSL, use the server's encrypted "
            "port, or turn on Allow Unencrypted Login if this server is on a trusted network."
        )
    )


def _smtp_connect_and_auth(
    host, port, use_ssl, auth_type, username, password=None, access_token=None,
    allow_unencrypted_login=False,
):
    """Open an smtplib connection and authenticate per auth method.

    On a non-SSL port the connection is upgraded with STARTTLS whenever the server offers it
    — for a password exactly as for OAuth (Microsoft 365 uses 587 + STARTTLS). A password is
    never sent over a connection that stayed unencrypted unless the server record explicitly
    allows it (`allow_unencrypted_login`, for a relay on a trusted network); an OAuth token
    never is. A server needing no login (an internal relay on port 25) still works as before.
    A blank port means the standard one for the connection type."""
    import ssl

    port = port or (SMTP_SSL_PORT if use_ssl else SMTP_SUBMISSION_PORT)
    server = smtplib.SMTP_SSL(host, port) if use_ssl else smtplib.SMTP(host, port)
    sends_secret = auth_type != "Password" or bool(username and password)
    if not use_ssl:
        server.ehlo()
        if server.has_extn("starttls"):
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        elif sends_secret and (auth_type != "Password" or not allow_unencrypted_login):
            server.close()
            raise _unencrypted_login_refused()
    if auth_type != "Password":
        if use_ssl:
            server.ehlo()
        _smtp_xoauth2_login(server, username, access_token)
    elif username and password:
        server.login(username, password)
    return server


async def _author_display_name(author):
    """The name a recipient should see when the From header is re-pointed at a shared
    sending identity — the author's own name, so "Admin <notifications@example.com>"
    still reads as coming from Admin. Prefers the User's name (what the sender is called
    in the app) and falls back to the contact's for an author who isn't a user."""
    if not author:
        return None
    user = await get_model("User").filter(contact=author.id).first()
    name = (user.name if user else None) or author.name
    return name.strip() if name and name.strip() else None


class IncomingMailServer(Model):
    _verbose_name = "Incoming Mail Server"
    name = Char(max_length=255, description="Server Name", required=True)
    server = Char(max_length=255, description="Server Address", required=True)
    # Optional company scoping: a server bound to a company polls only for that
    # company; NULL = a shared server used across all companies (the global default).
    company = ManyToOne(
        "Company",
        related_name="incoming_mail_servers",
        description="Company",
        on_delete="CASCADE",
        hint="Leave empty for a server shared across all companies.",
    )
    port = Integer(
        nullable=True,
        description="Port Number",
        hint="Leave blank for the standard port of the connection type.",
    )
    use_ssl = Boolean(
        default=True,
        description="Use SSL",
    )
    # Authentication method. "Password" is Basic Auth (username + password) and is the
    # default. Provider modules (integration_google, integration_microsoft365) append
    # their own choice (e.g. "Gmail", "Microsoft 365") and override _resolve_access_token
    # to supply a fresh OAuth access token. max_length is fixed wide enough that adding
    # provider choices never retypes the column.
    auth_type = Selection(
        choices=["Password"],
        default="Password",
        max_length=32,
        description="Authentication Method",
        hint="How this mailbox authenticates. Pick your provider, save, then use Connect — Google and Microsoft no longer accept a password over SMTP or IMAP.",
    )
    username = Char(max_length=255, description="Username")
    password = Encrypted(
        description="Password",
    )
    allow_unencrypted_login = Boolean(
        default=False,
        description="Allow Unencrypted Login",
        hint="Send the password even when the server offers no encrypted connection (no SSL, no "
             "STARTTLS). Only for a server on a trusted network — anyone in between can read it.",
    )
    # OAuth mailbox credentials (populated by the provider's connect flow; empty for Password auth).
    oauth_email = Char(max_length=255, description="Connected Mailbox", hint="The mailbox address authorized via OAuth.")
    oauth_access_token = Encrypted(description="OAuth Access Token")
    oauth_refresh_token = Encrypted(description="OAuth Refresh Token")
    oauth_token_expiry = Datetime(description="OAuth Token Expiry")

    async def _resolve_access_token(self):
        """Return a currently-valid OAuth access token for this mailbox, refreshing if
        needed. Base implementation handles no provider (Password auth) — the provider
        modules override this per `auth_type` via __inherit__ + super()."""
        return None

    async def _open_imap_connection(self):
        """Open and authenticate an IMAP connection using this server's auth method.
        Centralizes Basic-Auth vs XOAUTH2 so test_connection and fetch_emails share it."""
        port = self.port or (IMAP_SSL_PORT if self.use_ssl else IMAP_PLAIN_PORT)
        connection = imaplib.IMAP4_SSL(self.server, port) if self.use_ssl else imaplib.IMAP4(self.server, port)
        if not self.use_ssl:
            # Same rule as SMTP: upgrade whenever the server offers it, and never hand a
            # credential to a connection that stayed in clear unless explicitly allowed.
            if "STARTTLS" in connection.capabilities:
                import ssl

                connection.starttls(ssl_context=ssl.create_default_context())
            elif self.auth_type != "Password" or not self.allow_unencrypted_login:
                connection.shutdown()
                raise _unencrypted_login_refused()
        if self.auth_type != "Password":
            access_token = await self._resolve_access_token()
            if not access_token:
                raise UserError(t("Could not obtain an OAuth access token — reconnect the mailbox."))
            auth_str = _xoauth2_string(self.oauth_email or self.username, access_token)
            connection.authenticate("XOAUTH2", lambda _: auth_str.encode())
        else:
            connection.login(self.username, self.password)
        return connection

    async def test_connection(self):
        try:
            connection = await self._open_imap_connection()
            connection.logout()
            return True
        except Exception as e:
            return False, str(e)

    async def fetch_emails_from_all_servers(cls, folder="inbox", limit=10):
        """Fetch emails from every incoming mail server, each on its own.

        One mailbox failing (a revoked password, an expired OAuth grant) must not stop the
        others: the try used to wrap the whole loop, so the first broken server silently
        ended inbound mail for every server after it.

        Not raised at the end, deliberately. A cron's failure rolls back its transaction, and
        the mail fetched from the healthy servers has already been marked read on their IMAP
        side — rolling back its records would lose those emails outright. A broken server's
        own mail is untouched (still unread) and is fetched again once it is fixed; the
        failure is reported by "Fetch Now" on that server, which raises it to the user.
        """
        servers = await cls.filter().all()
        for server in servers:
            logger.info(f"Fetching emails from server: {server.name} ({server.server})")
            try:
                await server.fetch_emails(folder=folder, limit=limit)
            except Exception:
                logger.exception("Fetching mail from %s (%s) failed", server.name, server.server)

    async def fetch_emails(self, folder="inbox", limit=10):
        """
        Fetch unread emails from the given server, check for In-Reply-To or References,
        and create Message records.

        Each email is processed under its own savepoint: one that fails leaves nothing behind
        and goes back to unread (fetching it marked it read), so it is retried and stays in
        the mailbox for a person to see — instead of being lost half-processed, which is
        what an exception mid-loop used to do to it. The rest of the batch carries on.
        """
        # Only the live database: fetching marks mail read on the server, and the live database fetches
        # only UNSEEN mail — so a copy fetching would take production's incoming mail from it.
        from fullfinity.engine.environment import is_live

        if not await is_live():
            raise UserError(t(
                "This database is a copy, so it does not fetch mail. Fetching would mark the "
                "messages as read and the live database would never receive them."))

        processed = failed = 0
        try:
            # Connect to the server (Basic Auth or XOAUTH2, per this server's auth_type)
            connection = await self._open_imap_connection()

            # Select the folder (e.g., inbox)
            connection.select(folder)

            # Search for all unread emails
            status, email_ids = connection.search(None, "(UNSEEN)")
            if status != "OK":
                raise Exception(f"Failed to retrieve emails from {folder}")

            # Fetch the latest `limit` unread emails
            email_ids = email_ids[0].split()[-limit:]

            for email_id in email_ids:
                # Fetch the email by ID
                status, data = connection.fetch(email_id, "(RFC822)")
                if status != "OK":
                    logger.error(f"Failed to fetch email with ID {email_id}")
                    continue

                raw_email = data[0][1]
                msg = email.message_from_bytes(raw_email)

                try:
                    async with savepoint():
                        consumed = await self._process_inbound_email(msg)
                except Exception:
                    logger.exception("Inbound email %r on %s could not be processed; left unread",
                                     msg.get("Message-ID"), self.name)
                    consumed = False
                    failed += 1
                else:
                    processed += 1 if consumed else 0
                if not consumed:
                    # Left unread: no route matched (manual handling), or processing failed.
                    connection.store(email_id, "-FLAGS", "\\Seen")

            connection.logout()

        except Exception as e:
            raise UserError(t("Error fetching emails: {error}", error=e))

        if failed:
            return {
                "type": "notify",
                "color": "orange",
                "message": t_plural(
                    "{count} email could not be processed and was left unread in the mailbox.",
                    "{count} emails could not be processed and were left unread in the mailbox.",
                    count=failed,
                ),
            }
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural("Fetched {count} email.", "Fetched {count} emails.", count=processed),
        }

    async def _process_inbound_email(self, msg):
        """Thread a reply onto its record, or route a new email to create one. True when the
        email was taken in; False when nothing claimed it (it is left unread).

        The loop guard lives HERE, not in the fetch loop, so a module that claims a kind of
        machine-written mail first can still see it: an attendee's answer from their own
        calendar (an iTIP REPLY — Meetings) is generated mail, and Exchange marks it
        X-Auto-Response-Suppress, which the guard reads as an auto-responder. Such a module
        overrides this method and claims its mail before calling super()."""
        # Loop guard: consume (it stays read) and skip auto-responders / bounces, so they
        # never create a ticket or thread a reply.
        if is_auto_reply_email(msg):
            return True
        message_id = msg.get("Message-ID", None)
        # Extract the In-Reply-To and References headers
        in_reply_to = msg.get("In-Reply-To", None)
        references = msg.get("References", None)

        # Strip angle brackets from In-Reply-To or References
        def strip_angle_brackets(header_value):
            if header_value:
                return header_value.strip("<>")
            return None

        tracking_identifier = strip_angle_brackets(in_reply_to) or strip_angle_brackets(references)

        # Extract metadata (needed for both reply-threading and aliases)
        subject, encoding = decode_header(msg["Subject"])[0]
        if isinstance(subject, bytes):
            subject = subject.decode(encoding or "utf-8")
        sender = msg.get("From")
        sender_email = email.utils.parseaddr(sender)[1]
        stripped_message_id = strip_angle_brackets(message_id) if message_id else None

        matching_message = await self.get_matching_message(tracking_identifier) if tracking_identifier else None

        if matching_message:
            # Reply → thread the message onto the existing record.
            message_instance = await self.create_message_record(
                matching_message, msg, subject, sender, stripped_message_id
            )
            # A reply to a send that is not filed on a record (a campaign email) has no
            # followers to notify — it is kept as a reply to that send, which is what a
            # marketing automation's On Reply step reads.
            if matching_message.model:
                await message_instance.set_notified_contacts_from_email(
                    model=matching_message.model,
                    document=matching_message.document,
                    sender_email=sender_email,
                )
        else:
            # New email → route through the alias gateway (create a record).
            recipients = []
            for hdr in ("To", "Cc", "Delivered-To", "X-Original-To"):
                for val in msg.get_all(hdr, []):
                    recipients += [addr for _, addr in email.utils.getaddresses([val])]
            body = self.get_email_body(msg)
            # Attachments travel with the route. Without them an email that IS a
            # document — a bill, a signed quote, a screenshot on a support
            # request — arrives as a subject line with the payload discarded.
            attachments = self.get_email_attachments(msg)
            _, record = await get_model("EmailRoute").route_inbound(
                recipients, sender_email, subject, body, attachments=attachments,
                company_id=self.company_id,
            )
            # No alias matched — leave unread for manual handling.
            return bool(record)
        return True

    async def inbound_address(cls, company_id=None):
        """The address whose mail this install reads — the mailbox of the company's own
        incoming server, else a shared one's; None when no incoming server is set up.

        What a sender asks the world to write back to when the answer must reach the app and
        not a person's own inbox (a meeting invitation's ORGANIZER: calendars send the
        attendee's Yes / No / Maybe there, never to a Reply-To). Same priority as the
        outgoing server: the company's own mailbox first, then a shared one."""
        servers = []
        if company_id:
            servers += await cls.filter(company__id=company_id).order_by("id ASC").all()
        servers += await cls.filter(company__isnull=True).order_by("id ASC").all()
        for server in servers:
            address = (server.oauth_email or server.username or "").strip()
            if "@" in address:
                return address
        # A Cloud workspace with no mailbox of its own receives at its built-in address.
        from . import _builtin_mail
        if _builtin_mail.configured():
            return await _builtin_mail.sender_address()
        return None

    async def get_matching_message(self, tracking_identifier):
        """
        Query the Message model to find the latest message with the same tracking_identifier.
        """
        return (
            await get_model("Message").filter(tracking_identifier=tracking_identifier).order_by("created_date DESC").first()
        )

    async def create_message_record(self, matching_message, msg, subject, sender, tracking_identifier):
        """
        Create a new message record in the Message model using email data.
        """
        # Extract the email body
        body = extract_actual_reply(self.get_email_body(msg))

        # Process the attachments and create them in the Attachment model
        attachments = await self.create_attachments(msg)

        # Authored by the sender's Contact, exactly as a new inbound email is: an app that reacts
        # to who wrote (a ticket reopening when its customer replies) cannot tell anything from an
        # authorless message.
        sender_email = email.utils.parseaddr(sender or "")[1]
        author = await get_model("EmailRoute").sender_contact(sender_email)

        # Create the new message record
        message_instance = await get_model("Message").create(
            content=body,
            name=subject,
            author=author,
            from_email=sender,
            message_type="Message",
            channel=matching_message.channel,
            document=matching_message.document,
            model=matching_message.model,
            parent=matching_message,
            tracking_identifier=tracking_identifier,
        )

        # Attach the attachments to the message instance
        for attachment in attachments:
            await message_instance.attachments.add(attachment)

        return message_instance

    def get_email_attachments(self, msg):
        """The email's file attachments as `[(filename, bytes), …]`.

        Inline parts (a signature logo, an embedded screenshot referenced by the HTML)
        are skipped — they are part of the body's rendering, not things someone sent.
        """
        if not msg.is_multipart():
            return []

        attachments = []
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disposition = (part.get("Content-Disposition") or "").lower()
            if "attachment" not in disposition:
                continue
            filename = part.get_filename()
            if not filename:
                continue
            payload = part.get_payload(decode=True)
            if payload:
                attachments.append((filename, payload))
        return attachments

    def get_email_body(self, msg):
        """
        Extract the email body content, handling HTML content without stripping styles and <img> tags.
        """
        html_content = None
        plain_content = None

        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()

                # Get plain text content
                if content_type == "text/plain" and plain_content is None:
                    plain_content = part.get_payload(decode=True).decode("utf-8", errors="ignore")

                # Get HTML content (make sure not to strip styles or <img> tags)
                elif content_type == "text/html" and html_content is None:
                    # Handle quoted-printable or base64 encoded HTML
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        html_content = payload.decode("utf-8", errors="ignore")
                    else:
                        html_content = payload  # In case it was already decoded properly
        else:
            # If not multipart, handle the case where the message is just plain or HTML
            payload = msg.get_payload(decode=True)
            if msg.get_content_type() == "text/html":
                html_content = payload.decode("utf-8", errors="ignore")
            else:
                plain_content = payload.decode("utf-8", errors="ignore")

        # Return HTML content if available, otherwise fallback to plain text
        return html_content or plain_content

    async def create_attachments(self, msg):
        """
        Extract and create attachments from the email, including inline images,
        and store them in the filestore. Decodes MIME-encoded filenames.
        """
        attachments = []

        for part in msg.walk():
            # Extract Content-Disposition and Content-ID
            content_disposition = part.get("Content-Disposition")
            content_id = part.get("Content-ID")

            # Extract and decode the filename (if it's MIME-encoded)
            filename = part.get_filename()

            if filename:
                filename = decode_mime_words(filename)

            # Handle filenames encoded in Content-Disposition header if filename is None
            if not filename and content_disposition:
                disposition_info = email.message_from_string(content_disposition)
                filename_params = disposition_info.get_param("filename")
                if filename_params:
                    filename = decode_mime_words(filename_params)

            # If part has a filename (attachment or inline image)
            if filename or content_disposition == "inline" and content_id:
                # If no filename is present for inline images, use Content-ID
                if not filename and content_id:
                    filename = content_id.strip("<>")

                # Get the file content and convert it to base64
                file_content = part.get_payload(decode=True)
                base64_content = base64.b64encode(file_content).decode("utf-8")

                # Create the attachment record
                attachment = await get_model("Attachment").create(
                    name=filename,
                    base64=base64_content,
                    mimetype=part.get_content_type(),
                )

                attachments.append(attachment)

        return attachments


class OutgoingMailServer(Model):
    _verbose_name = "Outgoing Mail Server"
    name = Char(max_length=255, description="Server Name", required=True)
    server = Char(max_length=255, description="Server Address", required=True)
    port = Integer(
        nullable=True,
        description="Port Number",
        hint="Leave blank for the standard port of the connection type.",
    )
    use_ssl = Boolean(
        default=True,
        description="Use SSL",
    )
    # Authentication method — see IncomingMailServer.auth_type. "Password" is the default;
    # provider modules append their OAuth choice and override _resolve_access_token.
    auth_type = Selection(
        choices=["Password"],
        default="Password",
        max_length=32,
        description="Authentication Method",
        hint="How this mailbox authenticates. Pick your provider, save, then use Connect — Google and Microsoft no longer accept a password over SMTP or IMAP.",
    )
    username = Char(max_length=255, description="Username")
    password = Encrypted(
        description="Password",
    )
    allow_unencrypted_login = Boolean(
        default=False,
        description="Allow Unencrypted Login",
        hint="Send the password even when the server offers no encrypted connection (no SSL, no "
             "STARTTLS). Only for a server on a trusted network — anyone in between can read it.",
    )
    # OAuth mailbox credentials (populated by the provider's connect flow; empty for Password auth).
    oauth_email = Char(max_length=255, description="Connected Mailbox", hint="The mailbox address authorized via OAuth.")
    oauth_access_token = Encrypted(description="OAuth Access Token")
    oauth_refresh_token = Encrypted(description="OAuth Refresh Token")
    oauth_token_expiry = Datetime(description="OAuth Token Expiry")
    # Optional company scoping: the send path resolves the most specific match
    # (the acting company's server → a shared one → config.yaml). NULL = a shared
    # server used across all companies.
    #
    # There is deliberately NO per-user server. A mailbox authorizes a domain, not a
    # person: we authenticate as the company mailbox and carry the author as the display
    # name with a Reply-To back to them (see _send_email_direct), because the author's own
    # address in MAIL FROM fails SPF and cannot align DMARC. A per-person mailbox would
    # therefore buy only the sender's own Sent folder, at the price of an OAuth token per
    # employee that lapses silently, and a second "which one do I configure?" path beside
    # the admin's. Sending AS yourself, if it is ever wanted, is a feature of the user
    # record, not a second mail-server screen.
    company = ManyToOne(
        "Company",
        related_name="outgoing_mail_servers",
        description="Company",
        on_delete="CASCADE",
        hint="Leave empty for a server shared across all companies.",
    )

    async def _resolve_access_token(self):
        """Return a currently-valid OAuth access token for this mailbox, refreshing if
        needed. Base handles Password auth (no token); provider modules override per
        `auth_type` via __inherit__ + super()."""
        return None

    # The address a provider (SendGrid, Mailgun, SES…) posts bounce notifications to. It carries
    # this database's token: the endpoint refuses anything without it, so nobody who merely knows
    # a message's id can mark it bounced and stop mail to that address.
    bounce_webhook_url = Text(
        calculate="calc_bounce_webhook_url",
        store=False,  # derived on every read from the install's address and key — never stale
        description="Bounce Webhook Address",
        hint="Give this address to your email provider as its bounce/event webhook. It contains a "
             "secret token — treat it like a password.",
    )

    @Model.calculate()
    async def calc_bounce_webhook_url(self):
        from fullfinity.engine.middleware import get_base_url

        base_url = await get_base_url()
        token = get_model("Message").bounce_webhook_token()
        for record in self:
            record.bounce_webhook_url = (
                f"{base_url}/api/email/webhook/bounce?token={token}" if base_url else ""
            )

    async def test_connection(self):
        try:
            access_token = await self._resolve_access_token() if self.auth_type != "Password" else None
            if self.auth_type != "Password" and not access_token:
                raise UserError(t("Could not obtain an OAuth access token — reconnect the mailbox."))
            server = _smtp_connect_and_auth(
                self.server,
                self.port,
                self.use_ssl,
                self.auth_type,
                self.oauth_email or self.username,
                password=self.password,
                access_token=access_token,
                allow_unencrypted_login=self.allow_unencrypted_login,
            )
            server.quit()
            return True
        except Exception as e:
            raise UserError(t("Connection failed: {error}", error=str(e)))

    async def _get_smtp_config(cls, company_id=None, record=None):
        """
        Get SMTP configuration with fallback priority:
        0. `record`, when the send named its mailbox (a person's own connected inbox)
        1. The acting company's own OutgoingMailServer (if company_id given)
        2. A shared OutgoingMailServer (company=NULL)
        3. Global config.yaml SMTP settings
        """
        from fullfinity.engine.config import get_config

        # The two steps have to be separate queries, in this order: `.first()` is a bare
        # LIMIT 1, so a single query over both would let a shared server that happens to sort
        # first beat the company's own mailbox — the opposite of the documented priority.
        #
        # Keyed on the company being ACTED FOR (env.company_id), never on the company
        # switcher's selection: this resolves a record with a real `company` FK, and a user
        # with two companies ticked would otherwise send company B's mail through whichever
        # company's server sorted first.
        if record is None and company_id:
            record = await cls.filter(company__id=company_id).first()
        if record is None:
            record = await cls.filter(company__isnull=True).first()

        if record:
            # For OAuth the SASL identity and envelope sender are the authorized mailbox
            # (Gmail/MS reject or rewrite a mismatched From), so username/from resolve to it.
            login_user = record.oauth_email or record.username if record.auth_type != "Password" else record.username
            return {
                "server": record.server,
                "port": record.port,
                "username": login_user,
                "password": record.password,
                "use_ssl": record.use_ssl,
                "allow_unencrypted_login": record.allow_unencrypted_login,
                "auth_type": record.auth_type,
                "record": record,  # carried so the send path can resolve/refresh OAuth tokens
                "from_email": login_user,  # Use the login identity as from_email
                "from_name": None,
            }

        # A Cloud workspace with no mail server of its own sends through the built-in service —
        # email works before anyone connects a mailbox (see _builtin_mail). Never self-hosted.
        from . import _builtin_mail
        if _builtin_mail.configured():
            sender = await _builtin_mail.sender_address()
            if sender:
                return {"provider": "Built-in", "auth_type": "Built-in", "record": None,
                        "from_email": sender, "from_name": None}

        # Fall back to global config (Basic Auth only)
        smtp_server = get_config("SMTP_SERVER", None)
        if smtp_server:
            return {
                "server": smtp_server,
                "port": get_config("SMTP_PORT", 587),
                "username": get_config("SMTP_USERNAME", None),
                "password": get_config("SMTP_PASSWORD", None),
                "use_ssl": get_config("SMTP_USE_SSL", True),
                "allow_unencrypted_login": get_config("SMTP_ALLOW_UNENCRYPTED_LOGIN", False),
                "auth_type": "Password",
                "record": None,
                "from_email": get_config("SMTP_FROM_EMAIL", None),
                "from_name": get_config("SMTP_FROM_NAME", "Fullfinity"),
            }

        return None

    async def send_email(
        cls,
        author,
        contact_emails: list,
        subject: str,
        body: str,
        attachments: list,
        tracking_identifier: str,
        *,
        layout: str,
        company=None,
        message=None,
        send_immediately: bool = False,
        model: str = None,
        document: int = None,
        contacts: list = None,
        attach_report: int = None,
    ):
        """
        Queue an email for sending (default) or send immediately.

        Args:
            author: Contact instance of the sender
            contact_emails: List of recipient email addresses
            subject: Email subject
            body: Email body HTML
            attachments: List of Attachment instances
            tracking_identifier: Unique identifier for tracking
            layout: How the email is dressed — "Personal" (a person writing: plain, signed
                by them), "Branded" (a document or system email: the company's frame) or
                "Custom Design" (the body is its own design). Required: see EMAIL_LAYOUTS.
            company: Company instance for branding
            message: Related Message instance for tracking
            send_immediately: If True, bypass queue and send directly
            model/document: The record this email is about, so delivery can resolve a
                portal link for it (see Message._resolve_portal_link)
            contacts: Recipient Contact records/ids, used to localize delivery-time chrome
            attach_report: A ReportAction id rendered for `model`/`document` and attached when
                the email is delivered — not now, so the PDF carries the document's real number
        """
        # Get author user from contact
        author_user = None
        if author:
            User = get_model("User")
            author_user = await User.filter(contact=author.id).first()

        # Queue the email — a Message row (send_state="Queued"); the unified send cron
        # delivers it. No separate queue table: email/SMS/WhatsApp all queue on Message.
        entry = await get_model("Message").queue_email(
            author=author_user,
            contact_emails=contact_emails,
            subject=subject,
            body=body,
            attachments=attachments,
            tracking_identifier=tracking_identifier,
            layout=layout,
            company=company,
            message=message,
            model=model,
            document=document,
            contacts=contacts,
            attach_report=attach_report,
        )

        # `send_immediately` is only about WHEN delivery runs, never about what gets delivered.
        # It used to call the SMTP send directly, skipping everything `_deliver_email` applies —
        # the sign-off, the open-tracking pixel, click-wrapped links — and leaving the row with
        # no send_state, so an urgent send silently lost all of it and never appeared in the
        # queue. Running the same delivery inline keeps one code path.
        if send_immediately:
            async def deliver_now():
                await entry.send_now()
                # send_now records the failure on the row rather than raising; the caller of an
                # inline send is a user waiting on a response, so surface it to them.
                if entry.send_state == "Failed":
                    raise UserError(entry.error_message or t("The email could not be sent."))

            # An inline send leaves INSIDE the transaction, so it waits for the numbers this
            # transaction owes — the email and its PDF name the document by its real number.
            # Runs straight away when nothing is owed.
            await after_numbering(deliver_now)

        return entry

    async def _load_inline_logo(cls, attachment_id):
        """The company logo's bytes, ready to travel inside the message, or None.

        None means "do not embed" for every reason there is — no such attachment, the file
        is gone from the filestore, it isn't an image, or it is too big to ship to every
        recipient. The caller falls back to a link, so none of these is an error.
        """
        logo = await get_model("Attachment").filter(id=attachment_id).first()
        if not logo:
            return None
        mimetype = logo.mimetype or ""
        if not mimetype.startswith("image/"):
            # A cid: part a client cannot draw is a stray attachment on every send.
            return None
        if logo.file_size and logo.file_size > _MAX_INLINE_LOGO_BYTES:
            return None
        content = await attachment_bytes(logo)
        if content is None:
            logger.warning("Company logo attachment %s could not be read for inline embedding", logo.id)
            return None
        # `file_size` is what the row claims; this is what we actually hold. Checked again so
        # a stale or absent size can't wave an oversized logo through.
        if len(content) > _MAX_INLINE_LOGO_BYTES:
            return None
        return {
            "content": content,
            # "image/svg+xml" -> "svg+xml". Passed explicitly because MIMEImage's own sniffing
            # recognises only raster formats.
            "subtype": mimetype.split("/", 1)[1],
            "filename": logo.name or "logo",
        }

    async def _remote_logo_url(cls, attachment_id):
        """An absolute, signed filestore URL for a logo too large (or unfit) to embed.

        Absolute because a mail client has no origin to resolve a relative path against, and
        signed because a company logo is not a `public=True` attachment — the filestore route
        refuses it otherwise. Returns None when there is no base URL to build against: an
        <img> pointing at an address that resolves nowhere is worse than the company's name.
        """
        from fullfinity.engine.middleware import get_base_url
        from fullfinity.engine.utils import build_file_url

        logo = await get_model("Attachment").filter(id=attachment_id).first()
        if not logo:
            return None
        base_url = await get_base_url()
        if not base_url:
            return None
        return base_url + build_file_url(
            logo.id, checksum=logo.checksum, ttl=EMAIL_IMAGE_URL_TTL, relative=True
        )

    async def _send_email_direct(
        cls,
        author,
        contact_emails: list,
        subject: str,
        body: str,
        attachments: list,
        tracking_identifier: str,
        *,
        layout: str,
        company=None,
        from_email: str = None,
        from_name: str = None,
        reply_to: str = None,
        list_unsubscribe: str = None,
        language_id: int = None,
        mail_server=None,
    ):
        """
        Direct email sending (bypasses the queue).
        Used by Message._deliver_email() and for immediate sends.

        ``language_id`` is the language the message body was rendered in — the RECIPIENT's,
        resolved by the caller, which is the only place that knows who was addressed. The
        company-branding wrapper translates its own chrome into it and declares it on the
        document. Omitted, the wrapper falls back to the sending user's language, which is
        right for an internal notification and wrong for anything customer-facing.

        The optional ``from_email``/``from_name``/``reply_to`` override the sender (a campaign
        sends as its own configured address, not the SMTP default), and ``list_unsubscribe``
        (a per-recipient URL) emits the RFC-8058 ``List-Unsubscribe`` + one-click POST headers
        so Gmail/Apple show a native unsubscribe control. ``mail_server`` (an
        OutgoingMailServer) sends through that mailbox instead of the usual resolution.
        """
        from jinja2 import Environment, FileSystemLoader

        if layout not in EMAIL_LAYOUTS:
            raise InternalError(  # i18n: diagnostic — API misuse, read by the developer
                f"_send_email_direct: layout must be one of {EMAIL_LAYOUTS}, got {layout!r}.")
        branded = layout == "Branded"

        # Get company for branding if needed — the sender's current (default) company.
        if branded and company is None:
            company_id = env_ctx.get().company_id
            if company_id:
                company = (
                    await get_model("Company").filter(id=company_id).prefetch_related("state", "country").first()
                )

        # Dress the body for its layout. A Custom Design body (a campaign) is a finished
        # document and goes out exactly as written; so does a branded one with no company to
        # brand it with.
        inline_logo = None
        final_body = body
        if layout == "Personal" or (branded and company):
            try:
                # Both shells render in the same language as the message they wrap, and declare
                # it on the document so an Arabic or Hebrew email is laid out right-to-left
                # instead of running inside a left-to-right frame.
                from fullfinity.engine.jinja_filters import (
                    create_translate_function,
                    get_language_locale,
                    load_translations_for_language,
                )

                # `.get(None)`: a queued/cron send runs outside a request, where a bare
                # `.get()` raises — and this whole block is wrapped in a try/except that
                # would silently drop the shell on that path.
                env = env_ctx.get(None)
                email_lang, email_dir = await get_language_locale(
                    env,
                    language_id=language_id,
                    code=None if language_id else ((env.user_data or {}).get("language") if env else None),
                )

                if not branded:
                    # A person's email: their text in a readable face, and nothing else — no
                    # banner, no card, no footer. The sign-off (their signature) is already in
                    # the body, added by delivery.
                    final_body = _email_jinja_env.get_template("email_personal_template.jinja").render(
                        subject=subject,
                        content=body,
                        document_lang=email_lang,
                        document_dir=email_dir,
                    )
                else:
                    template = _email_jinja_env.get_template("email_base_template.jinja")

                    # The logo travels WITH the message as an inline part the body points at by
                    # Content-ID, not as a link. `image` is a File field, so it holds an Attachment
                    # id — but the reason not to turn that into a URL is the recipient's client:
                    # Gmail and Outlook block remote images by default, so a linked logo shows as a
                    # placeholder until the reader clicks "display images", and a linked logo also
                    # reports back when it is fetched, which is what makes clients block it. A cid:
                    # part renders immediately, offline, and needs neither a reachable base URL nor
                    # a signature. `pending_logo` is only promoted to `inline_logo` once the branded
                    # body has actually rendered — the except below drops the branding, and an
                    # inline part with nothing referencing it is a stray attachment.
                    logo_url = None
                    pending_logo = None
                    if company.image:
                        pending_logo = await cls._load_inline_logo(company.image)
                        logo_url = (
                            f"cid:{_LOGO_CID}" if pending_logo else await cls._remote_logo_url(company.image)
                        )

                    # Check license status for "Powered by Fullfinity" footer
                    from fullfinity.engine.base import enterprise_licensed

                    is_enterprise = await enterprise_licensed()

                    # The accent rule is the company's own brand colour — the same setting the
                    # reports and the portal button read, resolved the one way (see `_branding`).
                    from ._branding import resolve_brand_color

                    brand_color = await resolve_brand_color(company.id)

                    # A translator in the render context beats the environment's global `t`
                    # (see install_translation_global), which resolves against the CURRENT user
                    # — on the send cron, the scheduler. Without this the footer's "Phone:" and
                    # "Powered by" print in the scheduler's language inside a customer's email.
                    chrome_context = {}
                    if language_id and env is not None:
                        chrome_context["t"] = create_translate_function(
                            await load_translations_for_language(env, language_id)
                        )

                    final_body = template.render(
                        subject=subject,
                        content=body,
                        document_lang=email_lang,
                        document_dir=email_dir,
                        brand_color=brand_color,
                        company={
                            "name": company.name,
                            "image": company.image,
                            "logo_url": logo_url,
                            "street": company.street,
                            "street2": company.street2,
                            "city": company.city,
                            "state": company.state,
                            "zip": company.zip,
                            "country": company.country,
                            "phone": company.phone,
                            "website": company.website,
                            "social_facebook": company.social_facebook,
                            "social_linkedin": company.social_linkedin,
                            "social_twitter": company.social_twitter,
                            "social_youtube": company.social_youtube,
                            "social_instagram": company.social_instagram,
                        },
                        tracking_identifier=tracking_identifier,
                        is_enterprise=is_enterprise,
                        **chrome_context,
                    )
                    # Only now: the rendered body is the one that carries the cid: reference.
                    inline_logo = pending_logo
            except Exception as e:
                logger.warning(f"Failed to apply the {layout} email layout: {e}")
                final_body = body

        # Get SMTP configuration (this company's server > a shared one > config.yaml)
        _env = env_ctx.get()
        company_id = _env.company_id if _env else None
        smtp_config = await cls._get_smtp_config(company_id, record=mail_server)

        if not smtp_config:
            raise UserError(
                "No SMTP server configured. Please configure an outgoing mail server or set SMTP settings in config.yaml."
            )

        # ---- Sender identity ---------------------------------------------------------
        # `from_email` here is an EXPLICIT override — a campaign sending as its own address.
        # It is never merely the author's own address: the queue deliberately stops stamping
        # that (the `author` FK carries it), so this argument means "send as exactly this".
        #
        # With no override we send as the identity we are actually authenticated as, carrying
        # the author's name and a Reply-To back to them: "Admin <notifications@example.com>".
        # Sending as the author's own address instead (the old behavior) puts a domain we are
        # not authorized for in MAIL FROM, so SPF fails and DMARC can't align — the relay
        # rejects it or the recipient's provider spam-folders it.
        #
        # A sending identity the server doesn't declare (SMTP_FROM_EMAIL left blank, or a
        # server record with no login) leaves this at the author's address, i.e. unchanged.
        smtp_identity = smtp_config.get("from_email")
        author_email = author.email if author else None

        # Mail nobody signed — an invitation, a password reset, an order confirmation — comes
        # from the BUSINESS, so it is named after the company whose branding the body already
        # carries. `SMTP_FROM_NAME` is the platform's own name (a deployment-wide default),
        # which made a customer's invitation arrive from "Fullfinity" while the footer beneath
        # it said the company's. It stays as the last resort, for mail with neither.
        company_name = (company.name or "").strip() if company and company.name else None

        builtin = smtp_config.get("provider") == "Built-in"
        if from_email and builtin:
            # Built-in mail may only be sent from the workspace's own address (that is what the
            # sending service is authorized for); a campaign's own address still receives the
            # replies.
            reply_to = reply_to or from_email
            from_email = None
        if from_email:
            envelope_from = from_email
            display_name = from_name
        elif smtp_identity:
            envelope_from = smtp_identity
            # A person who wrote it outranks the company: "Admin <notifications@…>" is who
            # the recipient is actually hearing from.
            display_name = (
                from_name
                or await _author_display_name(author)
                or company_name
                or smtp_config.get("from_name")
            )
            # Replies must reach the person, not the shared mailbox.
            if not reply_to and author_email and author_email != smtp_identity:
                reply_to = author_email
        else:
            envelope_from = author_email
            display_name = from_name or await _author_display_name(author) or company_name

        if not envelope_from:
            raise UserError("No sender email address available.")

        # Create the MIME email message
        msg = MIMEMultipart()
        msg["From"] = email.utils.formataddr((display_name, envelope_from)) if display_name else envelope_from
        msg["To"] = ", ".join(contact_emails)
        msg["Subject"] = subject
        if reply_to:
            msg["Reply-To"] = reply_to
        if list_unsubscribe:
            # RFC 2369 + RFC 8058: a URL the client can POST to for one-click unsubscribe.
            msg["List-Unsubscribe"] = f"<{list_unsubscribe}>"
            msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        if tracking_identifier:
            msg["Message-ID"] = f"<{tracking_identifier}>"

        body_with_tracking = final_body
        if tracking_identifier:
            body_with_tracking = f'{final_body}<meta name="Tracking-Identifier" content="{tracking_identifier}" />'
        # Attach the body content
        body_part = MIMEText(body_with_tracking, "html")
        if inline_logo:
            # A cid: reference resolves against the SAME multipart/related subtree the body is
            # in — put the image beside the body in `mixed` instead and clients show it as a
            # downloadable attachment rather than the header logo. Real attachments stay on the
            # outer `mixed` part, where they belong: they are documents the recipient keeps,
            # not artwork the body renders.
            related = MIMEMultipart("related")
            related.attach(body_part)
            image = MIMEImage(inline_logo["content"], _subtype=inline_logo["subtype"])
            image.add_header("Content-ID", f"<{_LOGO_CID}>")
            image.add_header("Content-Disposition", "inline", filename=inline_logo["filename"])
            related.attach(image)
            msg.attach(related)
        else:
            msg.attach(body_part)

        # Process each attachment
        for attachment in attachments or []:
            file_content = await attachment_bytes(attachment)

            # Check the bytes are actually stored — a row can outlive its file.
            if file_content is None:
                raise UserError(t("File doesn't exist for attachment: {name}", name=attachment.name))

            # Get the MIME type and file extension
            mime_type = attachment.mimetype
            file_extension = mimetypes.guess_extension(mime_type) or ""

            # Check if the attachment name already has an extension
            if not attachment.name.lower().endswith(file_extension):
                file_name_with_extension = f"{attachment.name}{file_extension}"
            else:
                file_name_with_extension = attachment.name

            try:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(file_content)
                encoders.encode_base64(part)
                part.add_header(
                    "Content-Disposition",
                    f'attachment; filename="{file_name_with_extension}"',
                )
                msg.attach(part)
            except Exception as e:
                raise UserError(
                    t(
                        "Failed to attach file {file_name}: {error}",
                        file_name=file_name_with_extension,
                        error=str(e),
                    )
                )

        if builtin:
            from . import _builtin_mail
            await _builtin_mail.check_recipients(contact_emails)
            await _builtin_mail.claim_today()
            try:
                # The From header as written, name and all: SES writes the sender it is given
                # over the message's own From line, so a bare address here arrived as
                # "mail@<host>" with the company's name gone (fullfinity/fullfinity#474).
                await _builtin_mail.send_raw(msg.as_bytes(), msg["From"], contact_emails)
            except FullfinityError:
                raise
            except Exception as e:
                raise UserError(t("Failed to send email: {error}", error=str(e)))
            return

        # Send the email using SMTP config (Basic Auth or XOAUTH2, per the server's auth_type)
        try:
            auth_type = smtp_config.get("auth_type", "Password")
            access_token = None
            # The SMTP envelope sender (MAIL FROM). For OAuth mailboxes it must be the
            # authenticated mailbox — Gmail/Microsoft reject a mismatched MAIL FROM — so it
            # is forced to the connected address regardless of any header-From override.
            #
            # Password servers are deliberately NOT forced. An ordinary send already resolves
            # the envelope to the sending identity above, so there is nothing left to correct;
            # the only case that still differs is an explicit override, and rewriting a
            # campaign's envelope away from its configured address would break DMARC alignment
            # for the domain whose SPF record the admin set up for exactly this.
            smtp_envelope_from = envelope_from
            if auth_type != "Password":
                record = smtp_config.get("record")
                access_token = await record._resolve_access_token() if record else None
                if not access_token:
                    raise UserError(
                        t("Could not obtain an OAuth access token for the mail server — reconnect the mailbox.")
                    )
                if smtp_config.get("from_email"):
                    smtp_envelope_from = smtp_config["from_email"]

            server = _smtp_connect_and_auth(
                smtp_config["server"],
                smtp_config["port"],
                smtp_config["use_ssl"],
                auth_type,
                smtp_config["username"],
                password=smtp_config["password"],
                access_token=access_token,
                allow_unencrypted_login=smtp_config.get("allow_unencrypted_login", False),
            )

            server.sendmail(smtp_envelope_from, contact_emails, msg.as_string())
            server.quit()
        except smtplib.SMTPException as smtp_error:
            raise UserError(t("SMTP error occurred: {error}", error=str(smtp_error)))
        except FullfinityError:
            raise
        except Exception as e:
            raise UserError(t("Failed to send email: {error}", error=str(e)))
