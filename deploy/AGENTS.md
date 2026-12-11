# Building a Fullfinity module

You are working in a Fullfinity **deploy folder**: `docker-compose.yml` runs the Fullfinity
server, PostgreSQL and Valkey, and every folder in `modules/` here is a module the server loads.
You write modules in **Python (models) and YAML (views, menus, security, data)** — never React;
the screens are drawn from the view YAML.

The engine is closed source and ships compiled inside the container. You cannot read it, and you
do not need to: copy patterns from existing modules, and let `check` tell you what is wrong.

## Running Fullfinity commands

The `fullfinity` command exists **only inside the container** — not on this machine. Start the
stack once, then run every command through `docker compose exec`:

```bash
docker compose up -d                                          # start (or check it is running)
docker compose exec -T fullfinity fullfinity -c /app/config.yaml <command>
```

| Task | `<command>` |
|---|---|
| Scaffold a module | `new my_module --path /app/modules` |
| Every gate, for one module | `check --module my_module` |
| Record the schema baseline (after adding or changing stored fields) | `resolve --snapshot --module my_module` |
| Run the module's tests (a throwaway database, dropped afterwards) | `test --module my_module` |
| One test file, class or method | `test --module my_module -k test_name` |
| Install into a database to look at it (creates `dev` the first time and prints its sign-in) | `-db dev --init my_module --init-only` |

Files you edit in `modules/` are live in the container; nothing needs copying.

## How to work

1. **Find the nearest existing module and copy its shape.** The product's own modules are the
   best reference there is: `../modules/` (free) and `../enterprise/` if this folder came from the
   Fullfinity repository. `fleet` is a compact app; `sale_mrp` and `fleet_hr` are small modules
   that extend other apps; `*/views/configuration_inherit.yaml` shows settings.
2. Write the module.
3. **Run `check --module my_module` and fix every error.** Each error names its rule and the fix.
   A new module needs `resolve --snapshot --module my_module` once before the schema gate passes.
4. **Run `test --module my_module` and make it pass.** A run that selects no tests fails.
5. **A page you add, look at.** A test that calls your route's helpers never renders its
   template, so a page can pass every test and still answer 500. Install the module
   (`-db dev --init my_module --init-only`), then fetch the page from this machine and read it:
   `curl -s -b db=dev http://localhost:8000/my-page` (a public page picks its database by the
   `db` cookie, as a visitor's browser does; the port is the one
   `docker compose port fullfinity 8000` prints). After changing Python, restart the server first:
   `docker compose restart fullfinity`.
6. **You are not done until all of these pass.** Do not report work as finished without running them.

## Where to look

The docs are at https://developer.fullfinity.com. For each kind of work, a page there and a
shipped module to copy:

| Work | Docs | Copy from `../modules/` |
|---|---|---|
| Models, fields, calculated fields | `/models/defining-models/`, `/models/calculated-fields/` | `fleet` |
| Forms, lists, kanban | `/views/form-views/`, `/views/list-views/` | `repair`, `fleet` |
| A dashboard (an app's Overview) | `/views/dashboard-views/` | `fleet/models/fleet_overview.py` |
| Website pages and public routes | `/website/overview/` | `events/routes/events.py` |
| Interactivity on website and portal pages: `window.fullfinity` islands (Preact), with `toast`, `api`, `registry` | `/website/overview/`, `/website/cheatsheet/`, `/website/components/`, `/website/hooks-reference/` | `campaign_website/static/src/js/components.js`; the framework itself is `core/static/src/js/framework.js` |
| Customer portal pages | `/modules/portal/` | `helpdesk/views/portal.yaml` |
| Website themes | `/modules/website-themes/` | `website_crisp_theme` |
| PDF reports | `/guides/reports/` | `sales/templates/report_templates.yaml` |

On a website or portal page, never hand-roll a toast, a fetch convention or a modal: the
`window.fullfinity` framework is loaded on every page and has them.

## Changing a module that is already installed somewhere

Adding fields or models needs nothing extra. **Renaming, removing or changing the type of an
existing field** is refused by `check` until you record it, because databases already holding
the old version must be migrated when they upgrade:

```bash
# a rename (the data is carried over)
resolve --module my_module --rename MyModel.old_name=new_name
# a type change: a hook that converts the data, plus a test that proves it
resolve --module my_module --complex "MyModel.field=my_module.migrations:my_hook@tests/test_my_hook.py"
```

Write the hook in `my_module/migrations.py` as `async def my_hook(env)`; for a type change use
`retype_column` from `fullfinity.engine.migration_helpers`. Commit the `schema_changes.yaml` and
`schema_baseline.json` that `resolve` writes. A database is upgraded with
`-db <database> upgrade`. Details: https://developer.fullfinity.com/architecture/migrations/

<!-- BEGIN MODULE_RULES: a copy of MODULE_RULES.md, kept in step with it -->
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
<!-- END MODULE_RULES -->
