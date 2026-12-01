# hr_payroll_accounting — why there is no loadable demo data

This bridge module's only configuration surface is five company-scoped settings on
`Configuration` (see `models/configuration_hr_payroll.py`):

- `payroll_journal`            → Journal
- `salary_expense_account`     → Account
- `net_pay_payable_account`    → Account
- `deduction_payable_account`  → Account
- `contribution_payable_account` → Account

These are **not seedable as demo data**, by design of the storage layer:

- `Configuration` is a `_transient` model — it has no table; its company-scoped fields
  are persisted into `CompanyConfig` (a key/value store) on `action_save`.
- `CompanyConfig.value` is a JSON **Text** column. A ManyToOne config value is stored as
  the target record's **runtime integer id** (e.g. `42`), serialized with `json.dumps`.
- The demo/data loader resolves `identifier` strings only on **relational fields**, never
  inside a plain Text/JSON value. So a `CompanyConfig` demo row would have to hardcode a
  non-deterministic account id, which would point at the wrong account (or nothing) on any
  real database. No reference syntax exists for embedding an identifier in a JSON value.

There is no other standalone record this module adds: `PayslipAccounting` /
`PayslipRunAccounting` are `__inherit__` extensions of `Payslip` / `PayslipRun`
(they add a `journal_entry` link + the `action_post_to_gl` method), not new models, and
seeding posted payroll GL entries would require running the posting flow (which checks
salary-structure verification and writes balanced journal entries) — not something demo
data should trigger.

Net: the realistic demo for this bridge is a user action (open Settings → Payroll, pick
the journal + accounts, lock a run, "Post to GL"). The accounts it would reference DO
exist on a demo DB — e.g. `accounts_payable` (net pay / deductions / contributions
payable can each map to it or to dedicated accounts) and a salary-expense account such as
`demo_account_expense` (General Expenses) from `invoicing/demo/demo_accounts.yaml`, posted
through `misc_journal`. If a future loader gains identifier-resolution inside config
values, seed those five mappings here.
