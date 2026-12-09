# Run Fullfinity

Everything you need to run Fullfinity — in development and in production. The engine, all standard
modules, and the web app ship as one prebuilt container image; this folder is the Compose stack,
configuration, and a place for your own modules.

## Start

1. **Create your config** (first time only) — the copy, plus two freshly generated signing
   secrets. The server refuses to start without them:
   ```bash
   cp config.example.yaml config.yaml
   printf 'SECRET_KEY: "%s"\nREFRESH_SECRET_KEY: "%s"\n' "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" >> config.yaml
   ```
   Keep a copy of both values: `SECRET_KEY` also encrypts stored credentials, so a database
   restored under a different key cannot read them.
2. **Start it:**
   ```bash
   docker compose up
   ```
   This pulls the Fullfinity image and starts it with Postgres + Valkey. Open
   **http://localhost:8000** and create a database when prompted.

**Security fixes and new versions:** get an email when one ships — tick the box in the
create-database form, or sign up at [fullfinity.com/self-host](https://fullfinity.com/self-host).
Your server never contacts us; the address goes only if you send it.

Your `config.yaml` and `modules/` are mounted into the container, so edits persist and survive
upgrades. They're git-ignored, so `git pull`ing a new release never conflicts with your changes.

### Persistent data (don't skip)

Two things must outlive any single container, and both are handled by named volumes in
`docker-compose.yml`:

- **`pgdata`** — the Postgres databases.
- **`filestore`** — uploaded files and images (`FILESTORE_PATH`, `/app/filestore`).

The container's own filesystem is thrown away on every redeploy (`docker compose pull` + `up`,
or any container recreation). **Without the `filestore` volume, uploaded files disappear on the
next redeploy while their database rows survive — so the app returns 404 when serving them.** The
shipped compose file already declares it; keep it. Swap it for a bind mount
(`./filestore:/app/filestore`) if you'd rather see the files on the host, and include both volumes
in your backups.

## Upgrading

An upgrade is **two steps: swap the image, then migrate the database.** Nothing migrates on boot —
new code runs against the old schema until you migrate, and view/menu changes stay inert until then
too. Your `config.yaml` and `modules/` are untouched throughout.

**Pin the release you run.** The compose file reads its image tag from `FULLFINITY_VERSION`, so put
your version in a `.env` file next to `docker-compose.yml` (it's git-ignored):

```bash
FULLFINITY_VERSION=1.0.0
```

Unset, you track `:latest`. Fine while developing — but pin in production, or an unattended
`docker compose pull` can carry you across a **major** version, which is where breaking changes and
destructive migrations live. Every release publishes both `:X.Y.Z` and `:latest`.

**Then upgrade:**

```bash
# 1. Back up BOTH the database and the filestore (nothing does this for you, and a
#    database restored without its matching filestore serves 404s for every attachment).
docker compose exec -T db pg_dump -U fullfinity mycompany > backup.sql
docker run --rm -v "$(basename "$PWD")_filestore:/f" -v "$PWD:/out" alpine tar czf /out/filestore.tgz -C /f .

# 2. Running your own modules? See what the new release breaks in them first (read-only,
#    exits non-zero on any unresolved reference).
docker compose run --rm fullfinity fullfinity -c /app/config.yaml preview --db mycompany

# 3. Swap the image and migrate. Stopping the app first is what keeps new code from
#    serving an unmigrated schema.
docker compose pull
docker compose stop fullfinity
docker compose run --rm fullfinity fullfinity -c /app/config.yaml -db mycompany upgrade
docker compose up -d
```

`upgrade` (alias for `-u all`) runs the additive schema sync and replays the schema-change ledger in
**one atomic transaction** — it rolls back wholesale on failure and is safe to re-run. Running more
than one database? Use `--all-databases` in place of `-db mycompany`.

## Build a module

Put a module folder under `modules/` — **bring your own** (copy/clone an existing module folder in)
or **scaffold a fresh one** with the CLI inside the running container:

```bash
docker compose exec fullfinity fullfinity -c /app/config.yaml new my_module --path /app/modules   # scaffold a skeleton in ./modules
docker compose exec fullfinity fullfinity -c /app/config.yaml -db dev --init my_module --init-only  # create the db + install
docker compose exec fullfinity fullfinity -c /app/config.yaml test --module my_module  # run its tests
```

Open this folder in VS Code for autocomplete — type stubs for the Fullfinity API are in `typings/`,
nothing to install. The server runs with `--reload`, so Python edits are picked up automatically.

### How modules get loaded

`modules/` is mounted to `/app/modules`, and `config.yaml` lists `/app/modules` under `MODULE_PATHS` —
that's the only reason your modules are found. There is **no magic folder**; a path is scanned only
if it's in `MODULE_PATHS`. To load module folders from **other** locations on disk, mount each at its
own `/app/modules/<name>` in `docker-compose.yml` and add a matching line to `MODULE_PATHS`.

## Going to production

The same stack runs in production — just harden the config:

- Set real `DB_USERNAME`/`DB_PASSWORD`. Keep the generated `SECRET_KEY`/`REFRESH_SECRET_KEY` (the
  server refuses to start with either missing or left at a placeholder).
- Raise `WORKERS` to suit your host and **remove `--reload`** from the `command` in `docker-compose.yml`.
- Put a TLS-terminating reverse proxy in front of port 8000.
- **Pin `FULLFINITY_VERSION`** in `.env` so a `docker compose pull` can't move you to a new major
  release unattended (see [Upgrading](#upgrading)).

## What's where

- `config.example.yaml` — the reference config; copy it to `config.yaml` (yours, git-ignored).
- `modules/` — your module folders (mounted live; git-ignored except `.gitkeep`).
- `typings/` — editor type stubs for the Fullfinity API. Don't edit.
- `AGENTS.md` (and `CLAUDE.md`, which loads it) — how an AI assistant builds and checks a module here.

Reference: **https://developer.fullfinity.com**. Read existing modules as examples.
