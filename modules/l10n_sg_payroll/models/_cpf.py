# SPDX-License-Identifier: Apache-2.0
"""Singapore CPF, SDL and self-help group contributions — CPF Board's own rules, as data.

Sources (cpf.gov.sg, read November 2026):
  - "CPF contribution rates from 1 January 2026" and "... from 1 January 2027" (Tables 1-5);
  - "How much CPF contributions to pay" (age bands, SPR years);
  - "What is the Ordinary Wage (OW) ceiling" / "Additional Wage (AW) ceiling";
  - "Skills Development Levy"; "Contributions to Self-Help Groups".

Each rate row is (employer % for total wages $50-$500, k for the $500-$750 phase-in,
total % and employee % above $750), exactly as CPF prints them.
"""

from datetime import date

ANNUAL_CEILING = 102000.0

# Monthly Ordinary Wage ceiling, by the year it took effect.
OW_CEILINGS = ((date(2026, 1, 1), 8000.0), (date(2025, 1, 1), 7400.0), (date(2024, 1, 1), 6800.0),
               (date(2023, 9, 1), 6300.0), (date(2016, 1, 1), 6000.0))

AGE_BANDS = ("55 and below", "Above 55 to 60", "Above 60 to 65", "Above 65 to 70", "Above 70")

# Table 1 — Singapore Citizens, SPRs from the 3rd year, and 1st/2nd-year SPRs on full rates
# (F/F). Keyed by the date the rates took effect.
_FULL = {
    date(2026, 1, 1): ((17, 0.6, 37, 20), (16, 0.54, 34, 18), (12.5, 0.375, 25, 12.5), (9, 0.225, 16.5, 7.5), (7.5, 0.15, 12.5, 5)),
    date(2027, 1, 1): ((17, 0.6, 37, 20), (16.5, 0.57, 35.5, 19), (13, 0.39, 26, 13), (9, 0.225, 16.5, 7.5), (7.5, 0.15, 12.5, 5)),
}
# Tables 2-5 — 1st and 2nd-year SPRs on graduated rates: G/G (graduated employer and
# employee) and F/G (full employer, graduated employee).
_GRADUATED = {
    ("G/G", 1): {date(2026, 1, 1): ((4, 0.15, 9, 5), (4, 0.15, 9, 5), (3.5, 0.15, 8.5, 5), (3.5, 0.15, 8.5, 5), (3.5, 0.15, 8.5, 5))},
    ("G/G", 2): {date(2026, 1, 1): ((9, 0.45, 24, 15), (6, 0.375, 18.5, 12.5), (3.5, 0.225, 11, 7.5), (3.5, 0.15, 8.5, 5), (3.5, 0.15, 8.5, 5))},
    ("F/G", 1): {
        date(2026, 1, 1): ((17, 0.15, 22, 5), (16, 0.15, 21, 5), (12.5, 0.15, 17.5, 5), (9, 0.15, 14, 5), (7.5, 0.15, 12.5, 5)),
        date(2027, 1, 1): ((17, 0.15, 22, 5), (16.5, 0.15, 21.5, 5), (13, 0.15, 18, 5), (9, 0.15, 14, 5), (7.5, 0.15, 12.5, 5)),
    },
    ("F/G", 2): {
        date(2026, 1, 1): ((17, 0.45, 32, 15), (16, 0.375, 28.5, 12.5), (12.5, 0.225, 20, 7.5), (9, 0.15, 14, 5), (7.5, 0.15, 12.5, 5)),
        date(2027, 1, 1): ((17, 0.45, 32, 15), (16.5, 0.375, 29, 12.5), (13, 0.225, 20.5, 7.5), (9, 0.15, 14, 5), (7.5, 0.15, 12.5, 5)),
    },
}

