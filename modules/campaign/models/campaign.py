# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from datetime import datetime
import json
import logging
import uuid

from ._render import render_body, assemble_email, DEFAULT_BRAND
from ._tokens import make_token

logger = logging.getLogger(__name__)


class Campaign(Model):
    """A single send-out to an audience over one channel — the marketing-campaign record.

    Sending does not add a mailing spool: a background job (``send``) resolves the audience and
    writes one ``Message`` row per recipient (``send_state="Queued"``), each of which is sent by
    its own background job. Stats read back through ``CampaignRecipient ↔ Message.tracking_identifier``
    and are folded up by ``cron_rollup_stats``. The email body is a block document
    (``body_arch``) compiled by the render pipeline in ``_render.py``.
    """

    _verbose_name = "Campaign"
    _order_by = ["created_date DESC"]
    _track = True
    _collaborate = True
    # Once it has gone out (or is going out), the campaign is what its recipients received:
    # editing the subject, body or audience afterwards would make the record and the stats
    # describe a mail nobody got. A Failed campaign stays editable (and deletable) — it may
    # never have sent at all. `ab_winner_variant` is chosen on a Testing campaign, in the
    # same write that moves it on to Sending, and that write is judged against Testing.
    _controlled_edits = [{
        "rows": False,
        "id": "sent",
        "condition": "Q(state__in=['Testing', 'Sending', 'Sent'])",
        "exclusions": ["state", "ab_winner_variant"],
        "message": "This campaign has been sent and can't be changed. Duplicate it to send a new version.",
    }]

    name = Char(max_length=255, required=True, description="Name")
    subject = Char(max_length=500, description="Subject", hint="Supports merge fields, e.g. {{ contact.name }}")
    preview_text = Char(max_length=255, description="Preview Text", hint="Inbox preheader shown after the subject")
    # Seeded from the Campaigns settings' sender defaults; each campaign can still override.
    from_name = Char(max_length=255, description="From Name",
                     default=lambda self: self._default_sender("campaign_from_name"))
    from_email = Char(max_length=255, description="From Email",
                      default=lambda self: self._default_sender("campaign_from_email"))
    reply_to = Char(max_length=255, description="Reply-To",
                    default=lambda self: self._default_sender("campaign_reply_to"))
    channel = Selection(
        choices=["Email", "SMS", "WhatsApp"],
        default="Email",
        description="Channel",
        hint="SMS and WhatsApp need the Messaging app installed",
    )

    body_arch = JSON(description="Email Body (blocks)")
    body_html = Text(description="Compiled Body HTML")

    target_model = ManyToOne(
        "ModelRegistry", related_name="campaigns", on_delete="SET NULL", description="Target Model",
        hint="What we send to — defaults to Contact",
        # A campaign sends to records with an address. A junction table holds two foreign
        # keys and nobody to mail.
        filter="Q(is_through_table=False)",
        # Shown, not implied: the recipient filter is built against this model, and a blank
        # one left the filter builder with no fields to offer while sends went to Contacts.
        default=lambda self: self._default_target_model(),
    )
    audience_mode = Selection(
        choices=["Audience Lists", "Filtered Records"],
        default="Audience Lists",
        description="Audience",
    )
    audience_lists = ManyToMany(
        "AudienceList", through="FkCampaignAudienceList", related_name="campaigns", description="Lists",
    )
    recipient_filter = JSON(description="Recipient Filter")

    state = Selection(
        choices=["Draft", "Scheduled", "Testing", "Sending", "Sent", "Failed"],
        default="Draft",
        description="Status",
    )
    scheduled_at = Datetime(description="Scheduled At")
    sent_at = Datetime(description="Sent At")
    company = ManyToOne("Company", related_name="campaigns", on_delete="CASCADE", description="Company", required=True, default=lambda self: get_user_company(self))

    # Staggered delivery: cap the send rate so a large blast doesn't starve transactional
    # email on the shared queue. 0 = send as fast as the queue drains.
    stagger_per_hour = Integer(default=0, description="Max Sends per Hour")

    # --- A/B testing ---
    ab_testing = Boolean(default=False, description="A/B Test")
    ab_variants = OneToMany("CampaignVariant", "campaign", description="Variants", clone=True)
    ab_sample_percentage = Float(
        default=20.0, description="Test Sample %", hint="Portion of the audience used to find the winner",
    )
    ab_winner_metric = Selection(
        choices=["Open Rate", "Click Rate"], default="Open Rate", description="Winning Metric",
    )
    ab_winner_selection = Selection(
        choices=["Automatic", "Manual"], default="Automatic", description="Winner Selection",
    )
    ab_test_after_hours = Integer(default=4, description="Decide Winner After (hours)")
    ab_test_started_at = Datetime(description="Test Started At")
    ab_winner_variant = ManyToOne(
        "CampaignVariant", related_name="won_campaigns", on_delete="SET NULL", description="Winning Variant",
    )

    # UTM attribution — plain until campaign_crm reconciles the shared vocabulary.
    utm_campaign = Char(max_length=255, description="UTM Campaign")
    utm_source = Char(max_length=255, description="UTM Source")
    utm_medium = Char(max_length=255, description="UTM Medium")

    # Rolled-up stats. Five counts over ONE relation, so they share a single grouped query
    # with a FILTER clause each and no recipient row is fetched — a campaign with 100k
    # recipients used to build 100k objects to produce five integers, on every recompute.
    # The derived figures below are then arithmetic over those five, not a second pass.
    sent_count = Integer(
        aggregate=Count("recipients", filter=Q(state__nin=["Outgoing", "Failed", "Suppressed", "Cancelled"])),
        store=True, description="Sent",
    )
    opened_count = Integer(
        aggregate=Count("recipients", filter=Q(opened=True)), store=True, description="Opened"
    )
    clicked_count = Integer(
        aggregate=Count("recipients", filter=Q(clicked=True)), store=True, description="Clicked"
    )
    bounced_count = Integer(
        aggregate=Count("recipients", filter=Q(bounced=True)), store=True, description="Bounced"
    )
    unsubscribe_count = Integer(
        aggregate=Count("recipients", filter=Q(unsubscribed=True)),
        store=True, description="Unsubscribed",
    )
    # Queued, then withheld at send time because the recipient opted out in between — not
    # sent, and not a failure either.
    suppressed_count = Integer(
        aggregate=Count("recipients", filter=Q(state="Suppressed")),
        store=True, description="Suppressed",
    )
    delivered_count = Integer(calculate="_compute_derived_stats", store=True, description="Delivered")
    open_rate = Float(calculate="_compute_derived_stats", store=True, description="Open Rate")
    click_rate = Float(calculate="_compute_derived_stats", store=True, description="Click Rate")
    bounce_rate = Float(calculate="_compute_derived_stats", store=True, description="Bounce Rate")

    # Generated from the audience at send; each row is a send the queue owns.
    recipients = OneToMany("CampaignRecipient", "campaign", description="Recipients", readonly=True)

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result

    @Model.calculate("sent_count", "bounced_count", "opened_count", "clicked_count")
    async def _compute_derived_stats(self):
        """Delivered and the three rates — arithmetic over the counts above.

        Nothing is fetched here: every input is a column this record already carries, so a
        recompute costs no query at all.
        """
        for record in self:
            sent = record.sent_count
            bounced = record.bounced_count
            record.delivered_count = max(sent - bounced, 0)
            base = record.delivered_count or sent or 0
            record.open_rate = round(100.0 * record.opened_count / base, 2) if base else 0.0
            record.click_rate = round(100.0 * record.clicked_count / base, 2) if base else 0.0
            record.bounce_rate = round(100.0 * bounced / sent, 2) if sent else 0.0

    # -------------------------------------------------------------- helpers

    async def _default_sender(self, setting):
        """A new campaign's sender field, from the Campaigns settings (blank when unset)."""
        return await get_model("Configuration").get_config(setting) or None

    async def _default_target_model(self):
        """Contact — what a campaign sends to unless told otherwise."""
        return await get_model("ModelRegistry").filter(model="Contact").first()

    async def _target_model_name(self) -> str:
        """The model we send to — defaults to Contact when unset.

        Fetched, not read raw: an unfetched set FK is a proxy that has no `model` to read."""
        if self.target_model_id:
            await self.fetch_related("target_model")
            if self.target_model is not None:
                return self.target_model.model or "Contact"
        return "Contact"

    async def _brand_tokens(self) -> dict:
        """Brand tokens for the render pipeline. Company-branding overrides can be layered
        here (logo/colours); Phase 1 uses the monochrome defaults so a fresh campaign is
        on-brand out of the box."""
        return dict(DEFAULT_BRAND)

    async def _block_templates(self) -> dict:
        """`{identifier: (template_str, default_settings)}` for every active email block —
        the palette the body_arch draws from."""
        EmailBlock = get_model("EmailBlock")
        blocks = await EmailBlock.filter(active=True).all()
        return {b.identifier: (b.template, b.default_settings or {}) for b in blocks}

    async def _resolve_contact(self, record):
        """Resolve the Contact + email for a target record. A Contact target IS the contact;
        another model is expected to carry a `contact` relation and/or an `email`."""
        model_name = await self._target_model_name()
        if model_name == "Contact":
            return record, (record.email or "").strip()
        contact = None
        if "contact" in record._fields:
            await record.fetch_related("contact")
            contact = record.contact
        email = ""
        if "email" in record._fields and record.email:
            email = record.email.strip()
        elif contact and contact.email:
            email = contact.email.strip()
        return contact, email

    async def _candidate_records(self):
        """The raw target rows before consent filtering — list membership (Confirmed, not
        opted-out) for Audience Lists mode, or the filter-matched model rows for Filtered
        Records mode."""
        model_name = await self._target_model_name()
        Model_ = get_model(model_name)
        if self.audience_mode == "Audience Lists":
            await self.fetch_related("audience_lists")
            list_ids = [l.id for l in (self.audience_lists or [])]
            if not list_ids:
                return []
            ListSubscription = get_model("ListSubscription")
            subs = await ListSubscription.filter(
                Q(audience_list__in=list_ids) & Q(opt_out=False) & Q(opt_in_state="Confirmed")
            ).prefetch_related("contact").all()
            # De-dupe a contact that is on several targeted lists.
            seen, out = set(), []
            for s in subs:
                if s.contact_id and s.contact_id not in seen:
                    seen.add(s.contact_id)
                    out.append(s.contact)
            return out
        # Filtered Records: evaluate the stored filter group per row (bounded fetch).
        rows = await Model_.filter().all()
        recipient_filter = self.recipient_filter
        if not recipient_filter:
            return rows
        from fullfinity.engine.filter_utils import evaluate_filter_group
        # Not caught per row. The evaluator raises for a filter it cannot answer, on purpose —
        # catching that here turned a broken segment into an audience of nobody (or of a
        # quiet subset), reported as "no eligible recipients" instead of as the filter fault.
        return [r for r in rows if await evaluate_filter_group(recipient_filter, r)]

    # ---- channel hooks (Email is the base; campaign_messaging overrides for SMS/WhatsApp) ----

    def _channel_supported(self) -> bool:
        """Whether this campaign's channel can be sent by the currently-installed modules.
        Base ships Email only; the campaign_messaging bridge extends this for SMS/WhatsApp."""
        return self.channel == "Email"

    async def _resolve_recipient(self, record):
        """(contact, normalized_address) for a target row on the current channel. Base is the
        email address (lowercased); the phone bridge returns the normalized number."""
        contact, email = await self._resolve_contact(record)
        return contact, ((email or "").strip().lower() or None)

    async def _address_suppressed(self, addresses: set) -> set:
        """The subset of addresses on the global suppression list, normalized to match
        ``_resolve_recipient``. Base checks emails; the phone bridge checks numbers."""
        return await get_model("SuppressionList").suppressed_emails(list(addresses))

    async def _consent_withdrawn(self, recipient):
        """Why this campaign's queued send to ``recipient`` must no longer go, or None.

        Asked by `Message.send_now` the moment the row leaves the queue — the same consent
        `_resolve_recipients` applied at enqueue, re-read now, because a staggered or
        automation-scheduled send can wait hours and the recipient may have opted out since:
        their address joined the suppression list (unsubscribe link, STOP reply, hard bounce),
        or they opted out of every one of this campaign's lists on the preferences page.

        A recipient with no subscription to the campaign's lists at all (an automation step
        reaches its participant directly) is not withheld for that — only an opt-out is."""
        address = recipient.number if self._recipient_snapshot_field() == "number" else recipient.email
        if address and address in await self._address_suppressed({address}):
            return t(
                "{address} opted out after this message was queued and is on the suppression list.",
                address=address,
            )
        if self.audience_mode == "Audience Lists" and recipient.contact_id:
            await self.fetch_related("audience_lists")
            list_ids = [l.id for l in (self.audience_lists or [])]
            if list_ids:
                subs = await get_model("ListSubscription").filter(
                    Q(audience_list__in=list_ids) & Q(contact=recipient.contact_id)
                ).all()
                if subs and all(s.opt_out for s in subs):
                    return t("The recipient unsubscribed from this campaign's lists after this message was queued.")
        return None

    async def _already_sent_addresses(self) -> set:
        """Addresses already a recipient of THIS campaign — the re-send dedup guard."""
        recs = await get_model("CampaignRecipient").filter(campaign=self.id).all()
        return {r.email for r in recs if r.email}

    async def _channel_eligible(self, record, contact, address) -> bool:
        """Per-recipient channel gate beyond suppression. Base always eligible; WhatsApp uses
        it to drop contacts outside the 24h window with no approved template."""
        return True

    def _recipient_snapshot_field(self) -> str:
        """Which CampaignRecipient field stores the address snapshot for this channel."""
        return "email"

    async def _resolve_recipients(self):
        """The final send list: candidate rows resolved to (record, contact, address), minus
        the global suppression list, minus channel-ineligible rows, minus anyone already a
        recipient of THIS campaign (the re-send dedup guard), minus blank/duplicate addresses."""
        candidates = await self._candidate_records()
        resolved, addresses = [], []
        for record in candidates:
            contact, address = await self._resolve_recipient(record)
            if not address:
                continue
            if not await self._channel_eligible(record, contact, address):
                continue
            resolved.append((record, contact, address))
            addresses.append(address)

        suppressed = await self._address_suppressed(set(addresses))
        already = await self._already_sent_addresses()

        final, seen = [], set()
        for record, contact, address in resolved:
            if address in suppressed or address in already or address in seen:
                continue
            seen.add(address)
            final.append((record, contact, address))
        return final

    async def render_for(self, record, contact=None, *, unsubscribe_url="#", inline=True, variant=None):
        """Render the per-recipient email HTML: block body (with the recipient in the merge
        context) → skeleton → brand var resolution → inline. The unsubscribe link is injected
        by the wrapper, never hand-placed. An A/B ``variant`` overrides the subject/body when
        it carries its own (a variant with no body reuses the campaign body — a subject test)."""
        templates = await self._block_templates()
        brand = await self._brand_tokens()
        context = {"record": record, "contact": contact, "campaign": self}
        body_arch = (variant.body_arch if variant and variant.body_arch else self.body_arch) or []
        subject = (variant.subject if variant and variant.subject else self.subject) or self.name
        body = render_body(body_arch, templates, context, preview=not inline)
        address = ""
        if self.company_id:
            await self.fetch_related("company")
            if self.company:
                address = self.company.name or ""
        return assemble_email(
            body,
            subject=subject,
            preview_text=self.preview_text or "",
            unsubscribe_url=unsubscribe_url,
            address=address,
            brand=brand,
            inline=inline,
        )

    async def _unsubscribe_url(self, contact_id) -> str:
        base = await get_base_url()
        token = make_token("unsub", contact_id, 0, campaign_id=self.id)
        return f"{base}/campaign/unsubscribe/{token}"

    # Smart-button openers — the form's Recipients/Opened/Clicked counts are linkButtons that
    # click through to the filtered recipient ledger, not read-only fields dumped on the form.
    async def action_view_recipients(self):
        return await get_action(identifier="campaign_recipient_action", global_filter=f"Q(campaign={self.id})")

    async def action_view_opened(self):
        return await get_action(identifier="campaign_recipient_action", global_filter=f"Q(campaign={self.id}) & Q(opened=True)")

    async def action_view_clicked(self):
        return await get_action(identifier="campaign_recipient_action", global_filter=f"Q(campaign={self.id}) & Q(clicked=True)")

    async def action_view_suppressed(self):
        return await get_action(
            identifier="campaign_recipient_action", global_filter=f"Q(campaign={self.id}) & Q(state='Suppressed')"
        )

    # -------------------------------------------------------------- email builder API

    async def action_open_email_builder(self):
        """Open the visual email builder for this campaign (drag-and-drop block editor)."""
        return {"type": "url", "url": f"/app/campaign/email-builder/{self.id}", "target": "self"}

    async def dashboard_data(cls, start=None, end=None):
        """Portfolio analytics for the Campaign Analytics board: aggregate KPIs + a per-campaign
        row (delivered → opened → clicked funnel + rates). Reads the already-computed stat fields;
        scoped to campaigns that have sent so the board stays cheap and meaningful — and, given
        `start`/`end`, to those sent in [start, end), so the funnel and list match the cards."""
        sent = Q(state__in=["Sending", "Sent"])
        if start is not None:
            sent &= Q(sent_at__gte=start)
        if end is not None:
            sent &= Q(sent_at__lt=end)
        campaigns = await cls.filter(sent).order_by("sent_at DESC").limit(50).all()
        rows = []
        tot = {"sent": 0, "delivered": 0, "opened": 0, "clicked": 0, "bounced": 0, "unsubscribed": 0}
        for c in campaigns:
            rows.append({
                "id": c.id,
                "name": c.name,
                "state": c.state,
                "channel": c.channel,
                "sent": c.sent_count,
                "delivered": c.delivered_count,
                "opened": c.opened_count,
                "clicked": c.clicked_count,
                "bounced": c.bounced_count,
                "unsubscribed": c.unsubscribe_count,
                "open_rate": c.open_rate,
                "click_rate": c.click_rate,
                "sent_at": c.sent_at.isoformat() if c.sent_at else None,
            })
            for k, field in (("sent", c.sent_count), ("delivered", c.delivered_count), ("opened", c.opened_count),
                             ("clicked", c.clicked_count), ("bounced", c.bounced_count), ("unsubscribed", c.unsubscribe_count)):
                tot[k] += field or 0
        base = tot["delivered"] or tot["sent"] or 0
        totals = {
            **tot,
            "campaign_count": len(rows),
            "open_rate": round(100.0 * tot["opened"] / base, 1) if base else 0.0,
            "click_rate": round(100.0 * tot["clicked"] / base, 1) if base else 0.0,
        }
        return {"totals": totals, "campaigns": rows}

    def _preview_context(self):
        import types
        sample = types.SimpleNamespace(name="Sample Name", first_name="Sample", email="sample@example.com")
        return {"record": sample, "contact": sample, "campaign": self}

    @Model.client_callable
    async def render_builder_preview(self, body_arch=None, subject=None, preview_text=None, editor=False):
        """Render an (unsaved) block tree to full email HTML for the builder's live iframe.
        Uses a sample recipient so merge fields render as real values, not raw tokens. In
        ``editor`` mode each block is wrapped/selectable and a message bridge is embedded so the
        builder can swap a single block in place (no reload → no flicker)."""
        templates = await self._block_templates()
        brand = await self._brand_tokens()
        body = render_body(body_arch or [], templates, self._preview_context(), preview=editor)
        html = assemble_email(
            body,
            subject=(subject if subject is not None else self.subject) or self.name,
            preview_text=(preview_text if preview_text is not None else self.preview_text) or "",
            unsubscribe_url="#preview",
            brand=brand,
            inline=True,
            editor=editor,
        )
        return {"html": html}

    @Model.client_callable
    async def render_block_preview(self, template_identifier=None, settings_data=None):
        """Render a single block to its final HTML — the builder posts this into the iframe to
        update just the edited block, so typing never reloads the whole preview."""
        from ._render import resolve_vars, inline_css
        templates = await self._block_templates()
        brand = await self._brand_tokens()
        body = render_body(
            [{"template_identifier": template_identifier, "settings_data": settings_data or {}}],
            templates, self._preview_context(), preview=False,
        )
        html = inline_css(resolve_vars(body, {**DEFAULT_BRAND, **brand}))
        return {"html": html}

    @Model.client_callable
    async def save_body(self, body_arch=None, subject=None, preview_text=None):
        """Persist the builder document: store the block tree and the compiled HTML, plus any
        subject/preview edits made in the builder."""
        vals = {"body_arch": body_arch or []}
        if subject is not None:
            vals["subject"] = subject
        if preview_text is not None:
            vals["preview_text"] = preview_text
        compiled = await self.render_builder_preview(body_arch, subject, preview_text)
        vals["body_html"] = compiled["html"]
        await self.update(**vals)
        return {"ok": True}

    def _render_subject_for(self, record, contact, variant=None) -> str:
        """Render merge fields in the subject line per-recipient (variant subject wins)."""
        from fullfinity.engine.jinja_filters import text_environment

        from ._render import block_jinja_env
        subject = (variant.subject if variant and variant.subject else self.subject) or self.name or ""
        # Not caught, for the reason the SMS body is not: a subject that falls back to its raw
        # text reaches the inbox as "Hi {{ contact.name }}".
        # A subject is plain text: rendered through the block environment it would arrive as
        # "Tom &amp; Jerry".
        return text_environment(block_jinja_env).from_string(subject).render(
            record=record, contact=contact, campaign=self
        )

    def _stagger_time(self, index: int):
        """The scheduled send time for the ``index``-th recipient. With ``stagger_per_hour``
        set, spread rows evenly over time so the shared queue isn't flooded; otherwise all
        rows are due at once and drain at the cron's own rate."""
        base = self.scheduled_at or utc_now()
        if self.stagger_per_hour and self.stagger_per_hour > 0:
            from datetime import timedelta
            seconds_each = 3600.0 / self.stagger_per_hour
            return base + timedelta(seconds=seconds_each * index)
        return base

    def _new_tracking_id(self) -> str:
        env = env_ctx.get()
        db_name = env.db_name if env else "db"
        return f"{db_name}_{uuid.uuid4()}@campaign"

    async def _build_message(self, record, contact, address, variant, index):
        """Create the Queued Message for one recipient on the current channel and return it.
        Base builds the Email message (rendered HTML body, campaign From/Reply-To, one-click
        List-Unsubscribe); the phone bridge overrides this for SMS/WhatsApp."""
        Message = get_model("Message")
        contact_id = contact.id if contact else None
        unsub = (
            await self._unsubscribe_url(contact_id)
            if contact_id
            else f"{await get_base_url()}/campaign/unsubscribe/invalid"
        )
        html = await self.render_for(record, contact, unsubscribe_url=unsub, inline=True, variant=variant)
        subject = self._render_subject_for(record, contact, variant)
        msg = await Message.create(
            content=html,
            name=subject,
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            from_email=self.from_email or None,
            from_name=self.from_name or None,
            reply_to=self.reply_to or None,
            list_unsubscribe=unsub if contact_id else None,
            recipients=json.dumps([address]),
            tracking_identifier=self._new_tracking_id(),
            email_layout="Custom Design",
            company=self.company_id,
            scheduled_at=self._stagger_time(index),
            send_state="Queued",
        )
        return msg[0] if not isinstance(msg, int) else msg

    async def _enqueue(self, items, *, index_offset: int = 0):
        """Bulk-create the per-recipient ledger + queue rows. Each item is
        ``(record, contact, address, variant_or_None)``; each gets a CampaignRecipient (the
        stats key, tagged with its variant) and a Queued Message built by the channel hook.
        Each message is then sent by its own background job."""
        CampaignRecipient = get_model("CampaignRecipient")
        snapshot_field = self._recipient_snapshot_field()

        created = 0
        for i, (record, contact, address, variant) in enumerate(items):
            msg = await self._build_message(record, contact, address, variant, index_offset + i)
            msg_id = msg.id if not isinstance(msg, int) else msg
            await CampaignRecipient.create(
                campaign=self.id,
                variant=variant.id if variant else None,
                contact=contact.id if contact else None,
                res_id=record.id,
                message=msg_id,
                state="Outgoing",
                **{snapshot_field: address},
            )
            await self._on_enqueued(record, contact, address)
            created += 1
        return created

    async def _on_enqueued(self, record, contact, address):
        """Per-recipient hook fired after a recipient is enqueued. Base does nothing; the
        campaign_crm bridge uses it to stamp UTM attribution onto a targeted CRM lead."""
        return None

    async def enqueue_one(self, record, *, variant=None):
        """Send this campaign to a single record and return its CampaignRecipient (or None if
        the record has no eligible address / was already sent). The reusable primitive the
        marketing automation engine uses to fire an Email/SMS/WhatsApp step at one participant
        — one send path, one ledger, so the step inherits suppression, tracking, and stats."""
        CampaignRecipient = get_model("CampaignRecipient")
        contact, address = await self._resolve_recipient(record)
        if not address or not await self._channel_eligible(record, contact, address):
            return None
        if address in await self._address_suppressed({address}):
            return None
        if address in await self._already_sent_addresses():
            return None
        await self._enqueue([(record, contact, address, variant)])
        return await CampaignRecipient.filter(
            campaign=self.id, **{self._recipient_snapshot_field(): address}
        ).order_by("id DESC").first()

    # -------------------------------------------------------------- actions

    async def _assert_can_send(self):
        """Refuse a send this campaign may not make, in words its owner can act on. Asked when
        Send Now is pressed and again when the send runs."""
        if self.state not in ("Draft", "Scheduled"):
            raise UserError("Only a Draft or Scheduled campaign can be sent.")
        if not self._channel_supported():
            raise UserError(
                t(
                    "The {channel} channel needs Messaging installed. Install the Messaging app "
                    "to send on this channel.",
                    channel=self.channel,
                )
            )

    async def action_send_now(self):
        """Queue the send and return at once: resolving a large audience and writing one message
        per recipient takes far longer than a request may stay open. The send's progress is shown
        on the campaign and to whoever pressed the button."""
        await self._assert_can_send()
        job = await enqueue(self.send_job, key=f"campaign:{self.id}", attempts=1,
                            title=t("Sending {name}", name=self.name))
        return job.progress_result()

    async def send_job(self, scheduled=False):
        """The send, as a background job. A scheduled one that cannot go is recorded as Failed on
        the campaign, with the reason, rather than retried."""
        if self.state not in ("Draft", "Scheduled"):
            return   # sent, or cancelled, while the job waited
        if not scheduled:
            count = await self.send()
        else:
            try:
                async with savepoint():
                    count = await self.send()
            except Exception as e:
                logger.exception("Scheduled campaign %s failed to send", self.id)
                await self._record_send_failure(e)
                return
        job = current_job()
        if job and job.progress:
            await job.progress.succeed(t_plural("Queued {count} message.", "Queued {count} messages.", count=count))

    async def send(self):
        """Resolve the audience and send. A plain campaign enqueues every recipient at once
        (state Sending). An A/B campaign enqueues only the test sample split across variants
        (state Testing); the rollup cron picks a winner after the test window and sends the
        held-back remainder. Each message is then sent by its own job. Returns how many were
        queued."""
        await self._assert_can_send()
        recipients = await self._resolve_recipients()
        if not recipients:
            raise UserError("No eligible recipients — the audience is empty after suppression/opt-out.")

        if self.ab_testing:
            return await self._start_ab_test(recipients)

        await self.update(state="Sending", sent_at=utc_now(), scheduled_at=None)
        try:
            count = await self._enqueue([(r, c, e, None) for (r, c, e) in recipients])
        except Exception:
            await self.update(state="Failed")
            raise
        logger.info("Campaign %s enqueued %d recipient(s).", self.id, count)
        return count

    # -------------------------------------------------------------- A/B testing

    async def _start_ab_test(self, recipients):
        """Send the variants to a shuffled sample of the audience, holding the remainder for
        the winner. The sample is split across variants by their `percentage` weights."""
        import random

        await self.fetch_related("ab_variants")
        variants = sorted(self.ab_variants or [], key=lambda v: v.sequence)
        if len(variants) < 2:
            raise UserError("An A/B test needs at least two variants.")

        pool = list(recipients)
        random.shuffle(pool)
        sample_n = max(len(variants), round(len(pool) * (self.ab_sample_percentage or 20) / 100.0))
        sample_n = min(sample_n, len(pool))
        sample = pool[:sample_n]

        # Assign the sample across variants by weight (largest-remainder so counts sum exactly).
        weights = [max(v.percentage, 0) for v in variants]
        total_w = sum(weights) or float(len(variants))
        if sum(weights) == 0:
            weights = [1.0] * len(variants)
            total_w = float(len(variants))
        raw = [w / total_w * sample_n for w in weights]
        counts = [int(x) for x in raw]
        remainder = sample_n - sum(counts)
        for idx in sorted(range(len(variants)), key=lambda i: raw[i] - counts[i], reverse=True)[:remainder]:
            counts[idx] += 1

        items, cursor = [], 0
        for variant, n in zip(variants, counts):
            for (r, c, e) in sample[cursor:cursor + n]:
                items.append((r, c, e, variant))
            cursor += n

        await self.update(state="Testing", sent_at=utc_now(), ab_test_started_at=utc_now(), scheduled_at=None)
        try:
            count = await self._enqueue(items)
        except Exception:
            await self.update(state="Failed")
            raise
        logger.info("Campaign %s started A/B test: %d sample across %d variants.", self.id, count, len(variants))
        return count

    async def _pick_winner(self):
        """Choose the winning variant by the configured metric (ties → most sent, then first).
        Returns the variant, or None if no variant has any sends yet."""
        await self.fetch_related("ab_variants")
        variants = [v for v in (self.ab_variants or [])]
        scored = [v for v in variants if v.sent_count]
        if not scored:
            return None
        metric = self.ab_winner_metric or "Open Rate"
        return max(scored, key=lambda v: (v._score(metric), v.sent_count))

    async def _send_remainder_with(self, variant):
        """Send the held-back audience (everyone not in the test sample) using the winning
        variant's content, then move to Sending. Reuses the dedup guard: `_resolve_recipients`
        already excludes the sample rows that were sent."""
        remainder = await self._resolve_recipients()
        await variant.update(is_winner=True)
        await self.update(ab_winner_variant=variant.id, state="Sending")
        if remainder:
            await self._enqueue([(r, c, e, variant) for (r, c, e) in remainder])
        logger.info("Campaign %s sent A/B winner '%s' to %d remaining.", self.id, variant.name, len(remainder))
        return len(remainder)

    async def action_send_winner(self):
        """Manually conclude an A/B test — send the remainder with the chosen (or best)
        variant. Used when winner selection is Manual, or to end the test early."""
        if self.state != "Testing":
            raise UserError("This campaign is not in an A/B test.")
        if self.ab_winner_variant_id:
            # Resolved before use: read unfetched, a set FK hands back a proxy, which is
            # neither an id nor a record and fails at the first method called on it.
            await self.fetch_related("ab_winner_variant")
            variant = self.ab_winner_variant
        else:
            variant = await self._pick_winner()
        if not variant:
            raise UserError("No variant has enough data to pick a winner yet.")
        return await self._send_remainder_with(variant)

    async def action_schedule(self, when: datetime = None):
        when = when or self.scheduled_at
        if not when:
            raise UserError("Set a scheduled time first.")
        await self.update(state="Scheduled", scheduled_at=when)

    async def cron_send_scheduled(cls):
        """Queue a send for each scheduled campaign whose time has come — one job per campaign, so
        one that fails or takes long holds up no other. Returns how many were queued."""
        now = utc_now()
        due = await cls.filter(Q(state="Scheduled") & Q(scheduled_at__lte=now)).order_by("scheduled_at ASC").limit(50).all()
        if not due:
            return 0
        waiting = await queued_job_keys([f"campaign:{c.id}" for c in due])
        queued = 0
        for campaign in due:
            if f"campaign:{campaign.id}" not in waiting:
                await enqueue(campaign.send_job, True, key=f"campaign:{campaign.id}", attempts=1,
                              title=t("Sending {name}", name=campaign.name))
                queued += 1
        return queued

    async def _record_send_failure(self, error):
        """A scheduled send that could not go: Failed (so it is not retried every run forever
        while still reading Scheduled), with the reason on the campaign for whoever owns it."""
        await self.update(state="Failed")
        env = env_ctx.get()
        await get_model("Message").create_message(
            body=t("The scheduled send did not go out: {error}", error=str(error)[:500]),
            subject=t("Scheduled send failed"),
            author=env.user.contact if env and env.user else None,
            message_type="Note",
            model="Campaign",
            document=self.id,
            contacts=[],
            attachments=[],
        )

    async def action_test_send(self, to_email: str = None):
        """Send a one-off copy to the given address (or the current user's) to preview the
        real rendered mail — never touches the ledger or the audience."""
        Message = get_model("Message")
        env = env_ctx.get()
        email = to_email
        if not email and env and env.user:
            await env.user.fetch_related("contact")
            if env.user.contact:
                email = env.user.contact.email
        if not email:
            raise UserError("No test address available.")
        db_name = env.db_name if env else "db"
        html = await self.render_for(None, None, unsubscribe_url="#test", inline=True)
        await Message.create(
            content=html,
            name=f"[TEST] {self.subject or self.name}",
            delivery_channel="Email",
            direction="Outbound",
            message_type="Message",
            from_email=self.from_email or None,
            from_name=self.from_name or None,
            reply_to=self.reply_to or None,
            recipients=json.dumps([email]),
            tracking_identifier=f"{db_name}_{uuid.uuid4()}@campaign-test",
            email_layout="Custom Design",
            company=self.company_id,
            send_state="Queued",
        )

    async def action_cancel(self):
        """Cancel a scheduled campaign, or stop an in-flight send/test by withholding every
        row still queued (already-sent rows are untouched).

        Withheld, not Failed: nothing went wrong with those messages — they were called off —
        so they must not be retried, and their recipients read Cancelled rather than adding to
        a failure count."""
        if self.state == "Scheduled":
            await self.update(state="Draft", scheduled_at=None)
        elif self.state in ("Sending", "Testing"):
            Message = get_model("Message")
            CampaignRecipient = get_model("CampaignRecipient")
            recs = await CampaignRecipient.filter(
                Q(campaign=self.id) & Q(state__in=["Outgoing", "Failed"])
            ).all()
            msg_ids = [r.message_id for r in recs if r.message_id]
            if msg_ids:
                # A failed row still waiting for its retry is called off too.
                pending = await Message.filter(
                    Q(id__in=msg_ids) & Q(send_state__in=["Queued", "Failed"])
                ).all()
                if pending:
                    await Message.update(
                        pending, send_state="Withheld", withheld_reason=t("Campaign cancelled"),
                        error_message=None, next_retry_at=None,
                    )
                    called_off = {m.id for m in pending}
                    cancelled = [r for r in recs if r.message_id in called_off]
                    if cancelled:
                        await CampaignRecipient.update(cancelled, state="Cancelled")
            await self.update(state="Failed")
            await self._compute_stats_now()

    # -------------------------------------------------------------- rollup cron

    async def cron_rollup_stats(cls):
        """Fold Message open/click/bounce signals onto CampaignRecipient rows and recompute
        campaign (and A/B variant) rates. Scoped to campaigns that are Testing, Sending, or
        recently Sent so it stays cheap. Flips Sending → Sent once every row has left the
        queue, and auto-concludes an Automatic A/B test once its window has elapsed."""
        from datetime import timedelta

        Campaign = cls
        CampaignRecipient = get_model("CampaignRecipient")
        now = utc_now()
        active = (
            await Campaign.filter(Q(state="Testing") | Q(state="Sending") | Q(state="Sent"))
            .order_by("sent_at DESC")
            .limit(200)
            .all()
        )
        for campaign in active:
            recs = await CampaignRecipient.filter(campaign=campaign.id).prefetch_related("message").all()
            changed = False
            outstanding = 0
            for r in recs:
                if await r.sync_from_message():
                    changed = True
                if r.message and r.message.send_state in ("Queued", "Sending"):
                    outstanding += 1
            # A finished plain send (no queue rows left) is complete.
            if campaign.state == "Sending" and recs and outstanding == 0:
                await campaign.update(state="Sent")
                changed = True
            if changed:
                await campaign._compute_stats_now()

            # Auto-conclude an Automatic A/B test once the decision window has passed.
            if (
                campaign.state == "Testing"
                and campaign.ab_winner_selection == "Automatic"
                and campaign.ab_test_started_at
                and now >= campaign.ab_test_started_at + timedelta(hours=campaign.ab_test_after_hours)
            ):
                await campaign._recompute_variant_stats()
                winner = await campaign._pick_winner()
                if winner:
                    await campaign._send_remainder_with(winner)
        return len(active)

    async def _recompute_variant_stats(self):
        """Force-recompute + persist each variant's rolled-up stats before a winner decision
        (the rollup mutates recipients out-of-band, like the campaign stats)."""
        await self.fetch_related("ab_variants")
        for variant in (self.ab_variants or []):
            await variant.hydrate_calculated_fields(
                only_fields={"sent_count", "opened_count", "clicked_count",
                             "open_rate", "click_rate"}
            )
            await variant.save()

    async def _compute_stats_now(self):
        """Force a recompute + persist of the rolled-up stat fields.

        The rollup mutates recipients out-of-band (raw state transitions on the queue), so
        no dependency write fires and nothing marks the counts stale. Hydrating the fields
        explicitly re-runs their computes — the aggregates included, since an aggregate is
        an ordinary calculate function — and re-issues the grouped query.
        """
        await self.hydrate_calculated_fields(
            only_fields={
                "sent_count",
                "opened_count",
                "clicked_count",
                "bounced_count",
                "unsubscribe_count",
                "suppressed_count",
                "delivered_count",
                "open_rate",
                "click_rate",
                "bounce_rate",
            }
        )
        await self.save()


class FkCampaignAudienceList(Model):
    campaign = ManyToOne("Campaign", related_name="campaign_audience_links", on_delete="CASCADE")
    audience_list = ManyToOne("AudienceList", related_name="audience_campaign_links", on_delete="CASCADE")
