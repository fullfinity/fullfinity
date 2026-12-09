# SPDX-License-Identifier: Apache-2.0
"""Shipped code asks `is_function`, never `inspect.isfunction`/`FunctionType`, whether something is
a function.

The release image compiles the engine, and there a function defined in an engine module (the
wrapper `@Model.calculate` puts around a method) is a compiled function, which `isfunction`
rejects. Every place that asked it answered differently for customers than in the tests, which
run from source — calculated fields stopped recalculating on forms, and a private calculation
called on a set ran on its first record only (fullfinity/fullfinity#334). Nothing raised. Module
code is scanned too: it is not compiled, but what it inspects often is (the API docs listed a
model's methods by asking `isfunction` of members the engine defines).

Run: ./fullfinity-server -c config.yaml test --module core -k engine_function_checks
"""

import os
import re

from fullfinity.engine import columnar
from fullfinity.engine.functions import is_function
from fullfinity.engine.testing import TestCase

ENGINE = os.path.dirname(os.path.abspath(columnar.__file__))
PACKAGE = os.path.dirname(ENGINE)
# `custom/` sits beside the package in a checkout; an install without it scans the package alone.
SCANNED = [PACKAGE] + [p for p in [os.path.join(os.path.dirname(PACKAGE), "custom")] if os.path.isdir(p)]
RAW_CHECK = re.compile(r"\bisfunction\b|isinstance\([^)]*\bFunctionType\b")


def _compiled_like():
    """An object of the type Cython gives a compiled function, as the release image has them."""
    compiled = type("cython_function_or_method", (), {"__call__": lambda self, *a: None})
    return compiled()


class TestEngineFunctionChecks(TestCase):
    async def test_a_compiled_function_counts_as_a_function(self):
        self.assertTrue(is_function(_compiled_like()))
        self.assertEqual(columnar._attribute_kind(_compiled_like()), columnar._ATTR_FUNCTION)

    async def test_plain_functions_count_and_other_callables_do_not(self):
        def plain(self):
            return None

        class Holder:
            def method(self):
                return None

        self.assertTrue(is_function(plain))
        self.assertFalse(is_function(Holder().method))
        self.assertFalse(is_function(len))
        self.assertFalse(is_function(staticmethod(plain)))
        self.assertFalse(is_function(Holder))

    async def test_no_shipped_code_asks_isfunction_or_function_type(self):
        offenders = []
        for root, dirs, files in (step for top in SCANNED for step in os.walk(top)):
            dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__", "node_modules", "static")]
            for name in files:
                path = os.path.join(root, name)
                if not name.endswith(".py") or path.endswith(os.path.join("engine", "functions.py")):
                    continue
                with open(path, encoding="utf-8") as fh:
                    for number, line in enumerate(fh, 1):
                        code = line.split("#", 1)[0]
                        if RAW_CHECK.search(code):
                            offenders.append(f"{os.path.relpath(path, os.path.dirname(PACKAGE))}:{number}: {line.strip()}")
        self.assertEqual(
            offenders,
            [],
            "Ask fullfinity.engine.functions.is_function instead — in the compiled engine "
            "`isfunction`/`FunctionType` reject the engine's own wrappers:\n" + "\n".join(offenders),
        )
