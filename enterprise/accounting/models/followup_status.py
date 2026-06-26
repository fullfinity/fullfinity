from fullfinity.engine.base import *
from datetime import date, timedelta
import logging

logger = logging.getLogger(__name__)


class FollowUpStatus(Model):
    """
    Tracks the current follow-up/dunning state per contact.
    Each record represents one customer's follow-up progress:
    which level they're at, when the last action was taken,
    and what needs to happen next.
    """

    _verbose_name = "Follow-Up Status"
    _name_field = "contact"

    contact = ManyToOne(
        "Contact",
        required=True,
        related_name="followup_statuses",
        description="Customer",
        on_delete="CASCADE",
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
    total_due = Float(
        description="Total Due",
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
    notes = Text(
        description="Notes",
    )

    async def compute_totals(self):
        """Compute total_due and max_overdue_days from journal entry lines."""
        env = env_ctx.get()
        contact_id = self.contact_id
        company_id = self.company_id

        query = """
            SELECT
                COALESCE(SUM(jel.debit), 0) - COALESCE(SUM(jel.credit), 0) as total_due,
                COALESCE(MAX(CURRENT_DATE - COALESCE(jel.due_date, je.date)), 0) as max_overdue_days
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND jel.contact_id = $1
              AND a.type = 'Receivable'
              AND je.company_id = $2
        """
        rows = await env.execute_sql(query, contact_id, company_id)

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

            self.current_level = expected
            self.last_followup_level = expected
            self.last_followup_date = date.today()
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
                self.next_action_date = date.today() + timedelta(
                    days=max(1, next_level.delay_days - expected.delay_days)
                )
            else:
                self.next_action_date = None

            await self.save()

        return {"message": f"Follow-up '{expected.name}' processed successfully."}

    async def action_skip(self):
        """Skip the current expected level and advance to the next."""
        with elevate():
            expected = await self.compute_expected_level()
            if not expected:
                raise UserError("No follow-up level to skip.")

            self.current_level = expected
            self.last_followup_date = date.today()
            self.needs_action = False
            await self.save()

        return {"message": f"Skipped follow-up level '{expected.name}'."}

    async def action_reset(self):
        """Reset follow-up status to beginning."""
        with elevate():
            self.current_level = None
            self.last_followup_level = None
            self.last_followup_date = None
            self.next_action_date = None
            self.needs_action = False
            await self.save()

        return {"message": "Follow-up status has been reset."}

    async def _execute_level(self, level):
        """Execute the actions defined on a follow-up level."""
        env = env_ctx.get()
        contact_id = self.contact_id

        # Send email if configured
        if level.send_email and level.email_template:
            await self.fetch_related("contact")
            contact = self.contact
            if contact and contact.email:
                try:
                    await self._send_followup_email(level, contact)
                except Exception as e:
                    logger.error(f"Failed to send follow-up email for contact {contact_id}: {e}")

        # Create activity if configured
        if level.create_activity and level.activity_type:
            try:
                await self._create_followup_activity(level, contact_id)
            except Exception as e:
                logger.error(f"Failed to create follow-up activity for contact {contact_id}: {e}")

    async def _send_followup_email(self, level, contact):
        """Send follow-up email (queued as a Message)."""
        env = env_ctx.get()

        await level.fetch_related("email_template")
        template = level.email_template
        if not template:
            return

        await self.fetch_related("company")
        company = self.company

        # Build email body from template
        subject = template.subject or f"Payment Reminder - {company.name if company else ''}"
        body = template.content or ""

        # Simple template variable replacement
        replacements = {
            "{{ contact.name }}": contact.display_name or contact.name or "",
            "{{ contact.email }}": contact.email or "",
            "{{ company.name }}": company.name if company else "",
            "{{ total_due }}": f"{self.total_due:.2f}",
            "{{ max_overdue_days }}": str(self.max_overdue_days),
            "{{ level.name }}": level.name or "",
        }
        for key, val in replacements.items():
            subject = subject.replace(key, val)
            body = body.replace(key, val)

        user = env.user
        await get_model("Message").queue_email(
            author=user,
            contact_emails=[contact.email],
            subject=subject,
            body=body,
            company=company,
        )

    async def _create_followup_activity(self, level, contact_id):
        """Create a follow-up activity on the contact."""
        env = env_ctx.get()
        Activity = get_model("Activity")

        activity_type_id = level.activity_type_id
        summary = level.activity_summary or f"Follow up: {level.name}"

        await Activity.create(
            name=summary,
            description=f"Payment follow-up for overdue amount of {self.total_due:.2f}. Days overdue: {self.max_overdue_days}.",
            deadline=date.today() + timedelta(days=3),
            activity_type=activity_type_id,
            model="Contact",
            record=contact_id,
            assigned_to=env.user.id if env.user else None,
        )

    async def cron_process_followups(cls):
        """
        Cron job: find all contacts with overdue receivables,
        upsert FollowUpStatus records, and auto-process where configured.
        """
        env = env_ctx.get()

        # Find all contacts with overdue receivable balances, grouped by company
        query = """
            SELECT
                jel.contact_id,
                je.company_id,
                COALESCE(SUM(jel.debit), 0) - COALESCE(SUM(jel.credit), 0) as total_due,
                COALESCE(MAX(CURRENT_DATE - COALESCE(jel.due_date, je.date)), 0) as max_overdue_days
            FROM journalentryline jel
            JOIN journalentry je ON je.id = jel.entry_id
            JOIN account a ON a.id = jel.account_id
            WHERE je.state = 'Posted'
              AND jel.contact_id IS NOT NULL
              AND a.type = 'Receivable'
            GROUP BY jel.contact_id, je.company_id
            HAVING COALESCE(SUM(jel.debit), 0) - COALESCE(SUM(jel.credit), 0) > 0.01
               AND COALESCE(MAX(CURRENT_DATE - COALESCE(jel.due_date, je.date)), 0) > 0
        """
        rows = await env.execute_sql(query)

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

            # Auto-process if the expected level has send_email enabled
            if expected.send_email:
                try:
                    await status.fetch_related("contact", "company")
                    await status._execute_level(expected)

                    await status.update(
                        current_level=expected,
                        last_followup_level=expected,
                        last_followup_date=date.today(),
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
                            next_action_date=date.today()
                            + timedelta(days=max(1, next_level.delay_days - expected.delay_days)),
                        )
                except Exception as e:
                    logger.error(f"Failed to auto-process follow-up for contact {contact_id}: {e}")
