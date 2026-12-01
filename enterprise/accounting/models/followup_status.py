# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import (
    ambient_number_locale,
    create_date_filter,
    create_translate_function,
    load_translations_for_language,
    get_contact_language_settings,
    get_number_locale,
)
from fullfinity.engine.utils import money_is_zero
from datetime import timedelta
import logging

logger = logging.getLogger(__name__)


async def _receivable_positions(env, contact_id=None, company_id=None):
    """Each customer's receivable balance and how many days its oldest OPEN item is overdue,
    per company — the one answer both a single status and the worklist read.

    Overdue days come from items still open (a positive residual, not `reconciled` — the
    stored `money_is_zero` answer in the company's currency) only. They used to be
    measured from every receivable item ever posted — invoices paid in full years ago and
    the payments themselves — so any customer with a balance at all was escalated to the
    harshest follow-up level its oldest settled invoice qualified for.

    Raw SQL on purpose: the worklist is system bookkeeping that runs across every company
    (elevated, like the cron), and these predicates are all written out here.
    """
    conditions = ["je.state = 'Posted'", "jel.contact_id IS NOT NULL", "a.type = 'Receivable'"]
    params = []
    if contact_id is not None:
        params.append(contact_id)
        conditions.append(f"jel.contact_id = ${len(params)}")
    if company_id is not None:
        params.append(company_id)
        conditions.append(f"je.company_id = ${len(params)}")
    query = f"""
        SELECT
            jel.contact_id,
            je.company_id,
            co.currency_id,
            COALESCE(SUM(jel.debit), 0) - COALESCE(SUM(jel.credit), 0) AS total_due,
            MIN(COALESCE(jel.due_date, je.date))
                FILTER (WHERE NOT jel.reconciled AND jel.amount_residual > 0) AS oldest_open_due
        FROM journalentryline jel
        JOIN journalentry je ON je.id = jel.entry_id
        JOIN account a ON a.id = jel.account_id
        JOIN company co ON co.id = je.company_id
        WHERE {" AND ".join(conditions)}
        GROUP BY jel.contact_id, je.company_id, co.currency_id
    """
    rows = await env.execute_sql(query, *params)
    # Days overdue are counted from each COMPANY's today, not the database server's
    # CURRENT_DATE: the two differ for hours around midnight wherever the company is not on
    # the server's clock, and the worklist spans companies that may be on different days.
    todays = {}
    positions = []
    for row in rows:
        oldest = row["oldest_open_due"]
        days = 0
        if oldest is not None:
            if row["company_id"] not in todays:
                todays[row["company_id"]] = await company_today(row["company_id"])
            days = max(0, (todays[row["company_id"]] - oldest).days)
        positions.append({
            "contact_id": row["contact_id"], "company_id": row["company_id"],
            "currency_id": row["currency_id"],
            "total_due": row["total_due"], "max_overdue_days": days,
        })
    return positions


def _overdue_invoice_block(t, fmt_date, invoices, number_format):
    """The reminder's list of overdue invoices, in the reader's language — `t` and
    `fmt_date` are the recipient's, the same ones the email's own template renders with."""
    lines = [
        t(
            "- {number} — due {due_date} — {amount} outstanding",
            number=inv.number or "",
            due_date=fmt_date(inv.due_date) if inv.due_date else "",
            amount=format_monetary(inv.total_due, inv.currency, locale=number_format),
        )
        for inv in invoices
    ]
    return "**" + t("Overdue invoices") + "**\n\n" + "\n".join(lines)


