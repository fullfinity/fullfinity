# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeTerminal(Model):
    """Adds the two credentials an employee uses to identify at the attendance terminal.

    Both are gated to `hr_manager` at field level (hidden from a normal employee's
    serialize/form) — they're manager-issued credentials, not self-service. The terminal
    endpoint reads them under `elevate()`, so the gate doesn't get in its way. Each is
    globally unique when set: a physical terminal serves everyone, so a PIN or badge
    must resolve to exactly one person or it isn't an identity.
    """

    __inherit__ = "Employee"

    attendance_pin = Char(
        max_length=32,
        index=True,
        groups=("hr_manager",),
        description="Attendance PIN",
        hint="Personal code the employee types at the terminal (PIN mode). Unique within the company.",
    )
    attendance_badge = Char(
        max_length=64,
        index=True,
        groups=("hr_manager",),
        description="Badge / RFID ID",
        hint="Badge or RFID id read at the terminal (Badge mode). Unique within the company.",
    )

    async def create(cls, records):
        for record in records:
            _normalize_kiosk_ids(record)
        result = await super().create(records)
        for instance in result:
            await cls._assert_unique(instance.id, "attendance_pin", instance.attendance_pin, "PIN")
            await cls._assert_unique(instance.id, "attendance_badge", instance.attendance_badge, "badge id")
        return result

    async def update(cls, records, **vals):
        touches_kiosk = "attendance_pin" in vals or "attendance_badge" in vals
        if touches_kiosk:
            _normalize_kiosk_ids(vals)
        result = await super().update(records, **vals)
        if touches_kiosk:
            for record in records:
                if "attendance_pin" in vals:
                    await cls._assert_unique(record.id, "attendance_pin", vals["attendance_pin"], "PIN")
                if "attendance_badge" in vals:
                    await cls._assert_unique(record.id, "attendance_badge", vals["attendance_badge"], "badge id")
        return result

    async def _assert_unique(cls, employee_id, field, value, label):
        """Reject a PIN/badge already held by another employee IN THE SAME COMPANY. Uniqueness
        is per-company because each company runs its own terminal serving only its own roster —
        two people at different companies may safely share a PIN. Run post-write so it catches
        raced/bulk collisions too; the transaction rolls back on raise."""
        if not value:
            return
        Employee = get_model("Employee")
        me = await Employee.filter(id=employee_id).first()
        company_id = me.company_id if me else None
        clash_q = Q(**{field: value}) & ~Q(id=employee_id)
        clash_q &= Q(company=company_id) if company_id else Q(company__isnull=True)
        clash = await Employee.filter(clash_q).first()
        if clash:
            raise ValidationError(
                t(
                    "The attendance {label} '{value}' is already assigned to {name} in this "
                    "company. Each employee needs a unique {label} within their company.",
                    label=label,
                    value=value,
                    name=clash.name,
                )
            )


def _normalize_kiosk_ids(vals):
    """Trim whitespace; treat blank as unset (None) so empty strings never collide."""
    for field in ("attendance_pin", "attendance_badge"):
        if field in vals:
            raw = vals[field]
            vals[field] = raw.strip() if isinstance(raw, str) and raw.strip() else None
