# Fullfinity

**A complete business system covering CRM, sales, purchasing, inventory, accounting,
manufacturing, ecommerce, HR, projects and more, powered by a high-performance async Python engine
and ORM with a React front end. Designed to stay fast as your data grows, with upgrades that keep
your customizations. Free to self-host, with unlimited users.**

[Try the live demo](https://fullfinity.com/try?utm_source=github&utm_medium=readme) ·
[Developer docs](https://developer.fullfinity.com/?utm_source=github&utm_medium=readme) ·
[Pricing](https://fullfinity.com/pricing?utm_source=github&utm_medium=readme) ·
[Partners](https://fullfinity.com/partners?utm_source=github&utm_medium=readme)

No sales call needed: try it in your browser, or run it on your own machine in a few minutes.

## Run it yourself

You need [Docker](https://docs.docker.com/get-docker/).

```bash
git clone https://github.com/fullfinity/fullfinity.git
cd fullfinity/deploy
cp config.example.yaml config.yaml
printf 'SECRET_KEY: "%s"\nREFRESH_SECRET_KEY: "%s"\n' "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" >> config.yaml
docker compose up
```

The `printf` line adds two freshly generated signing secrets; the server refuses to start without
them. Open **http://localhost:8000** and create a database when prompted. This pulls one prebuilt
image (engine, web app and every standard module) and starts it with PostgreSQL and Valkey.
Upgrades, backups and production setup are covered in [deploy/README.md](https://github.com/fullfinity/fullfinity/blob/main/deploy/README.md).

**Security fixes and new versions:** get an email when one ships at
[fullfinity.com/self-host](https://fullfinity.com/self-host?utm_source=github&utm_medium=readme).
Nothing is sent from your server; you sign up yourself, there or in the create-database form.

## What's different about it

- **Modern stack.** Async Python, FastAPI, React and PostgreSQL.
- **Extend without patching.** Models and views extend through declared inheritance, so your
  changes survive upgrades instead of fighting them.
- **Declarative screens.** Forms and lists are YAML, rendered by a shared widget library.
- **No migration files for new fields.** Add a field and the next upgrade creates it. Renames and
  removals go through a gated, recorded step, so an upgrade never guesses.
- **Multi-company built in.** Each record belongs to one company or is shared, and references
  across companies are refused when written.
- **Works before you configure it.** Settings resolve to sensible defaults, so a fresh install
  is usable on day one.

## Built to stay fast at scale

- **Custom models are fast without hand-tuning.** Mark a field `searchable=` and it is indexed for
  you. On a 500,000-record model, finding a record by its number takes about 1.5 ms and filtering
  by customer about 1 ms, with no index written by anyone.
- **Permissions don't slow you down.** Access rules and record rules are compiled into the query
  itself. Turning them on changes list, read and write times by a few percent.
- **No query per row.** Calculated fields are computed once for the whole page, and totals and
  counts are grouped in the database, so a list costs the same few queries at 10 rows or 80.
- **Async from the request down.** One slow call doesn't hold up a worker.

| On 500,000 records | Time |
|---|---|
| Open a list page (80 rows) | ~13 ms |
| Find a record by number | ~1.5 ms |
| Filter by customer | ~1 ms |
| Search a short word | ~40 ms |
| Create 200 records | ~20 ms |
| Update 200 records | ~3 ms |

<sub>Measured on a 6-core desktop CPU (AMD Ryzen 5 5600GT), PostgreSQL on the same machine,
median of 9 samples, with access rules enforced.</sub>

## What's in this repository

The source of every Fullfinity app, so you can see exactly how each one is built and build your
own the same way.

| Directory | License | |
|---|---|---|
| `modules/` | **Apache-2.0** | The free-edition apps. Open source: use, modify, self-host, redistribute. |
| `enterprise/` | **Fullfinity Enterprise License** | Source-available: read them, and extend them from your own modules. Running them needs a subscription; redistributing them or a derivative is not permitted. |
| `deploy/` | Apache-2.0 | The Compose stack and config to run Fullfinity. |

The engine, ORM and web app underneath are **not** open source. They ship free, as the compiled
container image the quickstart pulls, and the free tier runs with no license key. Details in
[LICENSING.md](https://github.com/fullfinity/fullfinity/blob/main/LICENSING.md).

## Build on it

Modules are folders of Python models, YAML views and YAML security rules. Put yours in
`deploy/modules/` and it loads; that folder is already wired in.

Extend a core model from your own module (list the file in `models/__init__.py`). The field is
created on install, with no migration file:

```python
# my_module/models/contact_loyalty.py
from fullfinity.engine.base import *

class ContactLoyalty(Model):
    __inherit__ = "Contact"

    loyalty_tier = Selection(choices=["Bronze", "Silver", "Gold"], default="Bronze")
    member_number = Char(max_length=20, searchable=True)   # indexed and findable from every search box
```

Place it on the contact form by a stable anchor, not by position, so it survives upgrades:

```yaml
# my_module/views/contact_views.yaml
- data_type: UiView
  name: contact_form_view_loyalty
  identifier: contact_form_view_loyalty
  inherited_view: contact_form_view
  model: Contact
  arch:
    operations:
    - action: add
      target: {anchor: contact_details}
      position: inside
      value: {type: field, name: loyalty_tier}
```

Scaffold a fresh module to start from:

```bash
docker compose exec fullfinity fullfinity -c /app/config.yaml new my_module --path /app/modules
```

Type stubs for editor autocomplete are in `deploy/typings/`, and
[deploy/README.md](https://github.com/fullfinity/fullfinity/blob/main/deploy/README.md#build-a-module) covers installing and testing a module. The
[developer docs](https://developer.fullfinity.com/?utm_source=github&utm_medium=readme) cover
models, views, security, migrations and module packaging, and the apps in `modules/` are working
examples of every pattern.

Building Fullfinity solutions for clients? See the
[partner program](https://fullfinity.com/partners?utm_source=github&utm_medium=readme).

## Issues and contributions

This repository is a **read-only mirror**, synced from our development repository on each
release, so pull requests can't be merged here. Please open an **Issue** instead: if we take a
change, we make it upstream and thank you in that release's notes. See [CONTRIBUTING.md](https://github.com/fullfinity/fullfinity/blob/main/CONTRIBUTING.md).

Use the bug report template (Version / Module / Steps / Expected / Actual). There's no SLA;
issues are prioritized by severity, reproducibility and importance. GitHub is for community bug
reports, not primary support.
