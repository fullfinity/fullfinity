# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from ._email_text import plaintext_email_to_html
import json
import re
import urllib.parse
import base64
import logging

from ._email_layouts import EMAIL_LAYOUTS
from ._outbound_delivery import failure_vals, queue_delivery, queue_missing

logger = logging.getLogger(__name__)

# 1x1 transparent GIF pixel for open tracking
TRACKING_PIXEL_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


class EmailMessage(Model):
    """The unified send layer on the collaborate `Message` table.

    Every outbound communication — email, SMS, WhatsApp — is a `Message` row. A row that
    becomes Queued queues its own background job (`deliver_queued`), so each send is its own
    transaction; `cron_flush` only catches rows that have no job.
    This extension (core, because email is core) owns the channel-agnostic queue/retry
    lifecycle plus the email delivery path. The messaging module adds the phone-specific
    columns and overrides `_deliver_via_provider`; if it isn't installed, email still works
    and the provider hook is simply never reached.
    """

    __inherit__ = "Message"

    # The "queue" is rows in send_state="Queued"/retryable. This composite index lets the
    # send cron seek straight to those rare rows instead of scanning the (ever-growing)
    # Message timeline. (Postgres only walks the Outbound→Queued/Failed slice of the btree.)
    # A partial index `WHERE send_state IN (...)` would be tighter still, but the ORM has no
    # partial-index primitive yet — this gets the seek without an engine change.
    _composite_indexes = [
        ["direction", "send_state"],
    ]

    # ---- channel-agnostic queue lifecycle (shared by email + phone) ----
    delivery_channel = Selection(
        choices=["Email", "SMS", "WhatsApp"], description="Delivery Channel"
    )
    direction = Selection(choices=["Outbound", "Inbound"], description="Direction")
    send_state = Selection(
        # "Withheld" is terminal and not a failure: the message was deliberately not sent
        # because a module's `_withhold_reason` said so at the moment of sending (the
        # recipient opted out after it was queued). It is never retried; `withheld_reason`
        # says why.
        choices=["Queued", "Sending", "Sent", "Delivered", "Read", "Received", "Failed", "Withheld"],
        description="Delivery Status",
    )
    company = ManyToOne("Company", related_name="messages", on_delete="CASCADE", description="Company")
    error_message = Text(description="Delivery Error")
    withheld_reason = Char(max_length=255, description="Withheld Because")
    # A report rendered for the message's record and attached when the email is DELIVERED. A
    # document emailed in the transaction that raised it has no number yet (numbers are taken
    # at commit); rendered then, its PDF would carry the placeholder. Cleared once rendered,
    # so a retried delivery attaches the same PDF rather than a second one.
    attach_report = ManyToOne(
        "ReportAction",
        related_name="pending_email_messages",
        on_delete="SET NULL",
        description="Report to Attach",
    )
    retry_count = Integer(default=0, description="Retry Count")
    max_retries = Integer(default=3, description="Max Retries")
    next_retry_at = Datetime(description="Next Retry At")
    scheduled_at = Datetime(description="Scheduled Send Time")
    sent_at = Datetime(description="Sent At")

    # ---- email-specific delivery fields ----
    recipients = Text(description="Recipients")
    # `recipients` is stored as a JSON array (json.dumps of the address list). This
    # gives views a clean, human-readable "a@x.com, b@y.com" rendering to show instead
    # of the raw ["..."] blob.
    recipients_display = Char(
        max_length=1024,
        calculate="_compute_recipients_display",
        store=True,
        description="To",
    )
    # What to show in a "From" column. `from_email` alone can't fill that role: on an outbound
    # message it is set only for a deliberate sender override (a campaign), so it is empty for
    # ordinary user mail, whose sender is the `author`. Inbound keeps carrying the real external
    # address. One field that reads correctly for all three.
    from_display = Char(
        max_length=1024,
        calculate="_compute_from_display",
        store=True,
        description="From",
    )
    # How the email is dressed at delivery — decided by WHO is speaking, never by a flag each
    # caller remembers to set (see EMAIL_LAYOUTS). A person writing to a person goes out
    # plain; a document or system email goes out in the company's branded frame; a campaign
    # brings its own design. Required on every producer, so a new send path has to say which.
    email_layout = Selection(
        choices=EMAIL_LAYOUTS,
        default="Branded",
        description="Email Layout",
        hint="Personal: a plain email, as a person writes one. Branded: the company's logo and "
             "address around the body. Custom Design: the body is sent exactly as written.",
    )
    # A bulk/campaign send addresses the recipient as its own configured identity and carries
    # a per-recipient one-click unsubscribe URL — set by the producer, emitted at delivery.
    from_name = Char(max_length=255, description="From Name")
    reply_to = Char(max_length=255, description="Reply-To")
    list_unsubscribe = Char(max_length=1024, description="List-Unsubscribe URL")
    # A send that must leave from one particular mailbox — a person's own, connected over OAuth —
    # names it here. Blank: the usual choice (the company's server, else a shared one, else the
    # server configuration).
    mail_server = ManyToOne("OutgoingMailServer", related_name="messages", on_delete="SET NULL",
                            description="Sent Through")
    opened_at = Datetime(description="First Opened At")
    open_count = Integer(default=0, description="Open Count")
    clicked_at = Datetime(description="First Clicked At")
    click_count = Integer(default=0, description="Click Count")
    bounced = Boolean(default=False, description="Bounced")
    bounce_reason = Text(description="Bounce Reason")
    # The recipient reported the email as spam (a complaint relayed by the sending service). Core
    # only records it: consent lives with the modules that collect it, and they react to this
    # field changing through update().
    complained = Boolean(default=False, description="Reported as Spam")

    @Model.calculate("recipients")
    async def _compute_recipients_display(self):
        for record in self:
            raw = record.recipients
            emails = None
            if raw:
                try:
                    parsed = json.loads(raw)
                    emails = parsed if isinstance(parsed, list) else [str(parsed)]
                except (ValueError, TypeError):
                    emails = [raw]
            record.recipients_display = ", ".join(str(e) for e in emails) if emails else ""

    @Model.calculate("from_email", "from_name", "author", "author__name")
    async def _compute_from_display(self):
        for record in self:
            author = record.author
            record.from_display = (
                record.from_name or record.from_email or (author.name if author else None) or ""
            )

    # ---------------- producer ----------------
    async def queue_email(
        cls,
        author,
        contact_emails: list,
        subject: str,
        body: str,
        attachments: list = None,
        tracking_identifier: str = None,
        *,
        layout: str,
        company=None,
        message=None,
        scheduled_at=None,
        model: str = None,
        document: int = None,
        contacts: list = None,
        mail_server=None,
        list_unsubscribe: str = None,
        attach_report: int = None,
        from_name: str = None,
    ):
        """Queue an email send. If a collaboration `message` is supplied (the common case from
        the composer), that very row becomes the queued email — one row is both the timeline
        entry and the send job. Otherwise a standalone email Message is created (e.g. password
        resets, which aren't anchored to a record). The body is kept clean for display; the
        signature / tracking-pixel / link-wrapping are applied transiently at send time.

        `model`/`document` anchor a programmatic send to the record it is about — the composer
        sets them for free, but a send raised in code has no form behind it. Anchoring is what
        lets delivery resolve a portal link for the customer (see `_resolve_portal_link`), so
        an order confirmation raised by the storefront carries the same "View Online" button a
        quote emailed by hand does. `contacts` (Contact records or ids) names WHO was written
        to, which the composer also supplies for free — delivery reads it to localize that
        chrome into the reader's language rather than the sending cron's.

        `mail_server` (an OutgoingMailServer or its id) sends through that mailbox instead of
        the company's usual one — a person's own connected inbox, so the email is from them and
        their replies come back to them. `list_unsubscribe` is the per-recipient one-click
        unsubscribe URL, emitted as the List-Unsubscribe header.

        `layout` is one of EMAIL_LAYOUTS and has no default on purpose: whether an email reads
        as a person or as the business is the producer's to say, and a default is how a typed
        reply ended up framed like a newsletter."""
        if layout not in EMAIL_LAYOUTS:
            raise InternalError(  # i18n: diagnostic — API misuse, read by the developer
                f"queue_email: layout must be one of {EMAIL_LAYOUTS}, got {layout!r}."
            )
        # Every email is sent as HTML. A body written as plain text — paragraphs separated by
        # blank lines, a link on its own — arrived as one run-on block with the link bare, so it
        # is turned into paragraphs and links here, the one door every email comes through.
        body = plaintext_email_to_html(body)
        if message is not None:
            await message.update(
                delivery_channel="Email",
                direction="Outbound",
                send_state="Queued",
                recipients=json.dumps(contact_emails),
                email_layout=layout,
                company=company,
                scheduled_at=scheduled_at or utc_now(),
                **({"mail_server": mail_server if isinstance(mail_server, int) else mail_server.id}
                   if mail_server else {}),
                **({"list_unsubscribe": list_unsubscribe} if list_unsubscribe else {}),
                **({"attach_report": attach_report} if attach_report else {}),
                **({"from_name": from_name} if from_name else {}),
            )
            if attachments:
                await message.update(attachments=[["link", a.id] for a in attachments])
            return message

        author_contact = None
        if author:
            await author.fetch_related("contact")
            author_contact = author.contact

        # `from_email` is deliberately NOT set to the author's address. On an outbound message
        # the field means "send as exactly this instead of the server's identity" — a campaign's
        # own address — and the `author` FK already records who wrote it. Stamping the author
        # here made an ordinary send indistinguishable from a deliberate override at delivery,
        # which is what stopped the sending identity from ever being applied. (Inbound is the
        # mirror image: there `from_email` is the external sender and often the only record of
        # them, since such a sender has no Contact.)
        msg = await cls.create(
            content=body,
            name=subject,
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            author=author_contact.id if author_contact else None,
            recipients=json.dumps(contact_emails),
            tracking_identifier=tracking_identifier,
            email_layout=layout,
            company=company,
            scheduled_at=scheduled_at or utc_now(),
            send_state="Queued",
            model=model,
            document=document,
            mail_server=(mail_server if isinstance(mail_server, int) else mail_server.id) if mail_server else None,
            list_unsubscribe=list_unsubscribe,
            attach_report=attach_report,
            # The sender's display name for this email alone; blank keeps the usual choice (the
            # author, else the company). Delivery reads it (`_deliver_email`).
            from_name=from_name,
        )
        if attachments:
            await msg.update(attachments=[["link", a.id] for a in attachments])
        if contacts:
            # Relational writes take command notation — a bare list is evaluated and then
            # silently dropped before it reaches the join table.
            await msg.update(
                contacts=[["link", c if isinstance(c, int) else c.id] for c in contacts]
            )
        return msg

    # ---------------- send lifecycle ----------------
    async def send_now(self):
        """Send this queued message. Channel-agnostic: state transitions + retry live here,
        the actual delivery is dispatched by channel."""
        if self.direction != "Outbound":
            return self
        # Consent is decided when the message LEAVES, not only when it was queued: a send is
        # often queued hours ahead (a campaign staggers its batch, an automation schedules a
        # step), and an opt-out that arrives in between must still stop it.
        reason = await self._withhold_reason()
        if reason:
            await self._withhold(reason)
            return self
        await self.update(send_state="Sending")
        try:
            extra = await self._deliver() or {}
            # A delivery hook that learns from the transport that the recipient has opted out
            # (a carrier refusing an opted-out number) answers with `withheld_reason`: the
            # message is settled as Withheld, never as a failure to retry.
            withheld = extra.pop("withheld_reason", None)
            if withheld:
                await self._withhold(withheld)
                return self
            await self.update(send_state="Sent", sent_at=utc_now(), error_message=None, **extra)
        except Exception as e:
            await self._mark_failed(str(e))
        return self

    async def _withhold_reason(self):
        """Why this message must not be sent now, or None to send it. Called by `send_now`
        immediately before delivery, for every outbound message on every channel.

        Core has no opinion: consent lives with the modules that record it (the campaign
        suppression list, the SMS STOP keyword), and each extends this hook — calling super
        first and returning its reason when it has one."""
        return None

    async def _withhold(self, reason):
        """Settle a message that `_withhold_reason` stopped: Withheld (terminal — the queue
        never picks it up again and it is not counted as a failure), with the reason.
        Extended by modules that keep their own ledger of the send (campaign recipients)."""
        await self.update(
            send_state="Withheld", withheld_reason=(reason or "")[:255], error_message=None, next_retry_at=None,
        )

    async def _deliver(self):
        """Dispatch the real send by channel. Returns the vals to record on the sent message;
        ``{"withheld_reason": "…"}`` instead means the transport refused because the
        recipient opted out, and the message becomes Withheld. Email is delivered here; phone channels go
        through `_deliver_via_provider`, which the messaging module overrides."""
        from fullfinity.engine.environment import is_live
        from fullfinity.engine.logging import logger

        # Only the live database: a copy of the database (or a non-production process) never transmits to
        # real recipients. Suppressed here — the single messaging choke — so a staging copy, a
        # restored dump or a demo session physically cannot email or message a customer.
        if not await is_live():
            logger.warning(
                f"[not live] Suppressed outbound {self.delivery_channel} message "
                f"{self.id} in a non-production environment")
            return {}  # marked Sent by send_now, but nothing is transmitted

        if self.delivery_channel == "Email":
            return await self._deliver_email()
        return await self._deliver_via_provider()

    async def _deliver_via_provider(self):
        raise NotImplementedError(
            f"No delivery provider is installed for channel {self.delivery_channel!r}."
        )

    async def _deliver_email(self):
        """Email delivery: build the final body (signature + tracking) transiently — never
        stored, so the collaboration keeps showing the clean body — then hand off to the SMTP send."""
        recipients = json.loads(self.recipients) if self.recipients else []
        if not recipients:
            raise UserError("Email has no recipients.")
        await self.fetch_related("author", "company", "attachments", "contacts")
        if self.attach_report_id and self.model and self.document:
            # Rendered now, after the commit that numbered the document — in the reader's
            # language — then attached and the request cleared, so a retry reuses this PDF.
            pdf = await get_model("EmailTemplate").render_report_attachment(
                self.attach_report_id, self.model, self.document,
                contact=(self.contacts or [None])[0],
            )
            await self.update(attachments=[["link", pdf.id]], attach_report=None)
            await self.fetch_related("attachments")

        author_user = None
        if self.author:
            author_user = await get_model("User").filter(contact=self.author_id).first()

        # Resolve the branding company here rather than letting the send fall back to the
        # environment's, so the sign-off below and the wrapper agree on one company — and
        # prefetch what the wrapper's template reads off it. The author's own company is
        # consulted before the environment's because the queue delivers on a cron, whose
        # environment is the scheduler's rather than the sender's.
        company_id = (
            self.company_id
            or (author_user.default_company_id if author_user else None)
            or (env_ctx.get().company_id if env_ctx.get() else None)
        )
        company = None
        if company_id:
            company = (
                await get_model("Company").filter(id=company_id).prefetch_related("state", "country").first()
            )

        final_body = self.content or ""
        portal_url = await self._resolve_portal_link()
        if portal_url:
            final_body = await self._insert_portal_link(final_body, portal_url, company)
        signoff = self._resolve_signoff(company, author_user)
        if signoff:
            final_body = self._insert_signature(final_body, signoff)
        final_body = await self._add_tracking_pixel(final_body)
        final_body = await self._wrap_links_for_tracking(final_body)

        await get_model("OutgoingMailServer")._send_email_direct(
            author=self.author,
            contact_emails=recipients,
            subject=self.name or "",
            body=final_body,
            attachments=list(self.attachments or []),
            tracking_identifier=self.tracking_identifier,
            layout=self.email_layout,
            company=company,
            # The body was already rendered in the recipient's language, and the portal
            # button and sign-off above were translated into it too. The branding wrapper is
            # the last piece that wasn't — without this it would frame a French or Arabic
            # message in an English footer, and declare the wrong `dir` on the document.
            language_id=await self._recipient_language_id(),
            from_email=self.from_email or None,
            from_name=self.from_name or None,
            reply_to=self.reply_to or None,
            list_unsubscribe=self.list_unsubscribe or None,
            mail_server=await self._chosen_mail_server(),
        )
        return {}

    async def _chosen_mail_server(self):
        """The mailbox this message was told to leave from, or None for the usual choice."""
        if not self.mail_server_id:
            return None
        return await get_model("OutgoingMailServer").filter(id=self.mail_server_id).first()

    async def _mark_failed(self, error):
        vals = failure_vals(self.retry_count, self.max_retries)
        await self.update(send_state="Failed", error_message=str(error), **vals)

    async def action_retry(self):
        """Manually re-queue a failed/pending send; it is sent again within seconds."""
        if self.send_state in ["Queued", "Failed"]:
            await self.update(retry_count=0, next_retry_at=None, send_state="Queued", error_message=None)

    async def create(cls, records):
        result = await super().create(records)
        for message in result:
            if message.direction == "Outbound" and message.send_state == "Queued":
                await queue_delivery(message, at=message.scheduled_at)
        return result

    async def update(cls, records, **vals):
        """A message that becomes Queued (re-queued, or queued on an existing row) queues its
        send."""
        newly = [r for r in records if r.send_state != "Queued"] if vals.get("send_state") == "Queued" else []
        result = await super().update(records, **vals)
        for message in newly:
            if message.direction == "Outbound":
                await queue_delivery(message, at=message.scheduled_at)
        return result

    async def deliver_queued(self):
        """Send this message if it is due — its own background job. Safe to run twice: a message
        that is no longer waiting (sent, withheld, or not due yet) is left alone."""
        if self.direction != "Outbound":
            return
        now = utc_now()
        due = self.send_state == "Queued" or (
            self.send_state == "Failed" and self.next_retry_at is not None and self.next_retry_at <= now)
        if not due:
            return
        if self.scheduled_at and self.scheduled_at > now:
            await queue_delivery(self, at=self.scheduled_at)   # rescheduled after it was queued
            return
        await self.send_now()
        if self.send_state == "Failed" and self.next_retry_at:
            await queue_delivery(self, at=self.next_retry_at)

    async def cron_flush(cls):
        """The safety net behind the per-message jobs: queue a send for any due message that has
        none waiting. Sending itself is never done here — one message per job."""
        now = utc_now()
        return await queue_missing("Message", (
            Q(direction="Outbound")
            & (Q(scheduled_at__lte=now) | Q(scheduled_at__isnull=True))
            & (
                Q(send_state="Queued")
                | (Q(send_state="Failed") & Q(next_retry_at__neq=None) & Q(next_retry_at__lte=now))
            )
        ))

    # ---------------- email tracking transforms (applied at send, not stored) ----------------
    def _resolve_signoff(self, company, author_user):
        """The one sign-off an email closes with: the sending person's signature, or nothing.

        Never the company name. A branded email already names the company in its header (or
        its logo) and in the address line beneath the card; signing off with it as well printed
        it three times. A personal email is from a person, so it closes with their signature.
        No email template signs itself off either — it happens here, once, for every send.

        Returns HTML, or None: no author (system mail is signed by the frame it arrives in),
        an author with no signature, or a Custom Design body, which carries its own footer."""
        if self.email_layout == "Custom Design":
            return None
        if author_user and author_user.signature:
            return author_user.signature
        return None

    async def _resolve_portal_link(self):
        """The customer-facing URL for the record this message is about, or None.

        Core owns the send but knows nothing about the portal, so this is a hook rather than
        an import: the portal module extends `Message` and overrides it to mint a magic-link
        token for `self.model`/`self.document`. With the portal uninstalled — or the message
        not anchored to a record, or its model not published to the portal — it stays None
        and no button is emitted.

        It lives here for the same reason `_resolve_signoff` does. A "view this online" link
        is chrome every customer-facing document wants, and putting it in each email template
        would mean seven bodies to keep in step, nothing at all for an ad-hoc message typed
        into the record's messages, and no link on a body a customer has since edited.
        """
        return None

    async def _insert_portal_link(self, body: str, url: str, company) -> str:
        """Append a "view online" button, unless the body already links to the portal.

        The skip matters: a template author who wants the link somewhere specific puts it
        there themselves, and this must not then stamp a second one underneath.
        """
        if "/portal/" in body:
            return body

        label = await self._recipient_text("View Online")
        # `brand_color` is a company-scoped Configuration setting, not a Company column — the
        # helper reads it the one way every branded surface does (header, button, reports).
        from ._branding import on_brand_text, resolve_brand_color

        brand = await resolve_brand_color(company.id if company else None)
        ink = on_brand_text(brand)

        button = (
            '<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
            'style="margin: 24px 0;"><tr>'
            f'<td align="center" bgcolor="{brand}" style="border-radius: 6px;">'
            f'<a href="{url}" style="display: inline-block; padding: 12px 28px; '
            'font-family: Arial, Helvetica, sans-serif; font-size: 15px; font-weight: 600; '
            f'color: {ink}; text-decoration: none; border-radius: 6px;">{label}</a>'
            "</td></tr></table>"
        )
        return self._insert_before_footer(body, button)

    async def _recipient_language_id(self):
        """The language of the contact this message is addressed to, or None.

        The same lookup the body renderer uses (`language_settings_for`), so the body, the
        delivery-time chrome and the branding wrapper all land on ONE language instead of
        each resolving its own.
        """
        from fullfinity.engine.jinja_filters import get_contact_language_settings

        contact = next(iter(self.contacts or []), None)
        if not contact:
            return None
        _date_format, language_id = await get_contact_language_settings(env_ctx.get(), contact.id)
        return language_id

    async def _recipient_text(self, text: str) -> str:
        """Translate delivery-time chrome into the RECIPIENT's language.

        `t()` resolves against the *current user*, which on the send cron is the scheduler —
        so a French customer's invoice would carry an English button under a body the
        template renderer had already translated for them. Resolve the same way that
        renderer does instead: off the addressed contact.
        """
        from fullfinity.engine.jinja_filters import load_translations_for_language

        language_id = await self._recipient_language_id()
        if not language_id:
            return text
        translations = await load_translations_for_language(env_ctx.get(), language_id)
        return translations.get(text, text)

    def _insert_signature(self, body: str, signature: str) -> str:
        """Insert the user signature before the company footer."""
        if not signature:
            return body
        # Spacing only — no rule above it. A signature is the end of the letter, not a
        # separate section, and in a branded email the card's own footer follows it.
        signature_html = f'<div style="margin-top: 24px;">{signature}</div>'
        return self._insert_before_footer(body, signature_html)

    def _insert_before_footer(self, body: str, html: str) -> str:
        """Splice `html` in just above the branding footer, or append it when there is none.

        Delivery-time chrome (the portal button, then the sign-off) is added in the order it
        should read, and each piece lands above the footer — so a body wrapped by the branded
        template keeps its address block last, and a bare body simply grows at the end.
        """
        footer_marker = "<!-- Footer -->"
        alt_footer_marker = '<td style="padding: 20px 30px; background-color: #f8f9fa;'
        if footer_marker in body:
            return body.replace(footer_marker, html + footer_marker)
        elif alt_footer_marker in body:
            return body.replace(alt_footer_marker, html + alt_footer_marker)
        elif "</body>" in body:
            return body.replace("</body>", html + "</body>")
        return body + html

    async def _add_tracking_pixel(self, body: str) -> str:
        """Add a 1x1 tracking pixel for open tracking."""
        from fullfinity.engine.middleware import get_base_url

        base_url = await get_base_url()
        if not base_url or not self.tracking_identifier:
            return body
        pixel_url = f"{base_url}/api/email/track/open/{self.tracking_identifier}"
        pixel_html = f'<img src="{pixel_url}" width="1" height="1" style="display:none" alt="" />'
        if "</body>" in body:
            return body.replace("</body>", pixel_html + "</body>")
        return body + pixel_html

    async def record_delivery_problem(cls, tracking_id, reason, complaint=False):
        """Mark the email `tracking_id` as bounced (undeliverable) or reported as spam.

        The one way a delivery problem reaches an email — the provider webhook and the Cloud
        sending service's relayed notifications both call it. Idempotent: a repeated notification
        writes the same values. Returns whether the email was found."""
        email = await cls.filter(tracking_identifier=(tracking_id or "").strip("<>")).first()
        if not email:
            return False
        if complaint:
            await email.update(complained=True)
        else:
            await email.update(bounced=True, bounce_reason=reason)
        return True

    def bounce_webhook_token(cls) -> str:
        """This database's token for the bounce webhook — derived, not stored, so there is
        nothing to rotate by hand: it changes with SECRET_KEY. Per database, because one server
        can host several and each must accept only its own provider's notifications."""
        import hashlib
        import hmac

        key = str(get_config("SECRET_KEY")).encode()
        db_name = env_ctx.get().db_name
        return hmac.new(key, f"bounce-webhook:{db_name}".encode(), hashlib.sha256).hexdigest()[:40]

    def click_signature(cls, tracking_id: str, url: str) -> str:
        """The signature a tracked link carries: proof that THIS email put THIS address behind
        the click-tracking redirect. Without it the redirect would send anyone anywhere under our
        domain — an open redirect phishing links borrow a trusted name from."""
        import hashlib
        import hmac

        from fullfinity.engine.utils import database_signing_key

        return hmac.new(
            database_signing_key(), f"click:{tracking_id}:{url}".encode(), hashlib.sha256
        ).hexdigest()[:32]

    async def _wrap_links_for_tracking(self, body: str) -> str:
        """Wrap links with click-tracking redirects."""
        from fullfinity.engine.middleware import get_base_url

        base_url = await get_base_url()
        if not base_url or not self.tracking_identifier:
            return body

        def replace_link(match):
            original_url = match.group(1)
            if "track/open" in original_url or "track/click" in original_url:
                return match.group(0)
            if original_url.startswith("mailto:") or original_url.startswith("tel:"):
                return match.group(0)
            encoded_url = urllib.parse.quote(original_url, safe="")
            sig = self.click_signature(self.tracking_identifier, original_url)
            tracking_url = (f"{base_url}/api/email/track/click/{self.tracking_identifier}"
                            f"?url={encoded_url}&sig={sig}")
            return f'href="{tracking_url}"'

        return re.sub(r'href="([^"]+)"', replace_link, body)
