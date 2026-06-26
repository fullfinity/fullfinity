# Fullfinity — Modules

Fullfinity is an open-core business platform (ERP/CRM and more). This repository holds
Fullfinity's **source-available modules** — a public window into the product's module layer for
transparency, community bug reports, and credibility.

> This is a **read-only mirror**. Development happens in a private monorepo and is synced here
> on each release. See [CONTRIBUTING](CONTRIBUTING.md) — please file Issues, not pull requests.

## What's here

- `modules/` — community (free-tier) modules — **Apache-2.0**, free to use
- `enterprise/` — enterprise modules — **source-available** under the Fullfinity Enterprise
  License (you may read/extend, but a paid license is required to **run** them)

See [LICENSING.md](LICENSING.md) for the full per-directory license breakdown.

## What's not here

The Fullfinity **core engine, ORM, and web frontend** are proprietary and ship only as part of
the compiled Fullfinity product (the container image) — never published here. Every module in
this repository is a declarative definition that runs **on** that engine and does nothing
without it.

## Running Fullfinity

You run Fullfinity by pulling **one container image** — it contains everything (engine, all
modules, frontend). The free tier runs with no license key; enterprise features unlock with a
license. See the documentation site for the quickstart.

## Reporting issues

Use **Issues** with the bug report template (Version / Module / Steps / Expected / Actual).
No SLA; prioritized by severity, reproducibility, and importance. GitHub is for community bug
reports, not primary support.
