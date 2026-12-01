# commission_payroll — why there is no loadable demo data

This is a **bridge** module (it joins the accounting commission engine with the
payroll engine); per the demo-data policy, bridges ship no demo of their own —
their behaviour flows from the apps they connect, whose demo data already exists.

What this bridge would "demo" is a runtime flow, not seedable records:

- It adds no standalone model. `PayslipCommission` / `CommissionPayroll` are
  `__inherit__` extensions of `Payslip` / `Commission` (the compute/lock hooks and
  a `payslip` link), not new tables.
- The visible effect — a `commission` input + a "Commission" pay line, and the
  commissions flipping to Paid — is produced by **computing and locking a payslip**
  for a salesperson who has Confirmed commissions in the period. That requires
  running the payroll compute, which demo data must not trigger.

The pieces it needs already come from the modules it depends on: `hr_payroll`'s
demo payslips + running contracts, and `accounting`'s commission plans (a
salesperson with a linked user, earning commissions on demo invoices). Locking
that run is the realistic demo, and it's a user action.
