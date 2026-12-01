# SPDX-License-Identifier: Apache-2.0
"""Where a section's runtime data comes from: the `context_provider` and `data_provider`
declarations on a section template, resolved to callables and called the one way every render
path shares."""

from fullfinity.engine.base import ConfigurationError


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


async def section_data_context(template_record, website, settings: dict) -> dict:
    """The render context a section's `data_provider` builds for these settings — `{}` for a
    section that declares none.

    The ONE call every render path makes (the live page, the builder's preview of a saved
    section and of a new one, a mega menu), so a section shows the same posts wherever it is
    drawn. Before it existed the live page and the preview each got their data their own way,
    and the Blog Grid got it in neither: it showed "No blog posts found." on every site.

    A spec that names nothing raises rather than rendering the section empty — an empty
    section is exactly the failure that went unnoticed.
    """
    spec = template_record.data_provider if template_record else None
    if not spec:
        return {}
    provider = _resolve_dotted_callable(spec)
    if provider is None:
        raise ConfigurationError(  # i18n: diagnostic — a module's declaration, read by its author
            f"Section template '{template_record.identifier}' names data_provider '{spec}', "
            "which is not an importable 'module.path:function'."
        )
    return await provider(website, dict(settings or {})) or {}
