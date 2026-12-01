# SPDX-License-Identifier: Apache-2.0
"""Guard: "which warehouse does this default to?" has ONE answer — `Warehouse.main_for_company`.

The company's main warehouse is its lowest `sequence`, and on a tie its OLDEST. Every copy
that picked one by hand — `Warehouse.filter(company=c).order_by("sequence ASC").first()`,
or a bare `.filter(company=c).first()` — left a tie to the database. The demo ships two
warehouses at sequence 10 (Main Warehouse and East Coast Depot), and a new sales order
defaulted to the depot, which held no stock, while the stock sat in Main. Nothing raised:
the order simply shipped from the wrong place.

So the rule lives here, not in a paragraph. A Warehouse query that ends in `.first()` is a
DEFAULT unless it looks one up by `id`/`identifier` (a lookup, not a choice), and a default
goes through `Warehouse.main_for_company(company_id)` — or `Warehouse.default_for(company_id,
"<setting>")` where the app has a configured-warehouse setting. `warehouse.py` itself, which
implements the resolver, is the one file allowed to ask.

Read from source, by AST, so a comment or docstring about the old query is never a finding.
"""

import ast
import pathlib
import tempfile

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# The resolver's own home — the one place allowed to order warehouses and take the first.
RESOLVER_FILE = "fullfinity/modules/inventory/models/warehouse.py"

# A `.filter(...)` keyword that pins ONE warehouse makes the `.first()` a lookup, not a
# default. Matched on the lookup's root (`id__in`, `identifier__eq` count).
_LOOKUP_KEYS = frozenset({"id", "pk", "identifier"})

_ADVICE = (
    "a default warehouse picked by hand — use `Warehouse.main_for_company(company_id)` "
    "(or `Warehouse.default_for(company_id, \"<setting>\")` where the app has a configured "
    "warehouse setting); a hand-written order breaks ties differently"
)


def _repo_root():
    return pathlib.Path(__file__).resolve().parents[3].parent


def _is_get_model_warehouse(node):
    """`get_model("Warehouse")`, with or without `await`."""
    if isinstance(node, ast.Await):
        node = node.value
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, (ast.Name, ast.Attribute))
        and (node.func.id if isinstance(node.func, ast.Name) else node.func.attr) == "get_model"
        and len(node.args) >= 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "Warehouse"
    )


def _warehouse_names(tree):
    """Every name the file binds to the Warehouse model (`Warehouse = get_model(...)`,
    `WH = get_model("Warehouse")`), plus the conventional `Warehouse` itself."""
    names = {"Warehouse"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_get_model_warehouse(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def _chain(call):
    """The calls a `.first()` sits on, outermost first, and the expression at the root."""
    calls = []
    node = call.func.value
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        calls.append(node)
        node = node.func.value
    return calls, node


def _scan_file(path, rel):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError) as exc:
        # A gate that goes quiet on a file it cannot read is a gate you cannot trust.
        return [f"{rel}: could not be parsed for the warehouse-default gate ({exc})"]

    names = _warehouse_names(tree)
    found = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "first"
        ):
            continue
        calls, root = _chain(node)
        on_warehouse = (isinstance(root, ast.Name) and root.id in names) or _is_get_model_warehouse(root)
        if not on_warehouse:
            continue
        filters = [c for c in calls if c.func.attr == "filter"]
        if not filters:
            continue  # not a query on the model (e.g. a method that happens to be named so)
        keys = {
            kw.arg.split("__", 1)[0]
            for c in filters
            for kw in c.keywords
            if kw.arg
        }
        if keys & _LOOKUP_KEYS:
            continue
        found.append(f"{rel}:{node.lineno}: {_ADVICE}")
    return found


def scan_warehouse_defaults(root):
    root = pathlib.Path(root)
    found = []
    for area in SCAN_ROOTS:
        area_dir = root / area
        if not area_dir.is_dir():
            continue
        for py in sorted(area_dir.rglob("*.py")):
            rel = py.relative_to(root).as_posix()
            if "/tests/" in f"/{rel}" or rel == RESOLVER_FILE:
                continue
            found.extend(_scan_file(py, rel))
    return found


def _scan_source(source, rel="fullfinity/modules/probe/models/probe.py"):
    """Run the gate over one throwaway module in a throwaway repo root — never a probe
    file inside the real tree, which every other gate would see while it exists."""
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / rel
        path.parent.mkdir(parents=True)
        path.write_text(source, encoding="utf-8")
        return scan_warehouse_defaults(tmp)


class TestWarehouseDefaultGate(TestCase):

    def test_repo_is_clean(self):
        found = scan_warehouse_defaults(_repo_root())
        self.assertEqual(found, [], "\n".join(found))

    def test_a_sequence_ordered_first_is_caught(self):
        """The shape that shipped an order from an empty depot."""
        found = _scan_source(
            "from fullfinity.engine.base import *\n"
            "\n"
            "async def default(self, company):\n"
            "    Warehouse = get_model(\"Warehouse\")\n"
            "    return await Warehouse.filter(company=company).order_by(\"sequence ASC\").first()\n"
        )
        self.assertEqual(len(found), 1, found)
        self.assertIn("probe.py:5", found[0])
        self.assertIn("main_for_company", found[0])

    def test_a_bare_filter_first_is_caught(self):
        found = _scan_source(
            "async def default(self):\n"
            "    return await get_model(\"Warehouse\").filter(company=self.company_id).first()\n"
        )
        self.assertEqual(len(found), 1, found)

    def test_an_aliased_model_is_caught(self):
        found = _scan_source(
            "async def default():\n"
            "    WH = get_model(\"Warehouse\")\n"
            "    return await WH.filter().prefetch_related(\"location_stock\").first()\n"
        )
        self.assertEqual(len(found), 1, found)

    def test_a_lookup_by_id_or_identifier_is_not_a_default(self):
        self.assertEqual(
            _scan_source(
                "async def lookups(warehouse_id):\n"
                "    Warehouse = get_model(\"Warehouse\")\n"
                "    a = await Warehouse.filter(id=warehouse_id).first()\n"
                "    b = await Warehouse.filter(identifier=\"demo_warehouse_main\").first()\n"
                "    c = await Warehouse.filter(id__in=[1, 2]).order_by(\"id ASC\").first()\n"
            ),
            [],
        )

    def test_the_resolver_and_prose_are_not_findings(self):
        self.assertEqual(
            _scan_source(
                "async def default(company):\n"
                "    # not Warehouse.filter(company=company).order_by('sequence').first()\n"
                "    return await get_model(\"Warehouse\").main_for_company(company.id)\n"
            ),
            [],
        )
        self.assertEqual(
            _scan_source(
                "async def main_for_company(cls, company_id):\n"
                "    return await cls.filter(company=company_id).first()\n"
                "Warehouse = None\n"
                "x = Warehouse.filter(company=1).order_by('sequence ASC').first()\n",
                rel=RESOLVER_FILE,
            ),
            [],
        )

    def test_other_models_are_not_caught(self):
        self.assertEqual(
            _scan_source(
                "async def f():\n"
                "    Location = get_model(\"Location\")\n"
                "    return await Location.filter(location_type=\"Storage\").first()\n"
            ),
            [],
        )
