# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import calendar
from datetime import date, datetime, timedelta

from fullfinity.engine.base import *

from ._capacity import load_over

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_DOW = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]


def _classify(load_pct, overload):
    """Map a load to a heat level key (matches the levels declared in the view)."""
    if overload:
        return "over"
    if load_pct <= 0:
        return "idle"
    if load_pct < 70:
        return "low"
    if load_pct < 90:
        return "mid"
    return "high"


def _parse_anchor(anchor, today):
    """Anchor (the timeline origin) arrives as 'YYYY-MM-DD' from the view; fall
    back to ``today`` (the company's day) when absent or unparseable."""
    if not anchor:
        return today
    try:
        return datetime.strptime(anchor[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return today


def _buckets_for(bucket, anchor, today):
    """Return a list of (start, end_exclusive, label, sublabel, weekend, is_current)
    for the requested granularity, starting at ``anchor``: Day (14 days), Week (8
    weeks), Month (6 months). ``today`` only drives the current-period marker."""
    out = []
    if bucket == "Week":
        monday = anchor - timedelta(days=anchor.weekday())
        for i in range(8):
            s = monday + timedelta(weeks=i)
            e = s + timedelta(days=7)
            last = s + timedelta(days=6)
            sub = f"–{last.day}" if last.month == s.month else f"–{_MONTHS[last.month - 1]} {last.day}"
            out.append((s, e, f"{_MONTHS[s.month - 1]} {s.day}", sub, False, s <= today < e))
    elif bucket == "Month":
        y, m = anchor.year, anchor.month
        for i in range(6):
            mm = (m - 1 + i) % 12 + 1
            yy = y + (m - 1 + i) // 12
            s = date(yy, mm, 1)
            e = date(yy, mm, calendar.monthrange(yy, mm)[1]) + timedelta(days=1)
            out.append((s, e, _MONTHS[mm - 1], str(yy), False, yy == today.year and mm == today.month))
    else:  # Day
        for i in range(14):
            d = anchor + timedelta(days=i)
            out.append((d, d + timedelta(days=1), f"{_MONTHS[d.month - 1]} {d.day}", _DOW[d.weekday()], d.weekday() >= 5, d == today))
    return out


class WorkCenterLoad(Model):
    """Computed read model behind the work-center load board. ``ui_load`` is the
    view's ``data_method`` (see docs/views/data-method.md): it returns a
    render-ready matrix in the generic TimelineHeatmap shape (buckets × rows ×
    cells) at Day / Week / Month granularity, starting at the view's anchor.

    Unlike a record-sourced board it lists EVERY active work center (idle ones
    included) and each cell carries true load % and an overload flag — the whole
    point of a capacity board, which a record query cannot produce."""

    _transient = True
    _verbose_name = "Work Center Load"

    async def ui_load(self, bucket="Day", anchor=None):
        """Load matrix across active work centers at the requested granularity,
        starting at ``anchor`` (the view passes its live timeline params)."""
        WorkCenter = get_model("WorkCenter")

        today = await company_today()
        origin = _parse_anchor(anchor, today)
        ranges = _buckets_for(bucket if bucket in ("Day", "Week", "Month") else "Day", origin, today)
        buckets = [
            {"label": label, "sublabel": sub, "weekend": wk, "today": cur}
            for (_s, _e, label, sub, wk, cur) in ranges
        ]

        rows = []
        for wc in await WorkCenter.filter(active=True).order_by("sequence ASC", "name ASC").all():
            cells = []
            for (s, e, *_rest) in ranges:
                totals = await load_over(wc, s, e)
                gross, scheduled = totals["gross"], totals["booked"]
                overload = scheduled > gross
                if gross > 0:
                    load_pct = round(scheduled / gross * 100, 1)
                else:
                    load_pct = 100.0 if scheduled > 0 else 0.0
                cells.append({
                    "value": load_pct,
                    "display": f"{round(load_pct)}%" if load_pct > 0 else "",
                    "tooltip": t("{scheduled} / {gross} min · {percent}%",
                                 scheduled=round(scheduled), gross=round(gross), percent=load_pct),
                    "level": _classify(load_pct, overload),
                })
            rows.append({"id": wc.id, "label": wc.name, "sublabel": wc.code or "", "cells": cells})

        return {"buckets": buckets, "rows": rows}
