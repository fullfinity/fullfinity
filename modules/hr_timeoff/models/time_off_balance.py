# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import round_float
from fullfinity.engine.utils import get_current_user_group_identifiers

# Who reads every employee's balance — the same groups the ledger's "HR sees all" record
# rule names (security.yaml). Everyone else reads their own and their direct reports'.
_SEES_ALL = {"hr_assistant", "hr_manager", "core_admin"}


class TimeOffBalance(Model):
    """Time Off → Balances: one row per employee and time off type — the opening balance,
    what accrued, what was allocated, what was taken, what is waiting for approval, and
    what is left.

    Nothing is stored. Accrual is continuous and never posted, so a balance only exists as
    the answer `TimeOffType.balance_details` gives; this screen asks it for every row on the
    page at once and shows its parts as they are, so the columns always add up:
    Available = Opening + Accrued + Allocated − Taken. It never splits the ledger itself —
    an opening balance is a starting point, not time given or taken.
    """

    _transient = True
    _verbose_name = "Time Off Balance"

    employee = ManyToOne("Employee", related_name="time_off_balance_rows", store=False,
                         on_delete="SET NULL", description="Employee")
    time_off_type = ManyToOne("TimeOffType", related_name="balance_rows", store=False,
                              on_delete="SET NULL", description="Time Off Type")
    opening = Float(precision=2, store=False, nullable=True, description="Opening",
                    hint="The latest opening balance recorded for the employee. The other "
                    "columns count only what happened after its date. Blank when there is none.")
    accrued = Float(precision=2, store=False, description="Accrued",
                    hint="What the type's accrual plan has added to the balance so far.")
    allocated = Float(precision=2, store=False, description="Allocated",
                      hint="Days or hours granted by hand: allocations and positive adjustments.")
    taken = Float(precision=2, store=False, description="Taken",
                  hint="Approved time off, and negative adjustments.")
    pending = Float(precision=2, store=False, description="Pending Approval",
                    hint="Requested time off still waiting for approval. Not yet deducted.")
    available = Float(precision=2, store=False, description="Available")
    cap = Float(precision=2, store=False, nullable=True, description="Maximum Balance",
                hint="Where the accrual plan stops accruing. Blank when there is no limit.")

    async def ui_balances(self, **_):
        """The rows of the Balances list, as of today."""
        Employee = get_model("Employee")
        TimeOffType = get_model("TimeOffType")
        TimeOffLedger = get_model("TimeOffLedger")
        TimeOffRequest = get_model("TimeOffRequest")

        employees_q = Q(active=True)
        uid = env_ctx.get().user_id
        if uid and not (get_current_user_group_identifiers() & _SEES_ALL):
            employees_q &= Q(user__id=uid) | Q(manager__user__id=uid)
        employees = await Employee.filter(employees_q).order_by("name ASC").all()
        types = await TimeOffType.filter(active=True).prefetch_related("accrual_plan").order_by("name ASC").all()
        if not employees or not types:
            return {"rows": []}
        employee_ids = [e.id for e in employees]

        # Which pairs have ledger entries, and the pending requests — one grouped query each.
        on_ledger = set()
        rows = await (
            TimeOffLedger.filter(Q(employee__in=employee_ids))
            .order_by().annotate(entries=Count("id"))
            .group_by("employee__id", "time_off_type__id").all()
        )
        for row in rows:
            on_ledger.add((row["employee__id"], row["time_off_type__id"]))
        pending = {}
        rows = await (
            TimeOffRequest.filter(Q(employee__in=employee_ids), Q(state__in=["To Approve", "HR Approval"]))
            .order_by().annotate(total=Sum("duration"))
            .group_by("employee__id", "time_off_type__id").all()
        )
        for row in rows:
            pending[(row["employee__id"], row["time_off_type__id"])] = float(row["total"] or 0.0)

        # A type with an accrual plan applies to everyone; any other type only to the
        # employees who have something on it.
        pairs = []
        for employee in employees:
            for ltype in types:
                key = (employee.id, ltype.id)
                if ltype.accrual_plan or key in on_ledger or key in pending:
                    pairs.append((employee, ltype))
        if not pairs:
            return {"rows": []}

        # Each employee's balance is as of today in their own company.
        today = {}
        for employee, _ in pairs:
            if employee.company_id not in today:
                today[employee.company_id] = await company_today(employee.company_id)
        details = await TimeOffType.balance_details(
            [(employee, ltype, today[employee.company_id]) for employee, ltype in pairs]
        )

        result = []
        for index, ((employee, ltype), detail) in enumerate(zip(pairs, details), start=1):
            plan = ltype.accrual_plan
            result.append({
                "id": index,
                "employee": {"id": employee.id, "display_name": employee.name},
                "time_off_type": {"id": ltype.id, "display_name": ltype.name},
                "opening": detail["opening"],
                "accrued": detail["accrued"],
                "allocated": detail["allocated"],
                "taken": detail["taken"],
                "pending": round_float(pending.get((employee.id, ltype.id), 0.0), digits=2),
                "available": detail["available"],
                "cap": plan.cap if plan and plan.cap else None,
            })
        return {"rows": result}
