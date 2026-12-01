# SPDX-License-Identifier: Apache-2.0
"""Guard: a seed record's identifier references resolve, whatever order files import in.

Seed YAML resolves a reference like a menu's `action:` against records already in the
database, so the file that DECLARES the target has to be imported first. That used to
happen by luck: files were imported in `os.listdir` order, which is filesystem-dependent,
so `core/views/menus.yaml` found `collaborate_action` in `actions.yaml` on one machine and
failed on another with an identical tree ("Record with identifier collaborate_action not
found in action" — every standalone install in CI, none locally).

Import order is now sorted, and an unresolved reference pulls in the sibling file that
declares it (`Module._module_identifier_index`), so order no longer decides anything. This
test pins the other half: the target must actually EXIST somewhere reachable — its own
module or that module's dependency closure. A reference to nothing fails here, at build
time, instead of at install time on whichever machine listed the directory unluckily.

Source-scanned, no database: it covers every module on disk, installed or not.
"""

import os

import yaml

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.module import IMPORT_SUBDIRS, _module_identifier_index

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise")

# Fields whose value is a single identifier of another seed record, by data_type. Only
# unambiguous ones: no model registry is consulted, so nothing here can misread a field.
SINGLE_REFERENCE_FIELDS = {
    "UiMenu": ("action", "parent"),
    "UiView": ("inherited_view",),
    "WindowAction": ("search_view",),
}

# Identifier prefixes seeded from Python install hooks rather than YAML, so a reference to
# one has no declaring file to find.
CODE_SEEDED_PREFIXES = {
    # Module categories are created by Module.load_modules from MODULE_CATEGORIES.
    "module_category_",
}


def _module_dirs():
    for root in SCAN_ROOTS:
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name)
            if os.path.isfile(os.path.join(path, "manifest.yaml")):
                yield path


def _manifest(module_dir):
    with open(os.path.join(module_dir, "manifest.yaml")) as fh:
        return yaml.safe_load(fh) or {}


def _dotted(module_dir):
    return module_dir.replace("/", ".")


class TestSeedReferenceResolution(TestCase):
    async def test_seed_identifier_references_resolve(self):
        modules = {}
        for module_dir in _module_dirs():
            manifest = _manifest(module_dir)
            identifier = manifest.get("identifier")
            if identifier:
                modules[identifier] = (module_dir, manifest.get("dependencies") or [])

        # Each module's own declarations, keyed by module identifier.
        declared = {
            identifier: set(_module_identifier_index(_dotted(module_dir)))
            for identifier, (module_dir, _deps) in modules.items()
        }

        def closure(identifier, seen=None):
            """Identifiers reachable from a module: its own plus its dependencies', recursively."""
            seen = seen if seen is not None else set()
            if identifier in seen or identifier not in modules:
                return set()
            seen.add(identifier)
            names = set(declared.get(identifier, ()))
            for dep in modules[identifier][1]:
                names |= closure(dep, seen)
            return names

        unresolved = []
        for identifier, (module_dir, _deps) in sorted(modules.items()):
            reachable = closure(identifier)
            for subdir in IMPORT_SUBDIRS:
                subdir_path = os.path.join(module_dir, subdir)
                if not os.path.isdir(subdir_path):
                    continue
                for file_name in sorted(os.listdir(subdir_path)):
                    if file_name.startswith("_") or not file_name.endswith((".yaml", ".yml")):
                        continue
                    file_path = os.path.join(subdir_path, file_name)
                    with open(file_path) as fh:
                        entries = yaml.safe_load(fh)
                    if isinstance(entries, dict):
                        entries = [entries]
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        if not isinstance(entry, dict):
                            continue
                        for field in SINGLE_REFERENCE_FIELDS.get(entry.get("data_type"), ()):
                            target = entry.get(field)
                            if not isinstance(target, str) or not target:
                                continue
                            if any(target.startswith(prefix) for prefix in CODE_SEEDED_PREFIXES):
                                continue
                            if target not in reachable:
                                unresolved.append(f"{file_path} : {entry.get('identifier')}.{field} -> {target}")

        self.assertEqual(
            unresolved,
            [],
            "Seed records reference identifiers that no reachable module declares. Declare the "
            "target, or add the module that declares it to `dependencies`:\n  " + "\n  ".join(unresolved),
        )

    async def test_identifier_index_spans_every_seed_subdirectory(self):
        """The index has to cover every directory the importer reads, or a reference into
        one of them (data/, security/, templates/, demo/) still resolves only by luck."""
        index = _module_identifier_index("fullfinity.modules.core")
        covered = {os.path.basename(os.path.dirname(path)) for path in index.values()}
        expected = {
            subdir
            for subdir in IMPORT_SUBDIRS
            if os.path.isdir(os.path.join("fullfinity/modules/core", subdir))
        }
        self.assertEqual(expected - covered, set(), f"Subdirectories missing from the index: {expected - covered}")
