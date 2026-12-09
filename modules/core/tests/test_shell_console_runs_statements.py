# SPDX-License-Identifier: Apache-2.0
"""`fullfinity-server shell` runs what is typed at it the way a Python prompt does.

Each statement runs as a function over the shell's namespace (so `await` works at the top level),
and that namespace had no `__builtins__`: every `import` failed with `KeyError: '__builtins__'`,
and every later line using the imported name failed too. Nothing drove the console, so a shell
nobody could import into shipped (fullfinity/fullfinity#332).

Run: ./fullfinity-server -c config.yaml test --module core -k shell_console
"""

import builtins
import io
from contextlib import redirect_stderr

from fullfinity.engine.shell_console import make_console, shell_namespace
from fullfinity.engine.testing import TestCase


class TestShellConsole(TestCase):
    def _console(self, flushed):
        namespace = shell_namespace({"answer": 41})
        console = make_console(namespace, lambda coro: coro.close(), lambda: flushed.append(1))
        return console, namespace

    async def test_an_import_works_and_its_name_stays_defined(self):
        flushed = []
        console, namespace = self._console(flushed)
        errors = io.StringIO()
        with redirect_stderr(errors):
            console.push("import json")
            console.push("from datetime import date")
            console.push("value = json.dumps([answer + 1, date(2031, 1, 2).isoformat()])")
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(namespace["value"], '[42, "2031-01-02"]')
        # Explicitly, not by Python's fallback: run from the CLI, a statement found no builtins at
        # all (`print` raised KeyError: '__builtins__') though a bare interpreter recovers them.
        self.assertIs(namespace["__builtins__"], builtins)
        self.assertEqual(len(flushed), 3, "each statement's writes are saved when it ends")

    async def test_an_awaited_statement_is_handed_to_the_runner(self):
        async def fetch():
            return "done"

        def run(coro):
            # The shell hands this to its own event loop; here the coroutine is simply driven.
            try:
                coro.send(None)
            except StopIteration:
                return

        namespace = shell_namespace({"fetch": fetch})
        console = make_console(namespace, run, lambda: None)
        errors = io.StringIO()
        with redirect_stderr(errors):
            console.push("result = await fetch()")
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(namespace["result"], "done")
