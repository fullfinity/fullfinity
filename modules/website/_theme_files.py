# SPDX-License-Identifier: Apache-2.0
"""What a theme module declares, read from its files — installed or not.

The theme gallery's Preview opens a theme before anyone has installed it, so its records are
not in the database yet and the module's own YAML is the only place its definition exists.
This is the one reader of it. Both the showcase and `?preview_theme=` used to read a
`views/theme.json` and a `templates/section_templates.json` under `fullfinity/modules` only,
which no theme ships (themes declare YAML) and which missed every theme kept in another module
root — so both answered "not found" for every theme, without an error anywhere.

The module is found through `module_dir` (the configured `MODULE_PATHS`) and its records are
read the way an install reads them: every YAML file in the import folders, a record selected by
its `data_type`, and a `template:` that names a file replaced by that file's text.
"""

import os
from typing import Optional

from fullfinity.engine.module_registry import module_dir
from fullfinity.engine.yaml_data import load_data_yaml

# The folders an install reads records from, minus `demo/` — a theme's definition is never demo.
_SUBDIRS = ("views", "data", "templates")


def _records(identifier: str):
    root = module_dir(identifier)
    if not root or not os.path.isfile(os.path.join(root, "manifest.yaml")):
        return
    for subdir in _SUBDIRS:
        folder = os.path.join(root, subdir)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith((".yaml", ".yml")) or name.startswith("_"):
                continue
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as fh:
                entries = load_data_yaml(fh) or []
            if isinstance(entries, dict):
                entries = [entries]
            for entry in entries:
                if isinstance(entry, dict):
                    yield path, entry


def read_theme(identifier: str) -> Optional[dict]:
    """The `WebsiteTheme` record a theme module declares, or None when it declares none."""
    for _path, entry in _records(identifier):
        if entry.get("data_type") == "WebsiteTheme":
            return entry
    return None


def read_section_templates(identifier: str) -> list:
    """Every `WebsiteSectionTemplate` a theme module declares, its markup read in."""
    templates = []
    for path, entry in _records(identifier):
        if entry.get("data_type") != "WebsiteSectionTemplate":
            continue
        entry = dict(entry)
        source = entry.get("template") or ""
        if isinstance(source, str) and source.endswith((".jinja", ".jinja2", ".html")):
            file_path = os.path.normpath(os.path.join(os.path.dirname(path), source))
            if os.path.isfile(file_path):
                with open(file_path, encoding="utf-8") as fh:
                    entry["template"] = fh.read()
            else:
                entry["template"] = ""
        templates.append(entry)
    return templates
