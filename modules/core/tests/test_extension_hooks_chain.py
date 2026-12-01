# SPDX-License-Identifier: Apache-2.0
"""An extension hook that more than one module answers must CHAIN.

`__inherit__` composes one class per model, so two modules overriding the same method
form a chain — and only the last one composed is called. An override that returns without
`super()` therefore deletes every other module's, silently, and only on the installs where
both happen to be present.

It shipped exactly that way: `sale_purchase` and `purchase_mrp` both extend
`_reserve_procured_deliveries` (a receipt releases the sale order waiting on the goods, and
the manufacturing order that bought them). `sale_purchase` did not chain, so a
sale-order-driven production run received its component and the order that ordered it still
read "On Order" — goods on the shelf, production refused, nothing raised.

The failure is silence, so it is pinned here rather than left to whoever adds the third one.
"""

import ast
import os

import fullfinity
from fullfinity.engine.testing import TestCase

# Hooks whose whole purpose is to be answered by SEVERAL modules at once. A base
# implementation is a deliberate no-op that the bridges fill in, so nothing raises when one
# forgets to chain — which is why the rule needs a test rather than a comment.
_SHARED_HOOKS = {
    "_reserve_procured_deliveries",
    "_release_mto_demand",
}

_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _is_base_declaration(fn: ast.AST) -> bool:
    """The hook's own no-op declaration — the bottom of the chain, with nothing to chain to.

    A base is recognised by its BODY, not by which module it sits in: it states the hook and
    does nothing, so it is a docstring and at most a bare `return`/`pass`. Anything that
    actually does something is an override and owes the chain a `super()` call.
    """
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    if not body:
        return True
    return all(
        isinstance(stmt, ast.Pass) or (isinstance(stmt, ast.Return) and stmt.value is None)
        for stmt in body
    )


def _calls_super(node: ast.AST, name: str) -> bool:
    """Whether this function body calls `super().<name>(...)` anywhere."""
    for inner in ast.walk(node):
        if not isinstance(inner, ast.Call):
            continue
        func = inner.func
        if not isinstance(func, ast.Attribute) or func.attr != name:
            continue
        target = func.value
        if isinstance(target, ast.Call) and isinstance(target.func, ast.Name) and target.func.id == "super":
            return True
    return False


class TestExtensionHooksChain(TestCase):

    def test_every_override_of_a_shared_hook_calls_super(self):
        root = _repo_root()
        offenders = []
        for sub in _ROOTS:
            base = os.path.join(root, sub)
            if not os.path.isdir(base):
                continue
            for dirpath, _dirnames, filenames in os.walk(base):
                if "/tests" in dirpath or "__pycache__" in dirpath:
                    continue
                for fname in filenames:
                    if not fname.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, fname)
                    try:
                        tree = ast.parse(open(path, encoding="utf-8").read())
                    except (SyntaxError, UnicodeDecodeError):
                        continue
                    for cls in ast.walk(tree):
                        if not isinstance(cls, ast.ClassDef):
                            continue
                        # Only a COMPOSED class chains; a base declaration is the bottom.
                        inherits = any(
                            isinstance(stmt, ast.Assign)
                            and any(
                                isinstance(t, ast.Name) and t.id == "__inherit__"
                                for t in stmt.targets
                            )
                            for stmt in cls.body
                        )
                        if not inherits:
                            continue
                        for fn in cls.body:
                            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
                                continue
                            if fn.name not in _SHARED_HOOKS:
                                continue
                            if _is_base_declaration(fn):
                                continue
                            if not _calls_super(fn, fn.name):
                                offenders.append(
                                    f"{os.path.relpath(path, root)}:{fn.lineno} "
                                    f"{cls.name}.{fn.name} does not call super()"
                                )

        self.assertEqual(
            offenders,
            [],
            "an override of a shared extension hook returns without chaining, so every "
            "OTHER module answering that hook is silently skipped wherever both are "
            "installed:\n  " + "\n  ".join(offenders),
        )
