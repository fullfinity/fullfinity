# SPDX-License-Identifier: Apache-2.0
"""Guard: a test must not run DDL through `conn.execute` — use `self.execute_ddl(...)`.

asyncpg caches a prepared plan per connection, and the whole suite shares one connection
inside one transaction. So when a migration-fixture test re-creates an old schema
(`ALTER TABLE ... ADD COLUMN`), runs the hook, and drops the column again, BOTH the add
and the drop move the table's shape — and any plan prepared while the extra column
existed is stale the moment it is dropped. The next test that issues the same statement
text dies with `InvalidCachedStatementError`, and because the suite runs inside a
transaction asyncpg cannot re-prepare and retry, so it is fatal rather than recoverable.

What makes this worth a gate is where the failure lands: not in the test that did the
DDL — that one passes — but in an unrelated test, in another file, that merely creates a
record of the affected model. It shipped exactly that way: a fixture in the inventory
suite added and dropped a `transfer_type` column, and the error surfaced in a route test
that had nothing to do with migrations and passed in isolation.

`TestCase.execute_ddl` runs the statement through the ORM's own DDL path, which drops the
cached plans. `test_ddl_invalidates_statement_cache` is exempt: raw DDL is its subject.
"""

import ast
import glob
import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

DDL = re.compile(
    r"\b(ALTER\s+TABLE|CREATE\s+TABLE|DROP\s+TABLE|CREATE\s+INDEX|DROP\s+INDEX"
    r"|ALTER\s+TYPE|CREATE\s+TYPE|DROP\s+TYPE)\b",
    re.I,
)

# Raw DDL is the SUBJECT of this test, not a mistake in it.
EXEMPT = {"test_ddl_invalidates_statement_cache.py"}


def _static_text(node):
    """The static text of a str / f-string / implicit concat — '' for anything else.

    Only the literal parts matter: a DDL keyword is always literal, never interpolated.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static_text(node.left) + _static_text(node.right)
    return ""


class TestNoRawDdlInTests(TestCase):
    async def test_tests_do_not_run_ddl_on_the_raw_connection(self):
        offenders = []
        files = glob.glob(os.path.join(REPO_ROOT, "fullfinity/**/tests/*.py"), recursive=True)
        for path in files:
            if os.path.basename(path) in EXEMPT:
                continue
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except Exception:
                continue
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                if node.func.attr != "execute":
                    continue
                # Receiver ends in `.conn` — conn, env.conn, self.env.conn
                recv = node.func.value
                name = recv.attr if isinstance(recv, ast.Attribute) else getattr(recv, "id", None)
                if name != "conn":
                    continue
                if not node.args or not DDL.search(_static_text(node.args[0])):
                    continue
                rel = os.path.relpath(path, REPO_ROOT)
                offenders.append(f"{rel}:{node.lineno}")

        self.assertEqual(
            offenders,
            [],
            "These tests run DDL on the raw connection, which leaves stale prepared-statement "
            "plans behind and fails an unrelated test later. Use `await self.execute_ddl(...)`:\n  "
            + "\n  ".join(offenders),
        )
