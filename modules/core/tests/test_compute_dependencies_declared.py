# SPDX-License-Identifier: Apache-2.0
"""A stored computed field must DECLARE every field of its own model that it reads.

This became load-bearing when flush() stopped running the compute cascade on every write.
It used to re-run every compute on the model regardless of what changed, so a compute that
read a field it never declared still got fixed up by unrelated writes — the declaration was
decorative. Now a stored computed field recomputes only when a DECLARED dependency is
written, so an undeclared input goes stale until something else happens to touch the record.

That is not a theoretical failure. When this check was first written it found 30 of them,
including ``FinancialDocumentLine.compute_subtotal`` — which multiplies by ``discount``
while declaring only ``quantity``, ``unit_price`` and ``taxes``. Editing an invoice line's
discount would have silently left its subtotal at the old figure.

Detection is AST-only (no database, no import), and deliberately conservative: it looks at
attributes read off the loop variable of ``for <record> in self:`` — the canonical compute
shape — plus anything named in ``fetch_related``/``prefetch_related``. Reads on any other
variable belong to a different model and are ignored, which is what keeps this from crying
wolf on ``line.subtotal`` inside a parent's rollup.

If this fails: add the named field to the ``@Model.calculate(...)`` decorator. It is almost
never right to silence it — the field is being read, so it is an input.

``id`` is ignored as an input, with one exception: a compute that BUILDS its value from the id
(``f"QC-{record.id:05}"``). A row has no id until its INSERT, and the engine computes a stored
field before the INSERT unless ``id`` is declared — so such a value was always the fresh-row
placeholder. Every quality check and alert was named "New" that way.

Run: ./fullfinity-server -c config.yaml test --module core -k ComputeDependenciesDeclared
"""

import ast
import os

from fullfinity.engine.testing import TestCase

def _find_repo_root(start):
    """Walk up to the directory that holds `fullfinity/modules` — counting `..` levels by
    hand is how this silently scanned nothing on the first attempt."""
    path = start
    while True:
        if os.path.isdir(os.path.join(path, "fullfinity", "modules")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            raise RuntimeError("repository root not found above " + start)
        path = parent


_REPO_ROOT = _find_repo_root(os.path.dirname(os.path.abspath(__file__)))
_ROOTS = [
    os.path.join(_REPO_ROOT, "fullfinity", "modules"),
    os.path.join(_REPO_ROOT, "fullfinity", "enterprise"),
    os.path.join(_REPO_ROOT, "custom"),
]

_FIELD_TYPES = {
    "Char", "Text", "Integer", "Float", "Boolean", "Date", "DateTime", "Selection",
    "Monetary", "ManyToOne", "OneToOne", "OneToMany", "ManyToMany", "Json", "Binary",
    "File", "Image", "Html", "Decimal", "Time", "Duration",
}
# Framework-managed attributes — never a meaningful "missing dependency".
_IGNORE = {
    "id", "env", "_ctx", "display_name", "created_date", "updated_date",
    "created_by", "updated_by", "identifier",
}


def _kwarg(call, name):
    for k in call.keywords:
        if k.arg == name:
            return k.value
    return None


def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _ComputeVisitor(ast.NodeVisitor):
    """Attributes read off the recordset loop variable, plus fetch_related targets."""

    def __init__(self):
        self.loop_vars, self.reads, self.assigned, self.related = set(), set(), set(), set()
        self.builds_from_id = False

    def visit_For(self, node):
        it = node.iter
        over_self = (isinstance(it, ast.Name) and it.id == "self") or (
            isinstance(it, ast.Attribute)
            and isinstance(it.value, ast.Name)
            and it.value.id == "self"
        )
        if over_self and isinstance(node.target, ast.Name):
            self.loop_vars.add(node.target.id)
        self.generic_visit(node)

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                if target.value.id in self.loop_vars or target.value.id == "self":
                    self.assigned.add(target.attr)
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if (
            isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name)
            and (node.value.id in self.loop_vars or node.value.id == "self")
        ):
            self.reads.add(node.attr)
        self.generic_visit(node)

    def visit_JoinedStr(self, node):
        # An f-string interpolating the record's own id: the value is built from the id.
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Attribute)
                and sub.attr == "id"
                and isinstance(sub.value, ast.Name)
                and (sub.value.id in self.loop_vars or sub.value.id == "self")
            ):
                self.builds_from_id = True
        self.generic_visit(node)

    def visit_Call(self, node):
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr in ("fetch_related", "prefetch_related"):
            for arg in node.args:
                name = _const_str(arg)
                if name:
                    self.related.add(name)
        self.generic_visit(node)


def _audit_class(cls, rel_path, findings):
    field_names, computed_by_func = set(), {}
    for item in cls.body:
        if not (isinstance(item, ast.Assign) and len(item.targets) == 1):
            continue
        if not isinstance(item.targets[0], ast.Name) or not isinstance(item.value, ast.Call):
            continue
        call = item.value
        type_name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", None)
        if type_name not in _FIELD_TYPES:
            continue
        field_names.add(item.targets[0].id)
        calculate = _const_str(_kwarg(call, "calculate"))
        store = _kwarg(call, "store")
        if calculate and isinstance(store, ast.Constant) and store.value is True:
            computed_by_func.setdefault(calculate, []).append(item.targets[0].id)

    if not computed_by_func:
        return

    for item in cls.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if item.name not in computed_by_func:
            continue

        declared, decorated = set(), False
        for dec in item.decorator_list:
            if isinstance(dec, ast.Call) and getattr(dec.func, "attr", None) == "calculate":
                decorated = True
                for arg in dec.args:
                    name = _const_str(arg)
                    if name:
                        declared.add(name.split("__")[0])
        if not decorated:
            continue

        visitor = _ComputeVisitor()
        visitor.visit(item)
        inputs = (
            (visitor.reads | visitor.related)
            - visitor.assigned
            - _IGNORE
            - set(computed_by_func[item.name])
        )
        missing = sorted(f for f in inputs if f in field_names and f not in declared)
        if missing:
            findings.append(f"{rel_path}: {cls.name}.{item.name} reads undeclared {missing}")
        if visitor.builds_from_id and "id" not in declared:
            findings.append(
                f"{rel_path}: {cls.name}.{item.name} builds its value from the id but does not "
                f"declare 'id' — it is computed before the INSERT, when there is no id yet"
            )


class ComputeDependenciesDeclaredTest(TestCase):
    async def test_stored_computes_declare_every_field_they_read(self):
        findings, scanned = [], 0
        for root in _ROOTS:
            if not os.path.isdir(root):
                continue
            for dirpath, _, files in os.walk(root):
                if os.path.basename(dirpath) != "models":
                    continue
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    with open(path, encoding="utf-8") as fh:
                        source = fh.read()
                    # A model file that does not parse is its own failure, not something
                    # to skip silently — skipping is how a scan quietly stops covering things.
                    tree = ast.parse(source, filename=path)
                    scanned += 1
                    for node in ast.walk(tree):
                        if isinstance(node, ast.ClassDef):
                            _audit_class(node, os.path.relpath(path, _REPO_ROOT), findings)

        self.assertGreater(scanned, 100, "scan found almost no model files — the roots are wrong")
        self.assertEqual(
            findings,
            [],
            "Stored computed field(s) read a field of their own model that they never "
            "declared. Since the compute cascade only fires on declared dependencies, "
            "these values go stale. Add each name to its @Model.calculate(...):\n  "
            + "\n  ".join(findings),
        )