class FollowUpStatus(Model):
    """
    Tracks the current follow-up/dunning state per contact.
    Each record represents one customer's follow-up progress:
    which level they're at, when the last action was taken,
    and what needs to happen next.

    Collections remarks ("promised to pay Friday") are notes on the record's thread, not a
    field: each one is dated and signed, they accumulate instead of overwriting each other,
    and posting one needs only read access — the status itself is written by the follow-up
    run and the Process/Skip/Reset actions alone, so no role holds write access to it.
    """

    _verbose_name = "Follow-Up Status"
    _collaborate = True
    _name_field = "contact"

    contact = ManyToOne(
        "Contact",
        required=True,
        related_name="followup_statuses",
        description="Customer",
        on_delete="CASCADE",
        # Only a contact marked as a customer — the unscoped picker also offered every
        # vendor and every child address in the book.
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    company = ManyToOne(
        "Company",
        required=True,
        related_name="followup_statuses",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    current_level = ManyToOne(
        "FollowUpLevel",
        related_name="current_followup_statuses",
        description="Current Level",
        on_delete="SET NULL",
    )
    next_action_date = Date(
        description="Next Action Date",
    )
    last_followup_date = Date(
        description="Last Follow-Up Date",
    )
    last_followup_level = ManyToOne(
        "FollowUpLevel",
        related_name="last_followup_statuses",
        description="Last Follow-Up Level",
        on_delete="SET NULL",
    )
    # Receivables are carried in the company's currency (the journal items' residuals).
    total_due = Monetary(
        description="Total Due",
        currency_field="company__currency",
        readonly=True,
    )
    max_overdue_days = Integer(
        description="Max Days Overdue",
        readonly=True,
    )
    needs_action = Boolean(
        description="Needs Action",
        readonly=True,
        default=False,
    )

    async def compute_totals(self):
        """Compute total_due and max_overdue_days from journal entry lines."""
        env = env_ctx.get()
        contact_id = self.contact_id
        company_id = self.company_id

        rows = await _receivable_positions(env, contact_id=contact_id, company_id=company_id)

        if rows:
            self.total_due = float(rows[0]["total_due"] or 0)
            self.max_overdue_days = max(0, int(rows[0]["max_overdue_days"] or 0))
        else:
            self.total_due = 0
            self.max_overdue_days = 0

    async def compute_expected_level(self):
        """
        Determine which follow-up level this contact should be at
        based on their max_overdue_days.
        """
        env = env_ctx.get()
        company_id = self.company_id

        FollowUpLevel = get_model("FollowUpLevel")
        levels = (
            await FollowUpLevel.filter(
                company=company_id,
                active=True,
            )
            .order_by("sequence ASC")
            .all()
        )

        if not levels:
            self.needs_action = False
            return None

        # Find the highest level where delay_days <= max_overdue_days
        expected = None
        for level in levels:
            if level.delay_days <= self.max_overdue_days:
                expected = level

        if not expected:
            self.needs_action = False
            return None

        # Check if we need action (expected level > current level)
        current_seq = 0
        if self.current_level:
            await self.fetch_related("current_level")
            current_seq = self.current_level.sequence if self.current_level else 0

        self.needs_action = expected.sequence > current_seq
        return expected

    async def action_process(self):
        """Manually trigger follow-up: send email, create activity, advance level."""
        with elevate():
            expected = await self.compute_expected_level()
            if not expected:
                raise UserError("No follow-up level applies for this customer.")

            env = env_ctx.get()
            await self._execute_level(expected)

            today = await company_today(self.company_id)  # the customer's company's day
            self.current_level = expected
            self.last_followup_level = expected
            self.last_followup_date = today
            self.needs_action = False

            # Calculate next action date based on next level
            FollowUpLevel = get_model("FollowUpLevel")
            next_level = (
                await FollowUpLevel.filter(
                    company=self.company,
                    active=True,
                    sequence__gt=expected.sequence,
                )
                .order_by("sequence ASC")
                .first()
            )

            if next_level:
                self.next_action_date = today + timedelta(
                    days=max(1, next_level.delay_days - expected.delay_days)
                )
            else:
                self.next_action_date = None

            await self.save()

        return {
            "type": "notify",
            "color": "green",
            "message": t("Follow-up '{level}' processed successfully.", level=expected.name),
        }

    async def action_skip(self):
        """Skip the current expected level and advance to the next."""
        with elevate():
            expected = await self.compute_expected_level()
            if not expected:
                raise UserError("No follow-up level to skip.")

            self.current_level = expected
            self.last_followup_date = await company_today(self.company_id)
            self.needs_action = False
            await self.save()

        return {
            "type": "notify",
            "color": "orange",
            "message": t("Skipped follow-up level '{level}'.", level=expected.name),
        }

    async def action_reset(self):
        """Reset follow-up status to beginning."""
        with elevate():
            self.current_level = None
            self.last_followup_level = None
            self.last_followup_date = None
            self.next_action_date = None
            self.needs_action = False
            await self.save()

        return {
            "type": "notify",
            "color": "blue",
            "message": "Follow-up status has been reset.",
        }

    async def _execute_level(self, level):
        """Execute the actions defined on a follow-up level."""
        env = env_ctx.get()
        contact_id = self.contact_id

        # The level's letter goes out whenever the level is carried out. `send_email` is AUTO
        # Send Email: it decides whether the daily run carries the level out by itself, which
        # is checked by that run. A person clicking Process on a level with it off is the
        # review it exists for — refusing to send then left the Final Warning unsent forever.
        if level.email_template:
            await self.fetch_related("contact")
            customer = self.contact
            # Who owes and who reads are not the same contact. A customer that is a company
            # usually keeps no email of its own — the address belongs to the person
            # underneath it — and reading `customer.email` here meant exactly that customer
            # was skipped, silently and forever: they received quotations and invoices
            # (those resolve the recipient) but never a payment reminder. Nobody reviews
            # this send, so it has to resolve the same way the composer does.
            recipient = await customer.resolve_mail_recipient() if customer else None
            # Not caught here: both callers record this level as DONE once this returns, so a
            # reminder that failed to go out used to be booked as sent — and the next run
            # escalated past it. A failure now leaves the customer at their current level,
            # still marked as needing action (the cron) or shows the error (Process).
            if recipient:
                await self._send_followup_email(level, customer, recipient)

        # Create activity if configured
        if level.create_activity and level.activity_type:
            await self._create_followup_activity(level, contact_id)

    async def _send_followup_email(self, level, customer, recipient):
        """Send follow-up email (queued as a Message).

        `customer` is the party the balance belongs to — whose name the letter addresses
        and whose debt it states. `recipient` is the contact it is delivered to, which is
        the same record for a person and the reachable person underneath for a company.
        """
        env = env_ctx.get()

        await level.fetch_related("email_template")
        template = level.email_template
        if not template:
            return

        # The company AND its currency: the body formats an amount, and a Monetary needs
        # the currency record to render. Fetching only the company left `company.currency`
        # unfetched, which raises — and the caller logs and moves on, so the reminder was
        # simply never sent and nothing said so.
        await self.fetch_related("company")
        company = self.company
        if company:
            await company.fetch_related("currency")

        # The reminder is read by the CUSTOMER, so the amount groups the way their language
        # does — not the way the collections clerk who triggered the run reads it. The
        # reader is the recipient, so it is their language that decides, not the company's.
        contact_date_format, contact_language_id = await get_contact_language_settings(env, recipient.id)
        number_format = await get_number_locale(env, language_id=contact_language_id)

        # The level's own template, rendered as a template: the shipped body speaks through
        # `{{ t('…') }}` and named placeholders, and a hand-rolled string replace left every
        # one of those in the sent email verbatim. Rendered against this status in the
        # CUSTOMER's language (the render context resolves it from the status's contact).
        # The overrides below are what this send knows better than the stored record: the
        # letter is addressed to the party that owes but `contact.email` echoes the address
        # it is delivered to, and the amount arrives formatted for the reader.
        total_due = format_monetary(self.total_due, company.currency if company else None, locale=number_format)
        rendered = await template.render_template(
            template, "FollowUpStatus", self.id,
            extra_context={
                "contact": {
                    "id": customer.id,
                    "name": customer.display_name or customer.name or "",
                    "display_name": customer.display_name or customer.name or "",
                    "email": recipient.email or "",
                },
                "total_due": total_due,
                "max_overdue_days": self.max_overdue_days,
            },
        )
        subject = rendered["subject"] or t("Payment Reminder - {company}", company=company.name if company else "")
        body = rendered["content"] or ""

        # The invoices this reminder is about — every overdue one, or only those that have
        # themselves reached this level, as the level's "Include All Overdue Invoices" says.
        invoices = await self._overdue_invoices(level)
        if invoices:
            reader_t = create_translate_function(await load_translations_for_language(env, contact_language_id))
            reader_date = create_date_filter(contact_date_format or "MM/DD/YYYY")
            body = f"{body}\n\n{_overdue_invoice_block(reader_t, reader_date, invoices, number_format)}\n"

        user = await self._followup_actor()
        await get_model("Message").queue_email(
            author=user,
            contact_emails=[recipient.email],
            subject=subject,
            body=body,
            layout="Branded",
            company=company,
        )

    async def _followup_actor(self):
        """Who the follow-up is recorded as acting for.

        Nobody is acting when the daily cron runs it — `env.user` is None there — and an
        Activity REQUIRES an assignee, so the insert hit a not-null violation, aborted the
        transaction, and took the rest of the follow-up run down with it. Both failures
        were logged and swallowed, so the worklist simply produced nothing.

        The customer's own **Follow-Up Responsible** wins, then the company's setting:
        chasing payments is somebody's job, and that person owns the activity no matter who
        happened to press the button. Both blank — the out-of-the-box state — falls back to
        whoever is acting, and then to the seeded System user for the daily job, where
        nobody is.

        An activity owned by System is a worklist item a human can pick up; no activity at
        all is a reminder nobody ever sees.
        """
        env = env_ctx.get()
        # The customer's own responsible first — the person who owns this account knows it
        # best — then the company-wide setting.
        await self.fetch_related("contact")
        if self.contact and self.contact.followup_responsible_id:
            await self.contact.fetch_related("followup_responsible")
            return self.contact.followup_responsible
        Configuration = get_model("Configuration")
        responsible_id = await Configuration.get_config("followup_responsible", self.company_id)
        if responsible_id:
            return await get_model("User").filter(id=responsible_id).first()
        if env.user:
            return env.user
        return await get_model("User").filter(identifier="core_system_user").first()

    async def _overdue_invoices(self, level):
        """The customer's open, overdue invoices in this company that a reminder at `level`
        is about: all of them when the level includes all overdue invoices, else only those
        overdue at least the level's own delay — the ones that have reached it."""
        today = await company_today(self.company_id)  # overdue on this company's day
        query = get_model("FinancialDocument").filter(
            type="Customer Invoice", state="Posted", contact=self.contact_id, company=self.company_id,
            total_due__gt=0, due_date__lt=today,
        )
        if not level.join_invoices:
            query = query.filter(due_date__lte=today - timedelta(days=level.delay_days))
        return await query.prefetch_related("currency").order_by("due_date ASC", "id ASC").all()

    async def _create_followup_activity(self, level, contact_id):
        """Create a follow-up activity on the contact."""
        env = env_ctx.get()
        Activity = get_model("Activity")

        # Same reason as the email body: the description formats an amount, so the
        # company's currency has to be in hand. This read nothing at all first, so every
        # follow-up activity died on the format and was swallowed by the caller.
        await self.fetch_related("company")
        if self.company:
            await self.company.fetch_related("currency")

        # An Activity REQUIRES an assignee. Inserting one without it does not fail
        # politely — it aborts the whole transaction, so the follow-up run that raised it
        # took every remaining customer down with it ("current transaction is aborted").
        # Both errors were caught and logged, so the worklist just quietly produced
        # nothing. If nobody can be resolved, say so and skip the activity: one customer
        # without a reminder beats a run that stops here.
        assignee = await self._followup_actor()
        if assignee is None:
            logger.warning(
                "No follow-up responsible for contact %s and nobody is acting — set "
                "Follow-Up Responsible in Accounting settings; skipping the activity.",
                contact_id,
            )
            return

        activity_type_id = level.activity_type_id
        summary = level.activity_summary or f"Follow up: {level.name}"
        # An internal to-do, unlike the customer's reminder above: it groups the way the
        # person running collections reads numbers.
        number_format = await ambient_number_locale()

        await Activity.create(
            name=summary,
            description=(
                f"Payment follow-up for overdue amount of "
                f"{format_monetary(self.total_due, self.company.currency if self.company else None, locale=number_format)}. "
                f"Days overdue: {self.max_overdue_days}."
            ),
            deadline=await company_today(self.company_id) + timedelta(days=3),
            activity_type=activity_type_id,
            model="Contact",
            record=contact_id,
            assigned_to=assignee,
        )

    async def cron_process_followups(cls):
        """Daily cron: refresh the worklist AND fire the configured reminder for any
        customer who has newly reached a follow-up level with email enabled."""
        await cls.refresh_worklist(send=True)

    async def refresh_worklist(cls, send=False):
        """Discover contacts with overdue receivables and upsert their FollowUpStatus
        rows (computed totals + ``needs_action``). Idempotent.

        Called two ways:
        - **On-open** (``send=False``, via the action's ``on_open`` handler) — the
          Payment Follow-Ups screen refreshes itself so it reflects current overdue
          reality the moment it's opened, instead of waiting for the cron. Opening the
          screen must never send email, so sending is off here.
        - **Daily cron** (``send=True``) — also fires the configured reminder and
          advances the level for customers who have newly reached one.
        """
        # Materialization is system bookkeeping (like the cron, which the scheduler runs
        # elevated) — run it elevated so an on-open refresh by any user with the Follow-Ups
        # screen upserts every company's rows, not only those its record rules expose.
        with elevate():
            await cls._refresh_worklist(send=send)

    async def _refresh_worklist(cls, send=False):
        env = env_ctx.get()

        # Every customer owing money with an item past due, per company. "Owing" is the one
        # answer (`money_is_zero`) in the company's currency, never a fixed cent: a dinar
        # customer owing 4 fils owes them; a yen customer "owing" 0.4 yen does not.
        positions = await _receivable_positions(env)
        currencies = {
            currency.id: currency
            for currency in await get_model("Currency")
            .filter(id__in=list({row["currency_id"] for row in positions if row["currency_id"]}))
            .include_archived()
            .all()
        }
        rows = [
            row
            for row in positions
            if float(row["total_due"]) > 0
            and not money_is_zero(float(row["total_due"]), currencies.get(row["currency_id"]))
            and int(row["max_overdue_days"]) > 0
        ]

        if not rows:
            return

        # Cache follow-up levels by company
        FollowUpLevel = get_model("FollowUpLevel")
        levels_cache = {}

        for row in rows:
            contact_id = row["contact_id"]
            company_id = row["company_id"]
            total_due = float(row["total_due"])
            max_overdue_days = int(row["max_overdue_days"])

            if not contact_id or not company_id:
                continue

            # Get levels for this company
            if company_id not in levels_cache:
                levels = (
                    await FollowUpLevel.filter(
                        company=company_id,
                        active=True,
                    )
                    .order_by("sequence ASC")
                    .all()
                )
                levels_cache[company_id] = levels

            levels = levels_cache[company_id]
            if not levels:
                continue

            # Find expected level
            expected = None
            for level in levels:
                if level.delay_days <= max_overdue_days:
                    expected = level

            if not expected:
                continue

            # Get or create FollowUpStatus
            status, created = await cls.get_or_create(
                contact=contact_id,
                company=company_id,
                defaults={
                    "total_due": total_due,
                    "max_overdue_days": max_overdue_days,
                    "needs_action": True,
                },
            )

            if not created:
                # Update computed fields
                await status.update(
                    total_due=total_due,
                    max_overdue_days=max_overdue_days,
                )

            # Check if action is needed
            current_seq = 0
            if status.current_level:
                await status.fetch_related("current_level")
                current_seq = status.current_level.sequence if status.current_level else 0

            if expected.sequence <= current_seq:
                # Already at or past this level
                if status.needs_action:
                    await status.update(needs_action=False)
                continue

            # Mark as needing action
            if not status.needs_action:
                await status.update(needs_action=True)

            # Auto-process if the expected level has send_email enabled. Only the cron
            # sends — an on-open refresh (send=False) leaves needs_action set so the
            # user can review and Process manually.
            if send and expected.send_email:
                try:
                    # The level's actions and the record of them land together or not at all: a
                    # reminder queued and then an activity that failed must not leave the email
                    # behind to be queued again on the next run. A failure leaves the customer
                    # at their level and on the worklist as needing action (set above).
                    async with savepoint():
                        await status.fetch_related("contact", "company")
                        await status._execute_level(expected)

                        today = await company_today(company_id)  # this customer's company's day
                        await status.update(
                            current_level=expected,
                            last_followup_level=expected,
                            last_followup_date=today,
                            needs_action=False,
                        )

                        # Calculate next action date
                        next_level = None
                        for lvl in levels:
                            if lvl.sequence > expected.sequence:
                                next_level = lvl
                                break

                        if next_level:
                            await status.update(
                                next_action_date=today
                                + timedelta(days=max(1, next_level.delay_days - expected.delay_days)),
                            )
                except Exception as e:
                    logger.error(f"Failed to auto-process follow-up for contact {contact_id}: {e}")
