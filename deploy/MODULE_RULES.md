## Rules whose violation does not raise an error

Reference docs: https://developer.fullfinity.com — the rules below are the ones most often missed.

- **Models** load only if `models/__init__.py` imports the file (`from . import my_model`).
- **Selection values are the readable label**: `["Draft", "On Loan"]`, never `["draft", "on_loan"]`.
- **A model with a workflow `state`/`status` declares `_controlled_edits`** — what each final state
  freezes. Do not lock records by overriding `update()`: the form would still look editable.
- **Calculated fields receive the whole page of records as `self`.** Never query inside
  `for record in self:` — use `aggregate=Count(...)` / `Sum(...)` on the field, or one grouped query.
- **Company:** a record with no company is shared by every company — right for reference data,
  so never give a shared list a company default. A *document* (an order, a certificate)
  belongs to the company that raised it:
  `company = ManyToOne("Company", ..., default=lambda self: get_user_company(self))`.
  A child owned by its parent (`on_delete="CASCADE"`, e.g. a line) needs no company of its
  own: it belongs to its parent's company; if it stores one, it takes the parent's
  (`related_field="order__company"`), never a user default.
- **Relational defaults and writes use commands**: `[["create", {...}]]`, `[["link", [ids]]]`.
- **User-facing text** is plain English (it is the translation key); a count uses
  `t_plural("{count} tool", "{count} tools", count=n)`, never "tool(s)".
- **Never `getattr`/`hasattr`** on records, and never touch underscore attributes (`_data`, …).
- **Never keep state in a `{}`/`[]` declared on a model class** (`_seen = {}` … `self._seen[k] = v`):
  every database the server holds shares it. (Assigning `cls.x = …` at runtime raises for the
  same reason.) Keep per-database state in the database, in `env.valstore("<module>")`, or on
  the record.
- **Tests** subclass `fullfinity.engine.testing.TestCase` and prepare data in `async def setUp(self)`.
- **Forms** set fields side by side in `span: 6` columns, never in one tall column. Whether a
  form also gets a `propertiesPanel` (the record's details in a side rail) depends on how it is
  used: it suits a document someone works through, where the lines or the body are the work and
  the customer, dates and owner are context beside them (the shipped repair order,
  `repair/views/repair_order_views.yaml`). A short record, or one read top to bottom, keeps the
  plain two-column layout.
- **Views** use only real node types (`row`, `column`, `field`, `actionButton`, `statusbar`,
  `tabs`, `tab`, …); an unknown one renders nothing, which is why `check` rejects it.
