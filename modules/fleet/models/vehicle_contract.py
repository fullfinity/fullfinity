# SPDX-License-Identifier: Apache-2.0
import logging
from datetime import timedelta

from fullfinity.engine.base import *

_logger = logging.getLogger(__name__)


def _dated_state(end_date, today):
    """What a contract's expiry date alone says: good through its last day, Expired after."""
    return "Expired" if end_date and end_date < today else "Active"


class VehicleContract(Model):
    """A dated obligation on a vehicle — a lease, loan, insurance policy, registration,
    road tax or inspection. One model drives the whole renewal calendar: `end_date` is
    the expiry the reminder cron watches, and `state` is derived from it."""

    _verbose_name = "Vehicle Contract"
    _collaborate = True
    _order_by = ["end_date ASC", "id DESC"]

    name = Char(max_length=255, required=True, description="Reference", hint="e.g. Fleet Lease #4471")
    vehicle = ManyToOne(
        "Equipment",
        related_name="contracts",
        required=True,
        on_delete="CASCADE",
        description="Vehicle",
    )
    # A contract belongs to the company holding its vehicle — so its expiry and reminders are
    # read on that company's day (`D('today')` follows this path in a query).
    company = ManyToOne(
        "Company",
        related_name="vehicle_contracts",
        description="Company",
        related_field="vehicle__company",
        store=False,
        on_delete="SET NULL",
    )
    contract_type = Selection(
        choices=["Lease", "Loan", "Insurance", "Registration", "Road Tax", "Inspection"],
        default="Insurance",
        required=True,
        description="Type",
    )
    vendor = ManyToOne(
        "Contact",
        related_name="vehicle_contracts",
        on_delete="SET NULL",
        description="Provider",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    start_date = Date(description="Start")
    end_date = Date(description="Expiry / Renewal", index=True)
    amount = Monetary(default=0.0, description="Amount", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="vehicle_contracts",
        on_delete="RESTRICT",
        default=lambda self: self._default_currency(),
        description="Currency",
    )
    recurrence = Selection(
        choices=["One-time", "Monthly", "Quarterly", "Yearly"],
        default="Yearly",
        description="Recurrence",
    )
    state = Selection(
        choices=["Active", "Expired", "Cancelled"],
        default="Active",
        description="Status",
        calculate="compute_state",
        track=True,
        store=True,
    )
    reminder_sent = Boolean(default=False, description="Reminder Sent")
    reference_number = Char(max_length=128, description="Policy / Reference No.")
    note = Text(description="Notes")

    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("end_date", "vehicle")
    async def compute_state(self):
        await self.fetch_related("vehicle")
        for record in self:
            # A cancellation is sticky; otherwise derive from the expiry date — read on the day
            # of the company that holds the vehicle.
            if record.state == "Cancelled":
                continue
            record.state = _dated_state(record.end_date, await record._company_today())

    async def action_cancel(self):
        """End the contract early — a policy surrendered, a lease handed back. Cancelled is
        kept whatever its date says, and a cancelled contract raises no renewal reminder."""
        if self.state == "Cancelled":
            raise UserError(t("This contract is already cancelled."))
        await self.update(state="Cancelled")

    async def action_reinstate(self):
        """Undo a cancellation: the contract goes back to what its expiry date says."""
        if self.state != "Cancelled":
            raise UserError(t("Only a cancelled contract can be reinstated."))
        await self.update(state=_dated_state(self.end_date, await self._company_today()))

    async def _company_today(self):
        """The day of the company holding the vehicle — what "expired" and "due" mean here."""
        await self.fetch_related("vehicle")
        return await company_today(self.vehicle.company_id if self.vehicle else None)

    async def expire_lapsed(cls):
        """Flip every Active contract whose expiry has passed to Expired.

        The state is stored and derived from `end_date`, so it is only recomputed when the
        date is edited — and an expiry is the date staying the same while today moves past
        it. Without this sweep a contract read Active forever after it ran out. Run by the
        daily renewal cron, before reminders, so a lapsed contract is never reminded as live.
        """
        # Lapsed on the day of the company that holds the vehicle.
        lapsed = await cls.filter(state="Active", end_date__lt=D("today")).all()
        if lapsed:
            await cls.update(lapsed, state="Expired")
        return len(lapsed)

    async def update(cls, records, **vals):
        # A renewal (new expiry) re-arms the reminder unless the caller set it explicitly.
        if "end_date" in vals and "reminder_sent" not in vals:
            vals["reminder_sent"] = False
        return await super().update(records, **vals)

    async def run_renewal_reminders(cls):
        """Cron: raise a renewal activity for every active contract whose expiry falls
        within its company's lead time and hasn't been reminded yet. Per-record errors
        are logged and skipped so one bad contract never stalls the sweep."""
        await cls.expire_lapsed()
        contracts = await cls.filter(
            state="Active", reminder_sent=False, end_date__isnull=False
        ).prefetch_related("vehicle").all()
        raised = 0
        for contract in contracts:
            try:
                async with savepoint():
                    if await contract._raise_reminder_if_due(await contract._company_today()):
                        raised += 1
            except Exception:
                _logger.exception("Renewal reminder failed for contract %s", contract.id)
                continue
        return raised

    async def _raise_reminder_if_due(self, today):
        vehicle = self.vehicle
        if not vehicle:
            return False
        lead_days = await self._lead_days(vehicle)
        if self.end_date > today + timedelta(days=lead_days):
            return False

        assignee = await self._resolve_assignee(vehicle)
        if not assignee:
            _logger.info(
                "Contract %s due but no assignee on vehicle %s; will retry", self.id, vehicle.id
            )
            return False

        Activity = get_model("Activity")
        activity_type = await self._reminder_activity_type()
        # The text is saved once and read by one person — the assignee — so it is written
        # in THEIR language. It carries no date: the expiry is the activity's `deadline`,
        # which every view formats for whoever is reading. A date baked into the prose froze
        # it in one English form ("expires 10 Nov 2026") for good.
        from fullfinity.engine.jinja_filters import get_language_locale

        code, _direction = await get_language_locale(env_ctx.get(), language_id=assignee.language_id)
        token = language_ctx.set(code)
        try:
            name = t("Renew {kind}: {contract}", kind=t(self.contract_type), contract=self.name)
            description = t(
                "The {kind} on {vehicle} is about to expire.",
                kind=t(self.contract_type), vehicle=vehicle.name,
            )
        finally:
            language_ctx.reset(token)
        await Activity.create(
            name=name,
            description=description,
            activity_type=activity_type,
            model="Equipment",
            record=vehicle.id,
            deadline=self.end_date,
            assigned_to=assignee,
        )
        await self.update(reminder_sent=True)
        return True

    async def _lead_days(self, vehicle):
        CompanyConfig = get_model("CompanyConfig")
        value = await CompanyConfig.get_value("fleet_renewal_lead_days", vehicle.company_id)
        try:
            return int(value)
        except (TypeError, ValueError):
            return 30

    async def _resolve_assignee(self, vehicle):
        """Who gets the renewal to-do: the vehicle's own responsible user, else a
        fleet manager. Never assigns to nobody — returns None only when the whole
        deployment has no fleet manager, in which case the reminder is retried."""
        await vehicle.fetch_related("technician", "assigned_user")
        if vehicle.technician:
            return vehicle.technician
        if vehicle.assigned_user:
            return vehicle.assigned_user
        Group = get_model("Group")
        User = get_model("User")
        manager_group = await Group.filter(
            module="fleet", name="Manager", category="Fleet"
        ).first()
        if manager_group:
            return (
                await User.filter(Q(groups__id=manager_group.id) & Q(active=True))
                .order_by("id ASC")
                .first()
            )
        return None

    async def _reminder_activity_type(cls):
        # By identifier, not name: the type ships in data/ and the company may rename it.
        return await get_model("ActivityType").resolve_shipped("fleet_activity_reminder")
