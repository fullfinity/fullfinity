# Fullfinity module workspace

Build Fullfinity modules in your normal VS Code — autocomplete included, nothing to install on
your machine. The engine runs (closed) in a container; you edit modules on your host.

## Start

1. **Open this folder in VS Code.** Autocomplete and type-checking for the Fullfinity API work
   immediately — the type stubs are in `typings/`, no setup.
2. **Start the runtime:**
   ```bash
   docker compose up
   ```
   This runs the Fullfinity engine + Postgres + Valkey. Open **http://localhost:8000** and create a
   database when prompted.

## Build a module

Put a module under `custom_modules/` — **bring your own** (copy/clone an existing module folder in)
or **scaffold a fresh one**. Use the CLI inside the running container:

```bash
docker compose exec fullfinity fullfinity new my_module            # (optional) scaffold a skeleton
docker compose exec fullfinity fullfinity -db dev --init my_module # create the db + install
docker compose exec fullfinity fullfinity -db dev test --module my_module   # run its tests
```

Edit your module under `custom_modules/` in VS Code. The server runs with `--reload`, so your
Python edits are picked up automatically — no manual restart.

## What's where

- `custom_modules/` — your modules (mounted live into the engine; this is what you ship to clients).
- `typings/` — type stubs so your editor knows the Fullfinity API. Don't edit.
- `AGENTS.md` — points AI assistants to the developer docs.

Reference: **https://developer.fullfinity.com**. Read existing modules as examples.