# Self-help group funds: (upper bound of monthly total wages, contribution); None = no cap.
SHG_TABLES = {
    "CDAC": ((2000, 0.5), (3500, 1.0), (5000, 1.5), (7500, 2.0), (None, 3.0)),
    "ECF": ((1000, 2.0), (1500, 4.0), (2500, 6.0), (4000, 9.0), (7000, 12.0), (10000, 16.0), (None, 20.0)),
    "MBMF": ((1000, 3.0), (2000, 4.5), (3000, 6.5), (4000, 15.0), (6000, 19.5), (8000, 22.0), (10000, 24.0), (None, 26.0)),
    "SINDA": ((1000, 1.0), (1500, 3.0), (2500, 5.0), (4500, 7.0), (7500, 9.0), (10000, 12.0), (15000, 18.0), (None, 30.0)),
}


def _in_force(table, period):
    """The row set in force for `period`: the latest effective date on or before it."""
    dates = sorted(d for d in table if d <= period)
    return table[dates[-1]] if dates else table[min(table)]


def ow_ceiling(period):
    return next(ceiling for start, ceiling in OW_CEILINGS if start <= period)


def age_band(birth, period_start):
    """CPF's age band for a month: a new band applies from the first day of the month AFTER
    the 55th/60th/65th/70th birthday, i.e. by the age completed on the last day of the
    previous month."""
    last_of_previous = date.fromordinal(period_start.replace(day=1).toordinal() - 1)
    age = last_of_previous.year - birth.year - ((last_of_previous.month, last_of_previous.day) < (birth.month, birth.day))
    if age < 55:
        return 0
    if age < 60:
        return 1
    if age < 65:
        return 2
    if age < 70:
        return 3
    return 4


def _month_after_anniversary(pr_date, years):
    anniversary = pr_date.replace(year=pr_date.year + years)
    return date(anniversary.year + (anniversary.month == 12), anniversary.month % 12 + 1, 1)


def pr_year(pr_date, period_start):
    """1, 2 or 3 (3rd year onwards). Year 2 starts on the first day of the month after the
    first anniversary of SPR status, year 3 after the second."""
    if period_start >= _month_after_anniversary(pr_date, 2):
        return 3
    if period_start >= _month_after_anniversary(pr_date, 1):
        return 2
    return 1


def rates(band, period, *, pr=None, scheme="G/G"):
    """(employer % $50-$500, k, total %, employee %) for one employee and month. `pr` is the
    SPR year (None for a citizen); a 1st/2nd-year SPR's `scheme` picks the table."""
    if pr in (1, 2) and scheme != "F/F":
        return _in_force(_GRADUATED[(scheme, pr)], period)[band]
    return _in_force(_FULL, period)[band]


def round_half_up(amount):
    """To the nearest dollar, 50 cents and above rounding up (CPF's rule — not Python's
    banker's rounding, which takes $2.50 to $2)."""
    return float(int(amount + 0.5 + 1e-9))


def contribution(total_wages, subject, row):
    """(total, employee) CPF for a month, rounded as CPF requires: the total to the nearest
    dollar, the employee's share DOWN to the dollar; the employer's share is the rest.

    `total_wages` is the month's uncapped OW + AW, which picks the wage band; `subject` is
    the wages subject to CPF above $750 — OW within its ceiling plus AW within its ceiling."""
    employer_low, k, total_rate, employee_rate = row
    if total_wages <= 50:
        return 0.0, 0.0
    if total_wages <= 500:
        return round_half_up(employer_low / 100 * total_wages), 0.0
    if total_wages <= 750:
        employee = k * (total_wages - 500)
        return round_half_up(employer_low / 100 * total_wages + employee), float(int(employee + 1e-9))
    return round_half_up(total_rate / 100 * subject), float(int(employee_rate / 100 * subject + 1e-9))


def sdl(total_wages):
    """Skills Development Levy for one employee: 0.25% of the month's total wages, at least
    $2 and at most $11.25. The employer's TOTAL is rounded down to the dollar when paid."""
    if total_wages <= 0:
        return 0.0
    return round(min(max(total_wages * 0.0025, 2.0), 11.25), 2)


def shg(fund, total_wages):
    if not fund or fund not in SHG_TABLES or total_wages <= 0:
        return 0.0
    for upper, amount in SHG_TABLES[fund]:
        if upper is None or total_wages <= upper:
            return amount
    return 0.0
