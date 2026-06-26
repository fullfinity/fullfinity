# Licensing

This repository contains Fullfinity's **source-available modules**, under **two different
licenses by directory**:

| Directory | License | What it means |
|-----------|---------|---------------|
| `modules/` (and the repo by default) | **Apache-2.0** (see `LICENSE`) | Open source. Free to use, modify, self-host, and redistribute. |
| `enterprise/` | **Fullfinity Enterprise License** (see `enterprise/LICENSE`) | Source-available, **not** open source. You may read and (if licensed) extend it, but you may **not run, deploy, or distribute** it without a valid commercial license. The Fullfinity engine enforces this at runtime. |

In short: everything here is **Apache-2.0 except the `enterprise/` directory**, which is
proprietary and requires a paid license to use.

## What's NOT in this repository

The Fullfinity **core engine, ORM, and web frontend** are proprietary and distributed only as
part of the compiled Fullfinity product (the container image) — they are not published here in
any form. The modules in this repository are declarative definitions that run **on** that engine
and do nothing without it.

## Running Fullfinity

The free tier (engine + `modules/`) runs with **no license key**. Enterprise features
(`enterprise/`) require a license key, which unlocks code that already ships inside the product
image. See the documentation for how to run Fullfinity and how to obtain a license.
