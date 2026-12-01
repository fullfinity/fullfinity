# SPDX-License-Identifier: Apache-2.0
"""Two modules that extend the same model must not both define a method of one name.

Every `__inherit__` fragment of a model is composed into ONE class, so a method two fragments
both define resolves to whichever was composed last — for every caller, the other fragment's
own included. When each definition `super()`-chains (a provider hook that handles its own
provider and passes the rest on) that is the design. When either does not, one module silently
runs the other's code, and only once both are installed.

It shipped twice. Subscription lines: two modules' `_resync_parents` helpers, so one module's
licence re-mint never ran. Integrations: the HMRC, FedEx, UPS and DHL modules each kept a
private `_access_token`/`_base_url`, so filing a UK VAT return asked DHL for a token — and
PayPal and Square shared `_get_base_url`, so either could call the other's API host.

A plain redefinition is allowed when one module depends on the other: that is a deliberate
replacement (ecommerce_inventory's stock lookup replacing the shop's). What is refused is two
modules that do not know about each other both answering one name without chaining. The fix
is a module-unique name (`_hmrc_access_token`), or a `super()` call when the name is meant to
be shared.
"""
import ast
import glob
import os
from collections import defaultdict
from pathlib import Path

import yaml

from fullfinity.engine.testing import TestCase

_REPO = Path(__file__).resolve().parents[4]
_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _dependencies():
    deps = {}
    for root in _ROOTS:
        for manifest in glob.glob(str(_REPO / root / "*" / "manifest.yaml")):
            module = os.path.basename(os.path.dirname(manifest))
            with open(manifest, encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
            deps[module] = set(data.get("dependencies") or []) | ({"core"} if module != "core" else set())
    return deps


def _closure(module, deps, seen=None):
    seen = set() if seen is None else seen
    for dep in deps.get(module, ()):
        if dep not in seen:
            seen.add(dep)
            _closure(dep, deps, seen)
    return seen


# A controller extends a shared web controller exactly as a model fragment extends a model
# (`__inherit__ = "web"`), and is composed into one class the same way: the appointment
# booking page ran the Events module's `_find_or_create_contact` once both were installed.
# Its bases live in a namespace of their own, so a controller named like a model is not
# mistaken for it.
_KINDS = (("models", ""), ("routes", "controller "))


def _fragment_methods():
    """{base: {method: [(module, chains_to_super)]}} for every `__inherit__` fragment — model
    fragments under `models/`, controller fragments under `routes/`."""
    found = defaultdict(lambda: defaultdict(list))
    for root, (folder, prefix) in ((r, k) for r in _ROOTS for k in _KINDS):
        for path in glob.glob(str(_REPO / root / "*" / folder / "**" / "*.py"), recursive=True):
            module = Path(path).relative_to(_REPO / root).parts[0]
            try:
                tree = ast.parse(Path(path).read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef):
                    continue
                base = next((
                    st.value.value for st in node.body
                    if isinstance(st, ast.Assign) and isinstance(st.value, ast.Constant)
                    and any(getattr(target, "id", None) == "__inherit__" for target in st.targets)
                ), None)
                if not base:
                    continue
                base = prefix + base
                for st in node.body:
                    if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) and not st.name.startswith("__"):
                        chains = any(
                            isinstance(n, ast.Call) and getattr(n.func, "id", None) == "super"
                            for n in ast.walk(st)
                        )
                        found[base][st.name].append((module, chains))
    return found


def method_collisions():
    deps = _dependencies()
    closures = {module: _closure(module, deps) for module in deps}
    out = []
    for base, methods in _fragment_methods().items():
        for name, definitions in methods.items():
            # ONE definition that does not chain is enough: whichever of two independent modules
            # is composed last answers for both, so if that is the one without super(), the
            # other's code silently never runs. (Requiring BOTH to skip super() missed promotions'
            # _on_order_confirmed, which stopped the shop's confirmation email whenever it won.)
            chains_of = {}
            for module, chains in definitions:
                chains_of[module] = chains_of.get(module, True) and chains
            modules = sorted(chains_of)
            for i, first in enumerate(modules):
                for second in modules[i + 1:]:
                    if chains_of[first] and chains_of[second]:
                        continue
                    if first not in closures.get(second, ()) and second not in closures.get(first, ()):
                        plain = [m for m in (first, second) if not chains_of[m]]
                        out.append(f"{base}.{name}: defined by {first} and {second}, neither "
                                   f"depends on the other, and {' and '.join(plain)} "
                                   f"{'does' if len(plain) == 1 else 'do'} not call super()")
    return sorted(out)


class TestInheritMethodCollisions(TestCase):
    def test_no_two_unrelated_modules_answer_one_method(self):
        self.assertEqual(
            method_collisions(), [],
            "Give each module's helper a module-unique name (e.g. `_hmrc_access_token`), or make "
            "every definition super()-chain if the name is meant to be shared.",
        )
