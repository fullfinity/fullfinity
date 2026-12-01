# SPDX-License-Identifier: Apache-2.0
"""Guard: a module file never uses a name nothing binds.

`from fullfinity.engine.base import *` is what makes this worth pinning. A name that
isn't in that surface looks like it came from there, and nothing complains until the
line actually runs — so a helper used without importing it (`round_float`, `re`) ships
as a latent NameError on whatever path happens to reach it.

What the reader then sees is rarely the truth. Python's traceback machinery tries to
suggest a spelling for an unknown name by calling `hasattr()` on the frame's objects;
on a recordset that trips the singleton guard, and the reported error becomes
"Read 'round_float' on a SaleOrderLine set holding 2 records" — pointing at recordsets,
which have nothing to do with the mistake. Both real cases (a missing `round_float`
import here, a missing `import re` in the Builder's report routes) were found this way
rather than by reading the error.

Source-scanned rather than import-scanned so it covers every module on disk, not just
the ones installed in this run — the same shape as the clone-allowlist and quantity-unit
guards.
"""

import ast
import builtins
import pathlib
import re

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Names a file may use without binding them itself, beyond what it imports.
_BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "self", "cls"}

# Nothing is exempt today. A new entry needs a reason a name is bound by something this
# scan cannot see — not "the test is inconvenient".
ALLOWED_UNRESOLVED: set[tuple[str, str]] = set()


def _base_star_names() -> set[str]:
    """What `from fullfinity.engine.base import *` actually brings in."""
    source = pathlib.Path("fullfinity/engine/base.py").read_text()
    match = re.search(r"__all__\s*=\s*\[(.*?)\]", source, re.S)
    return set(re.findall(r"[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']", match.group(1))) if match else set()


class _Scan(ast.NodeVisitor):
    """Every name a file binds, and every name it reads."""

    def __init__(self):
        self.bound: set[str] = set()
        self.used: set[str] = set()
        self.star = False

    def _bind_args(self, args):
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            self.bound.add(arg.arg)
        if args.vararg:
            self.bound.add(args.vararg.arg)
        if args.kwarg:
            self.bound.add(args.kwarg.arg)

    def visit_Import(self, node):
        for alias in node.names:
            self.bound.add((alias.asname or alias.name).split(".")[0])

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name == "*":
                self.star = True
            else:
                self.bound.add(alias.asname or alias.name)

    def visit_FunctionDef(self, node):
        self.bound.add(node.name)
        self._bind_args(node.args)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        self._bind_args(node.args)
        self.generic_visit(node)

    def visit_ClassDef(self, node):
        self.bound.add(node.name)
        self.generic_visit(node)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.bound.add(node.name)
        self.generic_visit(node)

    def visit_Global(self, node):
        self.bound.update(node.names)

    def visit_Nonlocal(self, node):
        self.bound.update(node.names)

    def visit_Name(self, node):
        target = self.bound if isinstance(node.ctx, (ast.Store, ast.Del)) else self.used
        target.add(node.id)


class UndefinedNamesTest(TestCase):
    async def test_no_module_file_uses_an_unbound_name(self):
        base_names = _base_star_names()
        self.assertIn("get_model", base_names, "could not read engine.base's __all__")

        findings = []
        for root in SCAN_ROOTS:
            root_path = pathlib.Path(root)
            if not root_path.is_dir():
                continue
            for path in root_path.rglob("*.py"):
                try:
                    tree = ast.parse(path.read_text())
                except SyntaxError:
                    continue
                scan = _Scan()
                scan.visit(tree)
                known = scan.bound | _BUILTINS | (base_names if scan.star else set())
                for name in sorted(scan.used - known):
                    if name.startswith("__") or (str(path), name) in ALLOWED_UNRESOLVED:
                        continue
                    findings.append(f"{path}: '{name}' is used but nothing binds it")

        self.assertEqual(
            findings,
            [],
            "Names used with nothing binding them — a NameError waiting for the line to run:\n  "
            + "\n  ".join(findings),
        )
