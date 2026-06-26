"""APS engine — pure sequencing logic, no DB access.

Decides the *order* in which manufacturing orders are placed; the calendar-aware
placement (reusing the base finite-capacity primitives) stays in the model. A
time-boxed heuristic is the default; an OR-Tools CP-SAT backend refines the order
when the library is available, falling back to the heuristic on any failure.
"""

from datetime import datetime

# Far-future sort key for jobs with no due date (sort them last).
_FAR_FUTURE = datetime.max


def _heuristic_order(jobs):
    """Priority desc, then earliest due, then longest job first (bottleneck-first
    as a tiebreak). ``jobs`` is a list of dicts: {mo_id, priority, due, total_minutes}."""
    def key(j):
        due = j.get("due")
        return (
            -(j.get("priority") or 0),
            due is None,                 # dated jobs before undated
            due or _FAR_FUTURE,
            -(j.get("total_minutes") or 0),
        )
    return [j["mo_id"] for j in sorted(jobs, key=key)]


def _cpsat_order(jobs, time_limit_s):
    """Optional CP-SAT refinement: sequence jobs on an aggregate bottleneck to
    minimize weighted tardiness (weight = priority + 1). Returns an mo_id order, or
    None when OR-Tools is unavailable or the solve does not succeed."""
    try:
        from ortools.sat.python import cp_model
    except Exception:
        return None

    try:
        # Map due dates to integer minutes from the earliest due (relative horizon).
        dued = [j for j in jobs if j.get("due") is not None]
        base = min((j["due"] for j in dued), default=None)

        durations = [max(1, int(round(j.get("total_minutes") or 1))) for j in jobs]
        horizon = sum(durations)
        weights = [(j.get("priority") or 0) + 1 for j in jobs]
        dues = []
        for j in jobs:
            if j.get("due") is not None and base is not None:
                dues.append(int((j["due"] - base).total_seconds() // 60))
            else:
                dues.append(horizon)

        model = cp_model.CpModel()
        starts, ends, intervals, tardies = [], [], [], []
        for i, dur in enumerate(durations):
            s = model.NewIntVar(0, horizon, f"s{i}")
            e = model.NewIntVar(0, horizon, f"e{i}")
            intervals.append(model.NewIntervalVar(s, dur, e, f"iv{i}"))
            starts.append(s)
            ends.append(e)
            t = model.NewIntVar(0, horizon, f"t{i}")
            model.Add(t >= e - dues[i])
            tardies.append(t)
        model.AddNoOverlap(intervals)
        model.Minimize(sum(weights[i] * tardies[i] for i in range(len(jobs))))

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = float(time_limit_s)
        status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return None
        return [jobs[i]["mo_id"] for i in sorted(range(len(jobs)), key=lambda i: solver.Value(starts[i]))]
    except Exception:
        return None


def order_jobs(jobs, use_solver=True, time_limit_s=10):
    """Return (ordered_mo_ids, solver_name)."""
    if use_solver:
        ranked = _cpsat_order(jobs, time_limit_s)
        if ranked is not None:
            return ranked, "CP-SAT"
    return _heuristic_order(jobs), "Heuristic"
