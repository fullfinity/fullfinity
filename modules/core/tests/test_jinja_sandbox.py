# SPDX-License-Identifier: Apache-2.0
"""Template text that came out of the database is executed in a sandbox.

Email bodies, report and layout templates, website sections, portal blocks and
campaign merge fields are all authored through the product, then rendered as
Jinja. A stock `jinja2.Environment` runs them as full Python: from any object in
the render context a template can walk `__class__` → `__mro__` →
`__subclasses__()` to the filesystem and process, reaching `config.yaml` — the
database credentials, payment-gateway secrets and the licence signing key — and
through those, past every ACL, record rule and company boundary.

That matters because authoring is not an admin-only act: `core_internal` — any
ordinary internal user — is granted `create_perm` on `EmailTemplate`.

`SandboxedEnvironment` refuses underscore attribute access and unsafe callables.
These tests pin two halves that are equally important:

  * the escape is blocked, and
  * ordinary template features still work, so nobody "fixes" a broken report by
    quietly swapping the sandbox back out.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_jinja_sandbox
"""

import ast
import pathlib

from jinja2.exceptions import SecurityError

from fullfinity.engine.jinja_filters import untrusted_environment, install_translation_global
from fullfinity.engine.testing import TestCase

ENGINE_ROOT = pathlib.Path(__file__).resolve().parents[3]

# The whole tree is scanned rather than a list of known render sites: a list only
# ever covers the paths that existed when it was written, so the eleventh render
# path added in six months is exactly the one it misses.
SCAN_ROOTS = ["engine", "modules", "enterprise"]

ESCAPES = [
    "{{ ''.__class__ }}",
    "{{ ''.__class__.__mro__ }}",
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ [].__class__.__base__.__subclasses__() }}",
    "{{ ({}).__class__ }}",
    "{{ record.__class__ }}",
    "{{ record.__init__.__globals__ }}",
]


class TestSandboxBlocksEscapes(TestCase):
    """The sandbox blocks an escape in one of two ways, and both are fine:

    a single hop (`{{ ''.__class__ }}`) returns an unsafe-undefined that renders
    as empty, and any further access on it raises `SecurityError`. What matters
    is that no payload yields anything about the object graph — so these assert
    on the OUTCOME (nothing leaked) rather than on which mechanism fired."""

    def _assert_leaks_nothing(self, env, source):
        try:
            rendered = env.from_string(source).render(record=object())
        except SecurityError:
            return  # refused outright
        for marker in ("class", "object", "type", "function", "module", "builtins"):
            self.assertNotIn(
                marker, rendered.lower(),
                f"{source} leaked the object graph: {rendered[:120]!r}",
            )

    async def test_no_known_escape_leaks_anything(self):
        env = untrusted_environment()
        for source in ESCAPES:
            self._assert_leaks_nothing(env, source)

    async def test_a_chained_escape_raises(self):
        """The payload that actually reaches the filesystem needs more than one
        hop, and the second hop is a hard refusal."""
        env = untrusted_environment()
        with self.assertRaises(SecurityError):
            env.from_string("{{ ''.__class__.__mro__[1].__subclasses__() }}").render()

    async def test_the_escape_really_works_without_the_sandbox(self):
        """Proves the tests above are testing something. If a stock Environment
        ever stopped resolving `__class__`, they would pass vacuously."""
        from jinja2 import Environment

        rendered = Environment().from_string("{{ ''.__class__.__mro__ }}").render()
        self.assertIn("object", rendered)

    async def test_the_translation_helper_preserves_the_sandbox(self):
        """Most sites wrap the env in `install_translation_global`. If that ever
        rebuilt the environment, every wrapped site would silently unsandbox."""
        env = install_translation_global(untrusted_environment())
        for source in ESCAPES:
            self._assert_leaks_nothing(env, source)


