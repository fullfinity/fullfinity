# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Equipment(Model):
    """A maintainable asset — a machine, vehicle, tool or facility item. The single
    record for the asset's identity, custody, warranty and running meter; it owns its
    maintenance history and drives its own operational `state`. Opts into collaboration
    (`_collaborate`) and field-change tracking (`_track`)."""

    _verbose_name = "Equipment"
    _collaborate = True
    _track = True
    _global_search = True
    _order_by = ["name ASC"]
    # `state` is the asset's operating condition, flipped by its maintenance requests — a
    # condition, not a workflow. Nothing locks: a machine under repair is still edited.
    _controlled_edits = []

    name = Char(max_length=255, required=True, index=True, description="Equipment Name")
    active = Boolean(default=True, description="Active")
    image = File(description="Photo")
    category = ManyToOne(
        "EquipmentCategory",
        related_name="equipment",
        description="Category",
        on_delete="SET NULL",
    )

    state = Selection(
        choices=["Operational", "Under Maintenance", "Scrapped"],
        default="Operational",
        description="Status",
        hint="Operational while running; flips to Under Maintenance while a breakdown is open; Scrapped when retired.",
    )

    # --- identification ---
    serial_number = Char(max_length=128, description="Serial Number")
    model_number = Char(max_length=128, description="Model")
    vendor = ManyToOne(
        "Contact",
        related_name="supplied_equipment",
        description="Vendor",
        on_delete="SET NULL",
        hint="Manufacturer or supplier of the equipment.",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )
    location = Char(
        max_length=255,
        description="Location",
        hint="Where the equipment physically sits (site, room, line).",
    )

    # --- custody / responsibility ---
    assigned_user = ManyToOne(
        "User",
        related_name="assigned_equipment",
        description="Used By",
        on_delete="SET NULL",
        hint="Employee who uses or is accountable for this equipment.",
        filter="Q(groups__identifier='core_internal')",
    )
    team = ManyToOne(
        "MaintenanceTeam",
        related_name="equipment",
        description="Maintenance Team",
        on_delete="SET NULL",
        default=lambda self: self._default_team(),
    )
    technician = ManyToOne(
        "User",
        related_name="technician_equipment",
        description="Default Technician",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )

    # --- warranty & cost ---
    purchase_date = Date(description="Purchase Date")
    commission_date = Date(
        description="Commissioned On",
        hint="Date the equipment entered service.",
    )
    warranty_expiration = Date(description="Warranty Expiration")
    cost = Monetary(default=0.0, description="Cost", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="equipment",
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_currency(),
    )

    # --- usage meter (drives meter-based preventive plans) ---
    meter_unit = Char(
        max_length=32,
        description="Meter Unit",
        hint="Unit the meter counts, e.g. Hours, km, Cycles.",
    )
    meter_reading = Float(
        default=0.0,
        description="Current Meter",
        hint="Latest reading; kept in step with the meter log.",
    )
    meter_readings = OneToMany(
        "EquipmentMeterReading",
        related_name="equipment",
        description="Meter Readings",
    )

    note = Text(description="Notes")
    company = ManyToOne(
        "Company",
        related_name="equipment",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    # --- computed KPIs ---
    maintenance_count = Integer(
        default=0,
        description="Maintenance",
        aggregate=Count("requests"),
        store=False,
    )
    open_request_count = Integer(
        default=0,
        description="Open Requests",
        calculate="compute_open_request_count",
        store=False,
    )
    next_preventive_date = Date(
        description="Next Preventive",
        calculate="compute_next_preventive_date",
        store=False,
    )

    async def _default_team(self):
        """The Default Team setting (Maintenance → Setup), as a record."""
        team_id = await get_model("Configuration").get_config("maintenance_default_team")
        team = await get_model("MaintenanceTeam").filter(id=team_id).first() if team_id else None
        # One setting serves every company, but a team may belong to one: equipment of
        # another company gets no team rather than a reference across companies.
        if team is not None and team.company_id and team.company_id != self.company_id:
            return None
        return team

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    async def _resync_meter_from_log(self):
        """Set `meter_reading` from the most recent reading in the meter log (or 0
        when the log is empty). Called by the meter-reading lifecycle so the
        denormalised current meter never drifts."""
        Reading = get_model("EquipmentMeterReading")
        latest = (
            await Reading.filter(equipment=self)
            .order_by("date DESC", "id DESC")
            .first()
        )
        new_value = latest.value if latest else 0.0
        if (self.meter_reading) != new_value:
            await self.update(meter_reading=new_value)

    @Model.calculate()
    async def compute_open_request_count(self):
        """Open requests per equipment — ONE grouped query for the whole page.

        Not an `aggregate=Count(...)`: "open" is the STAGE's `is_done`, and an aggregate's
        filter may only test the counted row's own columns.
        """
        records = [record for record in self]
        for record in records:
            record.open_request_count = 0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        rows = (
            await get_model("MaintenanceRequest")
            .filter(Q(equipment__in=ids), stage__is_done__eq=False)
            .order_by()
            .annotate(open_count=Count())
            .group_by("equipment__id")
            .all()
        )
        by_parent = {row["equipment__id"]: row.get("open_count") or 0 for row in rows}
        for record in records:
            record.open_request_count = by_parent.get(record.id, 0)

    @Model.calculate()
    async def compute_next_preventive_date(self):
        """The soonest calendar service due on any active plan covering each unit — ONE
        grouped query for the whole page.

        Not an `aggregate=Min(...)`: whether a schedule has a due date that means anything is
        the PLAN's trigger and active flag, and an aggregate's filter may only test the
        schedule row's own columns.
        """
        records = [record for record in self]
        for record in records:
            record.next_preventive_date = None
        ids = [record.id for record in records if isinstance(record.id, int)]
        if not ids:
            return

        rows = (
            await get_model("MaintenancePlanLine")
            .filter(
                Q(equipment__in=ids),
                plan__active=True,
                plan__trigger="Calendar",
                next_due_date__isnull=False,
            )
            .order_by()
            .annotate(soonest=Min("next_due_date"))
            .group_by("equipment__id")
            .all()
        )
        soonest = {row["equipment__id"]: row.get("soonest") for row in rows}
        for record in records:
            record.next_preventive_date = soonest.get(record.id)
