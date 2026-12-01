# SPDX-License-Identifier: Apache-2.0
"""Maintenance data migrations — hooks referenced by `data`/`complex` ledger entries."""


async def split_plans_into_units(env):
    """`data` id=1: a preventive plan used to belong to exactly ONE equipment and carry that
    unit's schedule itself. A plan is now a routine covering any number of units, each on its
    own `MaintenancePlanLine`. Give every existing plan its one line, carrying the unit and its
    schedule over unchanged, and point the requests the plan raised at that line.

    Runs BEFORE the ledger entries that drop `maintenanceplan.equipment_id` / `next_due_date` /
    `last_meter_service` (ids 2-4), so the old columns are still there to read.

    - **No schedule shifts.** A Calendar plan's next due date and every plan's meter at last
      service move to the line verbatim. A Meter plan's date is not carried: nothing ever acted
      on it (the meter is its trigger), and a Meter unit has no due date by design.
    - **Requests follow.** Each request the plan raised gets `plan_line` = the new line, so
      completing one still re-anchors that unit's schedule.
    - **Demo/seed records line up.** A plan created from a data file has an authored
      `identifier`; its migrated line gets `<identifier>_line`, so a data file declaring that
      line (as the maintenance demo does) finds it rather than creating a duplicate the unique
      constraint would refuse. A plan created in the app carries the engine's generated
      `MaintenancePlan_<uuid>`; its line gets a generated one of its own, as any new line would.
    - **Idempotent, and a no-op on a fresh database** — guarded on the old column existing,
      and a plan that already has its line is skipped.
    """
    conn = env.conn
    columns = {
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'maintenanceplan'"
        )
    }
    if "equipment_id" not in columns:
        return
    next_due = (
        "CASE WHEN p.trigger = 'Calendar' THEN p.next_due_date END" if "next_due_date" in columns else "NULL"
    )
    last_meter = "p.last_meter_service" if "last_meter_service" in columns else "NULL"

    await conn.execute(
        f"""
        INSERT INTO maintenanceplanline
            (plan_id, equipment_id, next_due_date, last_meter_service, company_id, identifier,
             created_date, updated_date, created_by_id, updated_by_id)
        SELECT p.id, p.equipment_id, {next_due}, {last_meter}, p.company_id,
               CASE WHEN p.identifier IS NULL OR p.identifier = ''
                         OR starts_with(p.identifier, 'MaintenancePlan_')
                    THEN 'MaintenancePlanLine_' || gen_random_uuid()::text
                    ELSE p.identifier || '_line' END,
               COALESCE(p.created_date, now()), now(), p.created_by_id, p.updated_by_id
        FROM maintenanceplan p
        WHERE p.equipment_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM maintenanceplanline l
              WHERE l.plan_id = p.id AND l.equipment_id = p.equipment_id
          )
        """
    )
    await conn.execute(
        """
        UPDATE maintenancerequest r
        SET plan_line_id = l.id
        FROM maintenanceplan p
        JOIN maintenanceplanline l ON l.plan_id = p.id AND l.equipment_id = p.equipment_id
        WHERE r.plan_id = p.id AND r.plan_line_id IS NULL
        """
    )
