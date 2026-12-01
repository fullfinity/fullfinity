# SPDX-License-Identifier: Apache-2.0
"""India payroll rules, from the official texts (read November 2026).

- Income-tax Act, 2025 (governs salary paid from 1 April 2026; salary TDS is section 392):
  new-regime slabs s. 202(1), standard deduction s. 19(1) Table Sl. 2, rebate s. 156 with
  marginal relief; surcharge and 4% cess per the Finance Act 2026. Old-regime slabs by age.
- Code on Social Security, 2020 (in force 21 November 2025): EPF 12%, EPS 8.33%, EDLI 0.5%,
  admin 0.5% on PF wages within the wage ceiling — Rs 15,000, Rs 25,000 from 17 September
  2026 (S.O. 5109(E)); "wages" per s. 2(88), with its 50% rule. ESI 0.75% / 3.25%, each
  rounded to the next higher rupee (Social Security (Central) Rules 2026, r. 19), for wages up
  to Rs 21,000 a month (ESIC).
- Professional tax where the state's own schedule was read: Maharashtra, Karnataka, West
  Bengal (new slabs from 1 October 2026).
"""

import math
from datetime import date

# --- Income tax ---------------------------------------------------------------------------

NEW_REGIME = ((400000, 0), (800000, 5), (1200000, 10), (1600000, 15), (2000000, 20), (2400000, 25), (None, 30))
OLD_REGIME = {
    "below 60": ((250000, 0), (500000, 5), (1000000, 20), (None, 30)),
    "60 to 80": ((300000, 0), (500000, 5), (1000000, 20), (None, 30)),
    "80 and over": ((500000, 0), (1000000, 20), (None, 30)),
}
SURCHARGE = ((5000000, 10), (10000000, 15), (20000000, 25), (50000000, 37))   # (above, rate)


def _slab_tax(income, slabs):
    tax, lower = 0.0, 0.0
    for upper, rate in slabs:
        top = income if upper is None else min(income, upper)
        if top > lower:
            tax += (top - lower) * rate / 100
        if upper is None or income <= upper:
            break
        lower = upper
    return tax


def _surcharge(income, tax, slabs, new_regime):
    """Surcharge with marginal relief: tax plus surcharge never exceeds the tax at the
    threshold plus the income above it. The new regime stops at 25%."""
    rate, threshold = 0, None
    for above, r in SURCHARGE:
        if income > above:
            rate, threshold = (25 if new_regime and r == 37 else r), above
    if not rate:
        return 0.0
    surcharge = tax * rate / 100
    lower_rate = 0
    for above, r in SURCHARGE:
        if above < threshold:
            lower_rate = 25 if new_regime and r == 37 else r
    at_threshold = _slab_tax(threshold, slabs)
    at_threshold += at_threshold * lower_rate / 100
    return max(0.0, min(surcharge, at_threshold + (income - threshold) - tax))


def annual_tax(income, *, new_regime=True, age_group="below 60"):
    """Tax for a year's taxable income, cess included, before any TDS already deducted."""
    income = max(0.0, income)
    slabs = NEW_REGIME if new_regime else OLD_REGIME[age_group]
    tax = _slab_tax(income, slabs)
    if new_regime:
        if income <= 1200000:
            tax -= min(tax, 60000)
        else:
            tax -= max(0.0, tax - (income - 1200000))          # s. 156(2)(b) marginal relief
    elif income <= 500000:
        tax -= min(tax, 12500)
    tax += _surcharge(income, tax, slabs, new_regime)
    return round_half_up(tax * 1.04)


def standard_deduction(new_regime):
    return 75000.0 if new_regime else 50000.0


def age_group(birth, tax_year_start):
    """The old regime's age group, by age at any time in the tax year (its end)."""
    end = date(tax_year_start.year + 1, 3, 31)
    age = end.year - birth.year - ((end.month, end.day) < (birth.month, birth.day))
    return "80 and over" if age >= 80 else "60 to 80" if age >= 60 else "below 60"


def tax_year_start(day):
    return date(day.year if day.month >= 4 else day.year - 1, 4, 1)


# --- EPF / ESI ----------------------------------------------------------------------------

CEILING_CHANGE = date(2026, 9, 17)


def pf_ceiling(d_from, d_to):
    """The EPF wage ceiling for a pay period: Rs 25,000 from 17 September 2026, Rs 15,000
    before — a period spanning the change takes each in proportion to its days (EPFO's
    September 2026 illustration)."""
    if d_to < CEILING_CHANGE:
        return 15000.0
    if d_from >= CEILING_CHANGE:
        return 25000.0
    days = (d_to - d_from).days + 1
    before = (CEILING_CHANGE - d_from).days
    return round(15000.0 * before / days + 25000.0 * (days - before) / days, 2)


def pf_wages(statutory, excluded):
    """Code on Social Security s. 2(88): basic + DA + retaining allowance, plus whatever
    the excluded pay (HRA, conveyance, other allowances) exceeds half of all remuneration by."""
    total = statutory + excluded
    return statutory + max(0.0, excluded - total / 2)


def round_half_up(amount):
    return float(math.floor(amount + 0.5 + 1e-9))


def pf(wages, ceiling, *, eps_member=True, full_wages=False):
    """{employee, eps, employer, edli, admin, epf_wages, eps_wages, edli_wages} in whole rupees
    (the ECR takes no decimals): employee 12%; EPS 8.33% within the ceiling for a member;
    the employer's EPF the rest of its 12%; EDLI and admin 0.5% within the ceiling."""
    capped = min(wages, ceiling)
    epf_wages = wages if full_wages else capped
    employee = round_half_up(epf_wages * 0.12)
    eps = round_half_up(capped * 0.0833) if eps_member else 0.0
    return {"employee": employee, "eps": eps, "employer": employee - eps,
            "edli": round_half_up(capped * 0.005), "admin": round_half_up(epf_wages * 0.005),
            "epf_wages": round(epf_wages), "eps_wages": round(capped) if eps_member else 0,
            "edli_wages": round(capped)}


ESI_LIMIT = 21000.0


def esi(wages, coverage_wages, days_in_month):
    """(employee, employer): 0.75% and 3.25%, each rounded to the next higher rupee, when the
    monthly wages are within Rs 21,000; an employee on a daily average up to Rs 176 pays none."""
    if coverage_wages > ESI_LIMIT or wages <= 0:
        return 0.0, 0.0
    employee = 0.0 if wages / days_in_month <= 176 else float(math.ceil(wages * 0.0075 - 1e-9))
    return employee, float(math.ceil(wages * 0.0325 - 1e-9))


# --- Professional tax ---------------------------------------------------------------------

def professional_tax(state_code, monthly_salary, period, *, woman=False):
    """The month's professional tax, or None where we hold no schedule for the state."""
    february = period.month == 2
    if state_code == "IN-MH":
        if woman:
            return 0.0 if monthly_salary <= 25000 else (300.0 if february else 200.0)
        if monthly_salary <= 7500:
            return 0.0
        if monthly_salary <= 10000:
            return 175.0
        return 300.0 if february else 200.0
    if state_code == "IN-KA":
        return 0.0 if monthly_salary < 25000 else (300.0 if february else 200.0)
    if state_code == "IN-WB":
        if period >= date(2026, 10, 1):
            bands = ((20000, 0.0), (30000, 100.0), (50000, 140.0), (100000, 170.0), (None, 208.0))
        else:
            bands = ((10000, 0.0), (15000, 110.0), (25000, 130.0), (40000, 150.0), (None, 200.0))
        for upper, amount in bands:
            if upper is None or monthly_salary <= upper:
                return amount
    return None
