# SPDX-License-Identifier: Apache-2.0
import html
import logging

from fullfinity.engine.base import *
from datetime import datetime

from ._tokens import make_token

logger = logging.getLogger(__name__)

# How many confirmation emails one inbox may be sent per window. A person confirms once; more than
# this is someone aiming our mail at an address that isn't theirs.
_CONFIRMATIONS_PER_ADDRESS = 3
_CONFIRMATION_WINDOW_SECONDS = 3600


class AudienceList(Model):
    """A named mailing list — a set of contacts a campaign can target. Membership and
    consent live on the ``ListSubscription`` row (not a bare M2M) so a real double-opt-in
    path and per-list unsubscribe are first-class. ``is_public`` lists appear on the public
    preference centre for self-service opt-in/out.
    """

    _verbose_name = "Audience List"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    description = Text(description="Description")
    active = Boolean(default=True, description="Active")
    is_public = Boolean(
        default=False,
        description="Public",
        hint="Show this list on the public subscription preferences page",
    )
    company = ManyToOne("Company", related_name="audience_lists", on_delete="CASCADE", description="Company", required=True, default=lambda self: get_user_company(self))
    subscriptions = OneToMany("ListSubscription", "audience_list", description="Subscriptions")

    # Two counts over one relation — one grouped query, a FILTER clause each.
    contact_count = Integer(
        aggregate=Count("subscriptions", filter=Q(opt_out=False)),
        store=True, description="Contacts",
    )
    opt_out_count = Integer(
        aggregate=Count("subscriptions", filter=Q(opt_out=True)),
        store=True, description="Opted Out",
    )


    async def subscribe(self, contact, *, double_opt_in: bool = False):
        """Add a contact to this list (idempotent). Returns the ListSubscription. With
        ``double_opt_in`` the row starts Pending until the contact confirms; otherwise it
        is Confirmed immediately."""
        ListSubscription = get_model("ListSubscription")
        contact_id = contact if isinstance(contact, int) else contact.id
        existing = await ListSubscription.filter(audience_list=self.id, contact=contact_id).first()
        state = "Pending" if double_opt_in else "Confirmed"
        # Signing up again is not a reason to stop mailing someone who already confirmed: a
        # public form re-run with their address would otherwise knock them back to Pending.
        if existing and existing.opt_in_state == "Confirmed" and not existing.opt_out:
            return existing
        if existing and existing.opt_out and double_opt_in:
            # An opt-out is lifted by the person, not by a form: the row waits, still opted
            # out, until they click the confirmation link (`confirm` clears it).
            await existing.update(opt_in_state="Pending")
            return existing
        if existing:
            await existing.update(opt_out=False, unsubscribed_at=None, opt_in_state=state)
            return existing
        return (
            await ListSubscription.create(
                audience_list=self.id,
                contact=contact_id,
                opt_in_state=state,
                subscribed_at=utc_now(),
            )
        )[0]


    async def public_signup(self, email: str, name: str = None):
        """Subscribe an address someone typed into a public form; returns the ListSubscription.

        The one implementation every public signup shares (the website's newsletter section, and
        any other form that grows a list). Finds or creates the contact within the list's company,
        subscribes it, and — with double opt-in on — mails the confirmation link, at most a few
        times an hour to any one inbox. An address that opted out of this list always goes through
        confirmation, double opt-in or not: anyone who knows an email could otherwise put its
        owner back on a list they left. The caller still owns the request-side gates
        (proof-of-work, per-client limits): this method cannot see the request.
        """
        email = (email or "").strip().lower()
        if not email or "@" not in email or len(email) > 255:
            raise ValidationError(t("Please enter a valid email address."))
        Contact = get_model("Contact")
        with elevate():
            # Scoped to the list's company plus company-less contacts: an unscoped lookup by email
            # would subscribe ANOTHER company's contact to this list, and mail them.
            scope = Q(email=email)
            if self.company_id:
                scope &= Q(company__id__eq=self.company_id) | Q(company__isnull=True)
            contact = await Contact.filter(scope).first()
            if not contact:
                contact = (await Contact.create(name=(name or email.split("@")[0]).strip()[:255],
                                                email=email))[0]
            double_opt_in = bool(await get_model("Configuration").get_config("campaign_double_opt_in"))
            if not double_opt_in and await get_model("ListSubscription").filter(
                audience_list=self.id, contact=contact.id, opt_out=True,
            ).exists():
                double_opt_in = True
            subscription = await self.subscribe(contact, double_opt_in=double_opt_in)
            if double_opt_in and subscription.opt_in_state == "Pending":
                if not await self._confirmations_capped(email):
                    await self._send_confirmation(contact)
            return subscription

    async def _confirmations_capped(self, email: str) -> bool:
        """Count one confirmation to `email`; True once the window holds too many. Fails CLOSED:
        what is limited is mail to strangers, and the safe default is not to send it."""
        try:
            return await env_ctx.get().valstore("campaign").hit(
                f"confirm_to:{email}", _CONFIRMATIONS_PER_ADDRESS, _CONFIRMATION_WINDOW_SECONDS)
        except Exception:
            logger.exception("campaign: rate-limit store unavailable; not sending the confirmation")
            return True

    async def _confirmation_email(self, contact, confirm_url: str) -> tuple[str, str]:
        """The double-opt-in email for this list, as (subject, HTML body).

        The seam a module that OWNS a list answers through: it words the email for its own list
        and passes every other list to super(). `confirm_url` is already signed; the body must
        link to it, since clicking it is the only way onto the list.
        """
        # Every interpolated value is escaped: the name is whatever a stranger typed into a public
        # form, and unescaped it was free HTML (links, images, a fake button) in an email we send
        # under our own branding.
        greeting = html.escape(contact.name or t("there"))
        list_name = html.escape(self.name or "")
        body = (
            "<p>" + t("Hi {name},", name=greeting) + "</p>"
            "<p>" + t("Please confirm your subscription to {list}.", list=f"<strong>{list_name}</strong>") + "</p>"
            f'<p><a href="{html.escape(confirm_url, quote=True)}">' + t("Confirm my subscription") + "</a></p>"
            "<p>" + t("If you didn't request this, you can ignore this email.") + "</p>"
        )
        return t("Confirm your subscription to {list}", list=self.name or ""), body

    async def _send_confirmation(self, contact):
        """Send the double-opt-in confirmation email with a signed confirm link.

        Sent now, not queued: the person who just signed up has been told to watch their inbox,
        and a queued send waits on the outbound cron. A send that fails is still recorded on its
        Message row and retried by that cron.
        """
        base = await get_base_url()
        confirm_url = f"{base}/campaign/confirm/{make_token('confirm', contact.id, self.id)}"
        subject, body = await self._confirmation_email(contact, confirm_url)
        try:
            await get_model("OutgoingMailServer").send_email(
                author=None, contact_emails=[contact.email],
                subject=subject, body=body, attachments=[], tracking_identifier=None,
                layout="Branded", send_immediately=True)
        except Exception:
            logger.exception("campaign: failed to send the double-opt-in email")


