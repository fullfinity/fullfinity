# SPDX-License-Identifier: Apache-2.0
"""Resolving a section template's `context_provider` / `data_provider` declaration to the
callable it names. The data provider is called through `WebsiteSectionTemplate.section_data`."""


def _resolve_dotted_callable(spec):
    """Resolve a ``"module.path:function"`` reference to its callable (or None).

    The function name is data — declared in a module's section-template YAML — so the lookup is
    necessarily dynamic. Mirrors the ``module.path:fn`` dispatch the migration data hooks use.
    """
    if not spec or ":" not in spec:
        return None
    import importlib

    module_path, _, attr = spec.partition(":")
    module = importlib.import_module(module_path)
    fn = getattr(module, attr, None)
    return fn if callable(fn) else None
