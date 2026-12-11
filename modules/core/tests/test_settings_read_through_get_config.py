# SPDX-License-Identifier: Apache-2.0
"""A setting is read through `Configuration.get_config` — never as a raw `Params` string.

The settings form stores a value as TEXT ("true"/"false", "25"), and `get_param` hands that
text back. Read raw, a switched-off Boolean is the string "false": truthy, and never
`is False`. Five sites compared it with `is False`, so "Auto-Reserve on Order Confirmation"
and "Auto-Reserve Waiting Transfers" could not be switched off — the toggle saved, and
nothing changed. `get_config` returns the field's own type and its declared default when
nothing is stored, which is the one answer to "what is this setting?".

A deliberate raw read — "was this ever stored?", in an install hook that seeds a value only
while unset — says so on the call's line with a `# raw-param: <reason>` comment.
"""

import ast
import os

from fullfinity.engine.gate_scope import MODULE_ROOTS
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
)

# Stored as text either way, so a raw read gives the same answer as `get_config`.
_TEXT_FIELDS = {"Char", "Text", "Selection", "Html", "RichText", "Url", "Email", "Phone"}


def _configuration_fields(sources):
    """{field name: field class name} for every field declared on Configuration."""
    fields = {}
    for source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            extends = node.name == "Configuration" or any(
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "__inherit__" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
                and stmt.value.value == "Configuration"
                for stmt in node.body
            )
            if not extends:
                continue
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)
                ):
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            fields[target.id] = stmt.value.func.id
    return fields


def _raw_reads(source, fields):
    """(line, setting) for each `get_param("<non-text setting>")` without a raw-param reason."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        argument = node.args[0]
        if name != "get_param" or not isinstance(argument, ast.Constant):
            continue
        kind = fields.get(argument.value)
        if kind is None or kind in _TEXT_FIELDS:
            continue
        if "# raw-param:" in lines[node.lineno - 1]:
            continue
        found.append((node.lineno, argument.value))
    return found


def _module_files():
    for root in MODULE_ROOTS:
        base = os.path.join(REPO_ROOT, root)
        for directory, _dirs, files in os.walk(base):
            if f"{os.sep}tests" in directory or "node_modules" in directory:
                continue
            for name in files:
                if name.endswith(".py"):
                    path = os.path.join(directory, name)
                    with open(path, encoding="utf-8") as handle:
                        yield path, handle.read()


class TestSettingsReadThroughGetConfig(TestCase):
    async def test_no_setting_is_read_raw(self):
        files = list(_module_files())
        fields = _configuration_fields(source for _path, source in files)
        self.assertGreater(len(fields), 100, "the scan found no Configuration fields — it read nothing")
        offenders = [
            f"{os.path.relpath(path, REPO_ROOT)}:{line} get_param({setting!r})"
            for path, source in files
            for line, setting in _raw_reads(source, fields)
        ]
        self.assertEqual(
            offenders, [],
            "a setting read as raw Params text (use Configuration.get_config, or mark a "
            "deliberate raw read `# raw-param: <reason>`):\n  " + "\n  ".join(offenders),
        )

    async def test_it_catches_the_shape_it_exists_for(self):
        fields = _configuration_fields([
            "class ConfigurationX(Model):\n"
            "    __inherit__ = 'Configuration'\n"
            "    shop_auto = Boolean(default=True)\n"
            "    shop_name = Char()\n"
        ])
        source = (
            "async def f():\n"
            "    if await get_param('shop_auto') is False:\n"
            "        return\n"
            "    name = await get_param('shop_name')\n"
            "    seeded = await get_param('shop_auto')  # raw-param: seeded only while unset\n"
        )
        self.assertEqual(_raw_reads(source, fields), [(2, "shop_auto")])