class ListSubscription(Model):
    """The membership + consent row: one contact on one list, with its opt-in/opt-out
    state. This is where consent is recorded (double-opt-in confirmation, per-list
    unsubscribe) — a broken record here is a legal failure, so it's modelled explicitly
    rather than as a boolean on Contact."""

    _verbose_name = "List Subscription"
    _name_field = "contact"
    _order_by = ["created_date DESC"]
    _unique_together = [("audience_list", "contact")]

    audience_list = ManyToOne(
        "AudienceList", related_name="subscriptions", required=True, on_delete="CASCADE",
        description="List",
    )
    contact = ManyToOne(
        "Contact", related_name="list_subscriptions", required=True, on_delete="CASCADE",
        description="Contact",
    )
    opt_out = Boolean(default=False, description="Opted Out")
    opt_out_reason = Char(max_length=255, description="Opt-out Reason")
    opt_in_state = Selection(
        choices=["Pending", "Confirmed"],
        default="Confirmed",
        description="Opt-in State",
    )
    subscribed_at = Datetime(default=lambda self: utc_now(), description="Subscribed At")
    unsubscribed_at = Datetime(description="Unsubscribed At")

    async def opt_out_of_list(self, reason: str = "Unsubscribed"):
        await self.update(opt_out=True, opt_out_reason=reason, unsubscribed_at=utc_now())

    async def confirm(self):
        """Complete a double-opt-in: flip Pending → Confirmed."""
        await self.update(opt_in_state="Confirmed", opt_out=False, unsubscribed_at=None)
