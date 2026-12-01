# SPDX-License-Identifier: Apache-2.0
"""How a website template gets compiled — the one way, for everybody.

A section or chrome template is source text out of the database, and it may CALL shared
behaviour macros: `background_video`, `media_slot` and `video_player` for a section,
`chrome_brand`, `chrome_nav_links` and `chrome_social` for a header or footer. Those macros
have to be prepended to the source before it compiles, or the template fails at render with
"'background_video' is undefined".

There were four places that compiled a template — the storefront's block renderer, a placed
section's builder preview, the palette's preview card, and the fragment the builder injects
when you click Add — and each prepended the macros itself. Adding a macro therefore meant
finding all four, and the two times that was done by hand it was done incompletely: browsing
the palette worked while Add answered "'video_player' is undefined", and the footer cards read
"'chrome_nav_links' is undefined". Each miss was found by a person looking at a screen.

So there is now exactly one way to compile one: `compile_template`. It cannot be called
without the prelude because the prelude is not a parameter, and a fifth call site added next
year gets it by construction rather than by remembering.

Unifying also settled three things that had quietly diverged, because the four sites were not
merely duplicated — they disagreed:

* The route layer cached compiled templates; the model layer rebuilt a whole Jinja environment
  on every single render.
* The route layer registered the `date` filter; the model layer did not — so `{{ x|date }}` in
  a section worked on the storefront and raised in the builder's preview of the same section.
* Each site chose which prelude to prepend, and choosing wrong is invisible until the screen
  is opened. Nobody chooses now: a template only executes the macros it calls, so it is handed
  both and the question does not arise.

The macros are files rather than database records because they are code, not content: they
ship and version with the module, and no install or import step can leave a site with a
template whose macros are missing.
"""

import os
import re
from functools import lru_cache

from fullfinity.engine.jinja_filters import (
    date_filter_default,
    install_translation_global,
    untrusted_environment,
)

_MACRO_FILES = {}
_ENVIRONMENT = None


def _read(name: str) -> str:
    if name not in _MACRO_FILES:
        path = os.path.join(os.path.dirname(__file__), "templates", name)
        with open(path, "r", encoding="utf-8") as fh:
            _MACRO_FILES[name] = fh.read()
    return _MACRO_FILES[name]


def section_macros() -> str:
    """Macros every SECTION template may call (`background_video`, `media_slot`, `video_player`).

    A theme's template — or one from the app store — composes the behaviour instead of copying
    it. The alternative was the same background-video markup in twelve hero templates, where
    one provider quirk gets fixed in eleven.
    """
    return _read("_section_macros.jinja")


def chrome_macros() -> str:
    """Macros every HEADER and FOOTER template may call (`chrome_brand`, `chrome_nav_links`,
    `chrome_social`, the auth menu, the language selector)."""
    return _read("_chrome_macros.jinja")


def all_macros() -> str:
    """Both preludes. What every template is compiled with — see `compile_template`."""
    return chrome_macros() + section_macros()


_BARE_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def css_px(value):
    """A length setting as CSS: `600` and `"600"` become `600px`; `"600px"` or `"60vh"` stand.

    A section's Height is a `number` control, so once edited it is stored as a bare number —
    and `min-height: 600` is invalid CSS the browser drops without a word, so the section
    stopped following its own setting the moment someone changed it. Sections saved before
    the control stored numbers hold `"400px"`, which must keep working. Every template prints
    a length through this, so the two shapes cannot be told apart on the page.
    """
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return f"{value:g}px"
    text = str(value).strip()
    return f"{text}px" if _BARE_NUMBER.fullmatch(text) else text


def _environment():
    """The Jinja environment website templates compile in.

    Sandboxed, because the source came out of the database and is authored through the product
    (see `untrusted_environment`). Built once: the model layer used to construct a fresh one
    per render.
    """
    global _ENVIRONMENT
    if _ENVIRONMENT is None:
        # Autoescaped: a setting is TEXT unless the template says otherwise (`|sanitize_html`
        # for rich text). Without it every heading an editor typed was markup, so anyone with
        # the website editor role could put script on a page that runs in the session of the
        # next admin to open it — the site shares the back office's origin.
        env = install_translation_global(untrusted_environment(autoescape=True))
        env.filters["date"] = date_filter_default
        env.filters["css_px"] = css_px
        _ENVIRONMENT = env
    return _ENVIRONMENT


@lru_cache(maxsize=512)
def _compile(source: str):
    return _environment().from_string(all_macros() + source)


def compile_template(source: str):
    """A website template, compiled with the shared macros available to it.

    The ONE way to compile section or chrome source.

    Keyed by the template's own TEXT, which is what makes this safe in a process serving many
    databases: every database has its own modules, its own themes and its own edited copies of
    a template, so "hero_centered" names different markup depending on which one is being
    served. Two databases share an entry only when their source is character-for-character the
    same, in which case the compiled result is the same too. Keying by identifier — or by
    identifier and database — would have been a way to serve one tenant another's markup.

    The key is the string rather than its `hash()`, so a hash collision cannot quietly return
    the wrong template; and the cache is bounded, so a long-running process serving hundreds of
    sites evicts rather than growing without limit.

    Compiling is expensive and rendering is not — 62 ms against 0.1 ms for a hero, because the
    macro prelude alone is ~20 KB of source to parse. The model layer used to build a fresh
    environment per call, which meant paying that on every render of every preview card.
    """
    return _compile(source or "")
