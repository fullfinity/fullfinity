# SPDX-License-Identifier: Apache-2.0
"""Every Postgres we run is one major version, and its data is mounted where that version keeps it.

From Postgres 18 the official image keeps its data in `/var/lib/postgresql/<major>/docker` and
declares its volume at `/var/lib/postgresql`. Mount the 16-era `/var/lib/postgresql/data` instead
and the data is no longer in the volume; mount an existing 16 volume the new way and 18 quietly
starts an empty database beside the old files. Neither says anything at the time, so the version
and the mount are pinned together here, for every compose file, cloud-init and workflow.

The exchange-rate service holds live data on 16 and moves by dump and restore
(fullfinity-core#62), not by an edit: it is listed below until it has.
"""
import os
import re

from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
VERSION = "18"
# Live databases still on 16 until their migration runs.
ON_16 = {"fx_service/docker-compose.yml"}
_IMAGE = re.compile(r"postgres:(\d+)")
_OLD_MOUNT = re.compile(r":/var/lib/postgresql/data\b")
_SKIP_DIRS = {".git", "node_modules", "static", "__pycache__", ".venv", "tests"}
_EXTENSIONS = (".yml", ".yaml", ".py", ".sh", ".hcl")


def _files():
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            if name.endswith(_EXTENSIONS) or name.startswith("Dockerfile"):
                path = os.path.join(dirpath, name)
                yield os.path.relpath(path, ROOT), path


class TestPostgresImageAndMount(TestCase):
    async def test_every_postgres_is_one_version_mounted_where_it_keeps_its_data(self):
        wrong = []
        seen = 0
        for rel, path in _files():
            try:
                text = open(path, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            versions = set(_IMAGE.findall(text))
            if not versions:
                continue
            seen += 1
            if rel in ON_16:
                continue
            if versions != {VERSION}:
                wrong.append(f"{rel}: postgres:{', postgres:'.join(sorted(versions))} (expected {VERSION})")
            if _OLD_MOUNT.search(text):
                wrong.append(f"{rel}: mounts /var/lib/postgresql/data; from 18 the volume is /var/lib/postgresql")
        self.assertGreater(seen, 5, "the scan found almost no Postgres images; is ROOT right?")
        self.assertEqual(wrong, [], "\n".join(wrong))

    async def test_the_app_image_carries_that_versions_client(self):
        """The app runs pg_dump and pg_restore against that server (the database manager's Backup
        and Restore). pg_dump refuses a server newer than itself and pg_restore cannot read a newer
        dump, so a client older than the server fails every backup, and nothing says so until one
        is pressed: Debian's `postgresql-client` (15) is what shipped."""
        with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn(f"ARG PG_CLIENT_MAJOR={VERSION}", text)
        self.assertIn("postgresql-client-${PG_CLIENT_MAJOR}", text)
        self.assertIsNone(re.search(r"postgresql-client\s*\\", text), "Debian's own client is older")