class TestSandboxKeepsTemplatesWorking(TestCase):
    """The other half: a sandbox nobody can live with gets reverted."""

    async def test_ordinary_interpolation(self):
        env = untrusted_environment()
        self.assertEqual(env.from_string("Hi {{ name }}").render(name="Ada"), "Hi Ada")

    async def test_attribute_access_on_context_objects(self):
        class Order:
            total = 42.5
            customer = "Ada"

        env = untrusted_environment()
        out = env.from_string("{{ order.customer }} owes {{ order.total }}").render(order=Order())
        self.assertEqual(out, "Ada owes 42.5")

    async def test_dict_and_index_access(self):
        env = untrusted_environment()
        out = env.from_string("{{ d['k'] }}{{ items[0] }}").render(d={"k": "v"}, items=["x"])
        self.assertEqual(out, "vx")

    async def test_loops_conditionals_and_filters(self):
        env = untrusted_environment()
        source = "{% for i in items %}{% if i > 1 %}{{ i }}{% endif %}{% endfor %}|{{ name|upper }}"
        self.assertEqual(env.from_string(source).render(items=[1, 2, 3], name="ada"), "23|ADA")

    async def test_macros_and_inheritance_still_compile(self):
        env = untrusted_environment()
        source = "{% macro row(x) %}[{{ x }}]{% endmacro %}{{ row('a') }}{{ row('b') }}"
        self.assertEqual(env.from_string(source).render(), "[a][b]")

    async def test_method_calls_on_plain_values(self):
        env = untrusted_environment()
        self.assertEqual(env.from_string("{{ s.strip() }}").render(s="  x  "), "x")


class TestNoBareEnvironmentAnywhere(TestCase):
    """Every Jinja environment in the tree is either file-backed or sandboxed.

    Scans the whole codebase rather than a curated list, so a render path added
    later is covered without anyone remembering to register it.

    Exactly two shapes are allowed:

    * `Environment(loader=FileSystemLoader(...))` — renders templates we shipped
      in a module's `templates/` directory, at the same trust level as the rest
      of the code. No user can author those.
    * `untrusted_environment(...)` — everything else, i.e. anything that could
      end up rendering text a user or a third-party vendor wrote.

    A bare `Environment()` with no file loader is the vulnerable shape: it is
    what `from_string()` on a database column runs through.
    """

    #: Loaders that can only ever read a file we ship. `themeable_loader` is one of them: it
    #: resolves a name against a module's own `templates/` directory and, for a `@theme/` name,
    #: that theme's — never a string, and never a path a request can name. An environment built on
    #: one of these renders our own templates, which is what this gate is protecting.
    FILE_BACKED_LOADERS = frozenset({"FileSystemLoader", "themeable_loader", "ThemeableLoader"})

    def _file_backed(self, node):
        """True when this Environment(...) call loads from the filesystem."""
        for kw in node.keywords:
            if kw.arg != "loader":
                continue
            loader = kw.value
            if isinstance(loader, ast.Call):
                func = loader.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                return name in self.FILE_BACKED_LOADERS
        return False

    def _parse_only(self, node, parents):
        """`Environment().parse(src)` builds an AST and never renders — nothing
        executes, so it needs no sandbox."""
        parent = parents.get(id(node))
        return (
            isinstance(parent, ast.Attribute)
            and parent.attr == "parse"
        )

    def _offenders_in(self, path):
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            return []

        parents = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent

        hits = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name != "Environment":
                continue
            if self._file_backed(node) or self._parse_only(node, parents):
                continue
            hits.append(node.lineno)
        return hits

    async def test_no_bare_jinja_environment_in_shipped_code(self):
        offenders = []
        for root in SCAN_ROOTS:
            for path in sorted((ENGINE_ROOT / root).rglob("*.py")):
                parts = path.parts
                if "__pycache__" in parts or "tests" in parts:
                    continue
                for line in self._offenders_in(path):
                    offenders.append(f"{path.relative_to(ENGINE_ROOT)}:{line}")

        self.assertEqual(
            offenders, [],
            "a bare Environment() renders untrusted template text as Python. Use "
            "untrusted_environment() (or FileSystemLoader for templates we ship): "
            f"{offenders}",
        )

    async def test_the_scan_actually_reaches_the_codebase(self):
        """Guards against the scan silently matching nothing — a passing result
        has to mean 'scanned and clean', not 'walked an empty tree'."""
        scanned = 0
        for root in SCAN_ROOTS:
            for path in (ENGINE_ROOT / root).rglob("*.py"):
                if "__pycache__" not in path.parts:
                    scanned += 1
        self.assertGreater(scanned, 500, f"only scanned {scanned} files")
