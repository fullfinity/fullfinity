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
`deploy/modules/` and it loads; that folder is already wired in. Or scaffold a fresh one:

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
