# SPDX-License-Identifier: Apache-2.0
"""Which fiscal year a date falls in — the pure rule, kept apart from where the setting lives.

A company's fiscal year ends on a month and day it chooses (31 March in India, 30 June in
Australia, 31 December by default). Every report default, period comparison and the
balance sheet's current-year earnings ask the same question — "which fiscal year is this
date in?" — and they get ONE answer: `Configuration.fiscal_year(on, company_id)`, which
reads the company's setting and calls `fiscal_year_bounds` here.

A day past the end of its month is read as that month's last day, so "29 February"
ends on the 28th in a common year, and "31" means the month's end in a 30-day month.
"""

import calendar
from datetime import date, timedelta

# Selection values are the readable month names (stored and shown as-is).
MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def _year_end(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def fiscal_year_bounds(on: date, end_month: str, end_day: int) -> tuple:
    """(first day, last day) of the fiscal year containing `on`.

    `end_month` is a month name from MONTHS; `end_day` its day (clamped to the month).
    """
    month = MONTHS.index(end_month) + 1
    day = int(end_day)
    end = _year_end(on.year, month, day)
    if on > end:
        end = _year_end(on.year + 1, month, day)
    start = _year_end(end.year - 1, month, day) + timedelta(days=1)
    return start, end


def _add_months(d: date, months: int) -> date:
    """`d` moved by whole months, clamped to the target month's length."""
    index = d.month - 1 + months
    year, month = d.year + index // 12, index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def fiscal_months(start: date) -> list:
    """The twelve (first day, last day) months of the fiscal year starting on `start`.

    A year that ends on a month's last day has calendar months; one ending mid-month (the
    15th) has months that run 16th to 15th, so every month of the year is a whole month.
    """
    return [
        (_add_months(start, i), _add_months(start, i + 1) - timedelta(days=1))
        for i in range(12)
    ]


def fiscal_year_label(start: date, end: date) -> str:
    """How a fiscal year is named: "2026" when it is a calendar year's, else the two years
    it spans ("2025–26")."""
    if start.year == end.year:
        return str(end.year)
    return f"{start.year}–{end.year % 100:02d}"


def fiscal_quarter_bounds(on: date, end_month: str, end_day: int) -> tuple:
    """(first day, last day) of the fiscal QUARTER containing `on` — the fiscal year cut into
    four three-month runs from its first day."""
    start, end = fiscal_year_bounds(on, end_month, end_day)
    for quarter in range(4):
        q_start = _add_months(start, 3 * quarter)
        q_end = end if quarter == 3 else _add_months(start, 3 * (quarter + 1)) - timedelta(days=1)
        if q_start <= on <= q_end:
            return q_start, q_end
    return start, end  # unreachable: the four quarters cover the year


def report_periods(today: date, end_month: str, end_day: int) -> dict:
    """The periods a report toolbar offers in one click, for a company's fiscal year.

    `ranges` (for a From–To report) and `dates` (for an As-of report), each a list of
    (English label, value) — the caller translates the labels. Months are calendar months;
    quarters and years are FISCAL.
    """
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    q_start, q_end = fiscal_quarter_bounds(today, end_month, end_day)
    pq_start, pq_end = fiscal_quarter_bounds(q_start - timedelta(days=1), end_month, end_day)
    y_start, y_end = fiscal_year_bounds(today, end_month, end_day)
    py_start, py_end = fiscal_year_bounds(y_start - timedelta(days=1), end_month, end_day)
    return {
        "ranges": [
            ("This Month", (month_start, _add_months(month_start, 1) - timedelta(days=1))),
            ("Last Month", (last_month_end.replace(day=1), last_month_end)),
            ("This Fiscal Quarter", (q_start, q_end)),
            ("Last Fiscal Quarter", (pq_start, pq_end)),
            ("Fiscal Year to Date", (y_start, today)),
            ("This Fiscal Year", (y_start, y_end)),
            ("Last Fiscal Year", (py_start, py_end)),
        ],
        "dates": [
            ("Today", today),
            ("End of Last Month", last_month_end),
            ("End of Last Fiscal Quarter", pq_end),
            ("End of Last Fiscal Year", py_end),
        ],
    }


# How often a company files its tax return. Selection values, stored and shown as-is.
RETURN_PERIODS = ["Monthly", "Every Two Months", "Quarterly", "Every Four Months", "Every Six Months", "Yearly"]
# Each multi-month period is a run of whole months on a grid that starts in the company's
# chosen month (`tax_return_quarter_start`) and repeats every period. One rule serves every
# country: the UK and the UAE stagger quarters (Jan/Apr/Jul/Oct, Feb/May/Aug/Nov or
# Mar/Jun/Sep/Dec); Ireland's two-monthly periods start in January, March, May… (Revenue,
# "When VAT becomes payable") and its four- and six-monthly ones on the same calendar grid;
# New Zealand's 2- and 6-monthly GST periods "must align to your balance date" (IR375) — a
# March balance date starts them in April — and a 2-monthly filer may choose odd or even months.
_PERIOD_MONTHS = {"Every Two Months": 2, "Quarterly": 3, "Every Four Months": 4, "Every Six Months": 6}
# The month the grid starts in. Any month: only its position in the period matters.
QUARTER_STARTS = list(MONTHS)


def return_period_bounds(on: date, period: str, quarter_start: str, fy_end_month: str, fy_end_day: int) -> tuple:
    """(first day, last day) of the tax return period containing `on`. A yearly return
    covers the fiscal year; a monthly one the calendar month; the others are runs of whole
    months on the grid that starts in `quarter_start`."""
    if period == "Yearly":
        return fiscal_year_bounds(on, fy_end_month, fy_end_day)
    if period == "Monthly":
        start = date(on.year, on.month, 1)
        return start, _add_months(start, 1) - timedelta(days=1)
    length = _PERIOD_MONTHS[period]
    first = MONTHS.index(quarter_start or "January") + 1
    offset = (on.month - first) % length
    start = _add_months(date(on.year, on.month, 1), -offset)
    return start, _add_months(start, length) - timedelta(days=1)


def recent_return_periods(on: date, count: int, period: str, quarter_start: str, fy_end_month: str,
                          fy_end_day: int) -> list:
    """The `count` return periods up to and including the one containing `on`, latest first."""
    periods = []
    cursor = on
    for _ in range(count):
        start, end = return_period_bounds(cursor, period, quarter_start, fy_end_month, fy_end_day)
        periods.append((start, end))
        cursor = start - timedelta(days=1)
    return periods
