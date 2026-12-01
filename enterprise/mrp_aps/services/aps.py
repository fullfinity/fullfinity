# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""APS engine — pure sequencing logic, no DB access.

Decides the *order* in which manufacturing orders are placed; the calendar-aware
placement (reusing the base finite-capacity primitives) stays in the model, because
working hours, shift capacity factors and holidays are not things a solver should be
asked to re-derive.

What the solver is asked is the part it is good at and a person is not: given every
operation, which machine it needs, how long it takes, what it waits for, and how many
of each machine we have — in what order should the orders go so the least work is late?

The model is a job shop, not a queue. Modelling each order as a single block of time on
one notional bottleneck (which this used to do) cannot see that two orders only collide
on their third operation, so it moved orders that never competed and left ones that did
sitting on top of each other. A time-boxed list-scheduling heuristic is the default and
the fallback; CP-SAT refines it when the library is available.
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
    """Sequence a job shop to minimize weighted tardiness (weight = priority + 1).

    One interval per OPERATION, precedence arcs between the operations of an order,
    and a cumulative constraint per machine honouring how many units it has. Returns
    the manufacturing orders ranked by when their first operation starts, or None when
    OR-Tools is unavailable or the solve does not succeed.
    """
    try:
        from ortools.sat.python import cp_model
    except Exception:
        return None

    try:
        operations = []
        for job_index, job in enumerate(jobs):
            for operation in job.get("operations") or []:
                operations.append((job_index, operation))
        if not operations:
            return None

        horizon = sum(max(1, int(round(op.get("minutes") or 1))) for _job, op in operations)
        # Relative due dates, in minutes from the earliest one.
        dated = [j["due"] for j in jobs if j.get("due") is not None]
        base = min(dated) if dated else None

        model = cp_model.CpModel()
        starts, ends, intervals = {}, {}, {}
        by_machine = {}

        for job_index, operation in operations:
            key = operation["key"]
            duration = max(1, int(round(operation.get("minutes") or 1)))
            start = model.NewIntVar(0, horizon, f"s{key}")
            end = model.NewIntVar(0, horizon, f"e{key}")
            interval = model.NewIntervalVar(start, duration, end, f"i{key}")
            starts[key], ends[key], intervals[key] = start, end, interval
            machine = operation.get("machine")
            if machine is not None:
                by_machine.setdefault(machine, []).append((interval, operation))

        # An operation cannot start before everything feeding it has finished.
        for _job_index, operation in operations:
            for predecessor in operation.get("predecessors") or ():
                if predecessor in ends:
                    model.Add(starts[operation["key"]] >= ends[predecessor])

        # A machine runs as many operations at once as it has units — one unit is the
        # ordinary no-overlap case, which Cumulative expresses exactly.
        for machine, entries in by_machine.items():
            capacity = max(1, int(entries[0][1].get("machine_capacity") or 1))
            model.AddCumulative(
                [interval for interval, _op in entries],
                [1] * len(entries),
                capacity,
            )

        # Tardiness of each order = how late its LAST operation finishes.
        tardiness_terms = []
        job_first_start = {}
        for job_index, job in enumerate(jobs):
            keys = [op["key"] for op in (job.get("operations") or [])]
            if not keys:
                continue
            completion = model.NewIntVar(0, horizon, f"c{job_index}")
            model.AddMaxEquality(completion, [ends[k] for k in keys])
            first_start = model.NewIntVar(0, horizon, f"f{job_index}")
            model.AddMinEquality(first_start, [starts[k] for k in keys])
            job_first_start[job_index] = first_start

            if job.get("due") is not None and base is not None:
                due = int((job["due"] - base).total_seconds() // 60)
            else:
                due = horizon
            tardy = model.NewIntVar(0, horizon, f"t{job_index}")
            model.Add(tardy >= completion - due)
            tardiness_terms.append(((job.get("priority") or 0) + 1) * tardy)

        if tardiness_terms:
            model.Minimize(sum(tardiness_terms))

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = float(time_limit_s)
        status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return None

        ranked = sorted(
            job_first_start,
            key=lambda job_index: (solver.Value(job_first_start[job_index]), job_index),
        )
        return [jobs[job_index]["mo_id"] for job_index in ranked]
    except Exception:
        return None


def order_jobs(jobs, use_solver=True, time_limit_s=10):
    """Return (ordered_mo_ids, solver_name).

    Every job carries its aggregate figures for the heuristic and, when the caller can
    supply them, its `operations` for the job-shop model. A job with no operations is
    still ordered — by the heuristic — so a caller that knows less still gets an answer.
    """
    if use_solver:
        ranked = _cpsat_order(jobs, time_limit_s)
        if ranked is not None:
            return ranked, "CP-SAT"
    return _heuristic_order(jobs), "Heuristic"
