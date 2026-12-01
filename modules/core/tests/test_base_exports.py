# SPDX-License-Identifier: Apache-2.0
"""`from fullfinity.engine.base import *` must actually bring what module code relies on.

Every model, service and route in the tree opens with that star import, and `__all__` is
what it brings. A name imported into `base` but left out of the list therefore resolves
nowhere in the file that uses it — and Python will not say so at import time, because a name
is only looked up when it is evaluated.

The way that surfaced: `FullfinityError` was absent for long enough to reach three
`except FullfinityError:` guards (the bulk-update endpoint, outgoing mail, and bill
extraction). Each sits above a broad `except Exception`, so the guard is evaluated only when
a real exception arrives — and then raises NameError, replacing the error it was meant to let
through and skipping the handler beneath it. A clean ValidationError surfaced as
"name 'FullfinityError' is not defined", and nothing failed until a customer hit it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k base_exports
"""
import ast
import pathlib

from fullfinity.engine.testing import TestCase

# …/fullfinity/modules/core/tests/ -> …/fullfinity/engine/base.py
_BASE = pathlib.Path(__file__).resolve().parents[3] / "engine" / "base.py"

# Names `base` imports for its OWN use, which module code is not meant to reach through the
# star import. Every entry is a decision, which is the point of listing them: a new import
# that belongs to neither this set nor `__all__` fails the test and has to be classified.
_DELIBERATELY_INTERNAL = {
    # Used once, to build the `logger` that IS exported.
    "setup_logger",
    # Raised by the Q parser and caught inside it; no module code classifies one.
    "QParseError",
}


def _base_source() -> str:
    """The text of engine/base.py.

    Asserted rather than assumed: if this file ever moves, a wrong path would make every
    check below read an empty set of imports and pass while testing nothing.
    """
    if not _BASE.is_file():
        raise AssertionError(f"engine/base.py not found at {_BASE} — fix the path in this test")
    return _BASE.read_text()


def _base_module_level_imports() -> dict:
    """Every name `base` binds at module level via an import, and where it came from."""
    tree = ast.parse(_base_source())
    imported = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    imported[alias.asname or alias.name] = node.module
    return imported


def _declared_all() -> set:
    tree = ast.parse(_base_source())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
    raise AssertionError("engine/base.py declares no __all__")


class TestStarImportSurface(TestCase):
    async def test_every_import_is_exported_or_deliberately_internal(self):
        exported = _declared_all()
        unclassified = {
            name: module
            for name, module in _base_module_level_imports().items()
            if name not in exported
            and name not in _DELIBERATELY_INTERNAL
            and not name.startswith("_")
        }
        self.assertEqual(
            unclassified, {},
            "These names are imported into engine/base.py but neither exported in __all__ "
            "nor listed as deliberately internal, so `from ...base import *` will not bring "
            "them and any module using one raises NameError when the line is evaluated: "
            f"{sorted(unclassified)}",
        )

    async def test_the_internal_list_names_only_real_imports(self):
        """A stale entry would silently excuse a name that no longer exists."""
        imported = set(_base_module_level_imports())
        stale = _DELIBERATELY_INTERNAL - imported
        self.assertEqual(stale, set(), f"no longer imported by base: {sorted(stale)}")

    async def test_the_exception_hierarchy_survives_a_star_import(self):
        """The concrete guarantee, exercised the way module code gets it.

        Asserted by actually performing the star import rather than reading `__all__`, so
        this still holds if the export mechanism changes.
        """
        namespace = {}
        exec("from fullfinity.engine.base import *", namespace)  # noqa: S102
        for name in ("FullfinityError", "UserError", "ValidationError", "AccessError",
                     "MissingError", "InternalError", "ConfigurationError", "ORMError"):
            self.assertIn(name, namespace, f"{name} is not reachable via the star import")

    async def test_the_base_class_really_is_the_base(self):
        """`except FullfinityError` is only worth writing if it catches the others."""
        namespace = {}
        exec("from fullfinity.engine.base import *", namespace)  # noqa: S102
        base = namespace["FullfinityError"]
        for name in ("UserError", "ValidationError", "AccessError", "MissingError",
                     "InternalError", "ConfigurationError", "ORMError"):
            self.assertTrue(
                issubclass(namespace[name], base),
                f"{name} would not be caught by `except FullfinityError`",
            )
