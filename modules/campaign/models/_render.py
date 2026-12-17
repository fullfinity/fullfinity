# SPDX-License-Identifier: Apache-2.0
"""Email render pipeline — the retarget of the website block renderer for the email medium.

The website builder renders schema-driven blocks to flexbox/grid HTML with a
`:root{--theme-*}` stylesheet. Email is a constrained medium: table layout, a fixed
~600px body, and **all CSS inlined as `style=""`** because most mail clients strip
`<head>`/`<style>` (Outlook's Word engine, Gmail) and none support `var()`. So after
Jinja renders the block templates we run one deterministic pass here:

1. ``resolve_vars``  — replace every ``var(--token[, fallback])`` with a literal value
   (brand colours/fonts), so no custom property reaches the client.
2. ``inline_css``    — a premailer-style inliner: base (non-``@media``) rules in a shared
   ``<style>`` are merged onto matching elements' ``style=""`` (inline wins on conflict),
   while ``@media`` blocks are left in ``<head>`` where responsive clients read them and
   the rest ignore them gracefully.

The two output modes share this pipeline:
- ``render_final``   → clean, inlined table HTML for the actual send.
- ``render_preview`` → the same, but each block wrapped in ``data-block-index`` so the
   builder iframe can select/reorder (Phase 2 uses this; the wrapper is inert in a real
   inbox and is only emitted in preview mode).

Dependency-free on purpose (no premailer/MJML/Node in the async render path) and fully
controllable — the block set is ours, so the selector engine only needs the selectors we
author with (tag, ``.class``, ``#id``, ``tag.class``, comma groups).
"""

import re
from html import escape

from jinja2 import Environment, select_autoescape

from fullfinity.engine.jinja_filters import install_translation_global, untrusted_environment

# One Jinja environment for block templates. Autoescaped like the website block renderer;
# block authors emit table HTML and pull field values from `settings` + merge context.
block_jinja_env = install_translation_global(
    untrusted_environment(autoescape=select_autoescape(default=True, default_for_string=True))
)

# Self-contained placeholder for image fields before the user picks a real image — an inline
# base64 SVG (no external host, so it always renders in the builder's preview thumbnails AND
# in the sent email, unlike a placehold.co URL). Exposed to every block template as the global
# `placeholder_image`; base64 is autoescape-safe (no & < > " ' characters).
PLACEHOLDER_IMAGE = (
    "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHdpZHRoP"
    "SI2MDAiIGhlaWdodD0iMzAwIiB2aWV3Qm94PSIwIDAgNjAwIDMwMCI+PHJlY3Qgd2lkdGg9IjYwMCIgaGVpZ2h0P"
    "SIzMDAiIGZpbGw9IiNmMWYxZjMiLz48cmVjdCB4PSIwLjUiIHk9IjAuNSIgd2lkdGg9IjU5OSIgaGVpZ2h0PSIyO"
    "TkiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2UyZTJlNiIvPjxnIGZpbGw9IiNjN2M3Y2YiPjxjaXJjbGUgY3g9IjIzO"
    "CIgY3k9IjEyMCIgcj0iMjYiLz48cGF0aCBkPSJNMTcwIDIwNSBsNzIgLTcyIDQ2IDQ2IDU4IC01OCA4NCA4NCB6I"
    "i8+PC9nPjx0ZXh0IHg9IjMwMCIgeT0iMjUwIiBmb250LWZhbWlseT0iSGVsdmV0aWNhLEFyaWFsLHNhbnMtc2Vya"
    "WYiIGZvbnQtc2l6ZT0iMTciIGZpbGw9IiM5YTlhYTQiIHRleHQtYW5jaG9yPSJtaWRkbGUiPllvdXIgaW1hZ2U8L"
    "3RleHQ+PC9zdmc+"
)
block_jinja_env.globals["placeholder_image"] = PLACEHOLDER_IMAGE

# ------------------------------------------------------------------ brand tokens

# Default brand tokens. A campaign's company branding overrides these at compile time
# (see Campaign._brand_tokens). Kept monochrome/near-black to match the app theme so a
# fresh campaign looks on-brand before any customisation.
DEFAULT_BRAND = {
    "--brand-primary": "#111111",
    "--brand-primary-text": "#ffffff",
    "--brand-text": "#1a1a1a",
    "--brand-muted": "#6b7280",
    "--brand-bg": "#f4f4f5",
    "--brand-surface": "#ffffff",
    "--brand-border": "#e5e7eb",
    "--brand-font": "Geist, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
    "--brand-radius": "6px",
}

_VAR_RE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)\s*(?:,\s*([^)]*))?\)")


def resolve_vars(html: str, tokens: dict) -> str:
    """Replace ``var(--name[, fallback])`` with the token value (or its fallback / empty).

    Runs everywhere — inline ``style=""`` and ``<style>`` blocks alike — because email
    clients don't support custom properties at all. Resolution is single-pass but a token
    value may itself contain a ``var()`` (rare), so we iterate to a fixed point with a
    small cap to avoid a pathological cycle.
    """
    if not html:
        return html or ""
    for _ in range(5):
        def _sub(m):
            name, fallback = m.group(1), m.group(2)
            if name in tokens:
                return tokens[name]
            return (fallback or "").strip()

        new = _VAR_RE.sub(_sub, html)
        if new == html:
            break
        html = new
    return html


# ------------------------------------------------------------------ CSS inliner

_STYLE_BLOCK_RE = re.compile(r"<style[^>]*>(.*?)</style>", re.DOTALL | re.IGNORECASE)
# Split a stylesheet into top-level chunks: an @media (or @font-face/@import) at-rule with
# its brace-balanced body, or a plain "selector { decls }" rule.
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.DOTALL)
# Opening tag matcher used by the inliner to walk elements.
_TAG_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9]*)((?:\s+[^<>]*?)?)\s*(/?)>")


def _split_stylesheet(css: str):
    """Return (base_rules, at_rules_text). base_rules is a list of (selector, decls); the
    at-rules text (``@media`` etc., preserved verbatim) stays in the head."""
    css = _COMMENT_RE.sub("", css)
    base, at_rules, i, n = [], [], 0, len(css)
    while i < n:
        at = css.find("@", i)
        # Consume any plain rules before the next at-rule.
        segment_end = at if at != -1 else n
        for m in _RULE_RE.finditer(css, i, segment_end):
            sel, decls = m.group(1).strip(), m.group(2).strip()
            if sel and decls:
                base.append((sel, decls))
        if at == -1:
            break
        # Copy the at-rule with its brace-balanced body verbatim.
        brace = css.find("{", at)
        if brace == -1:
            at_rules.append(css[at:].strip())
            break
        depth, j = 0, brace
        while j < n:
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        at_rules.append(css[at:j].strip())
        i = j
    return base, "\n".join(at_rules)


def _parse_decls(decls: str) -> dict:
    out = {}
    for part in decls.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            k, v = k.strip().lower(), v.strip()
            if k:
                out[k] = v
    return out


def _selector_specificity(sel: str) -> int:
    return 100 * sel.count("#") + 10 * sel.count(".") + 1


def _matches(tag: str, attrs: str, sel: str) -> bool:
    """Does a simple selector match an element? Supports ``tag``, ``.class``, ``#id`` and
    ``tag.class`` / ``tag#id`` — the selectors our block set actually uses."""
    m = re.match(r"^([a-zA-Z0-9]*)((?:[.#][A-Za-z0-9_-]+)*)$", sel)
    if not m:
        return False
    want_tag, rest = m.group(1).lower(), m.group(2)
    if want_tag and want_tag != tag.lower():
        return False
    class_attr = ""
    cm = re.search(r'class\s*=\s*"([^"]*)"', attrs)
    if cm:
        class_attr = cm.group(1)
    id_attr = ""
    im = re.search(r'id\s*=\s*"([^"]*)"', attrs)
    if im:
        id_attr = im.group(1)
    classes = set(class_attr.split())
    for tok in re.findall(r"[.#][A-Za-z0-9_-]+", rest):
        if tok[0] == "." and tok[1:] not in classes:
            return False
        if tok[0] == "#" and tok[1:] != id_attr:
            return False
    return True


def inline_css(html: str) -> str:
    """Premailer-style pass: inline base ``<style>`` rules onto matching elements; keep
    ``@media`` at-rules in a single head ``<style>``. Existing inline ``style=""`` wins over
    a stylesheet declaration (author intent is explicit); among stylesheet rules, higher
    specificity then later source order wins — standard cascade, applied statically."""
    blocks = _STYLE_BLOCK_RE.findall(html)
    if not blocks:
        return html
    html = _STYLE_BLOCK_RE.sub("", html)

    all_base, all_at = [], []
    for css in blocks:
        base, at_rules = _split_stylesheet(css)
        all_base.extend(base)
        if at_rules:
            all_at.append(at_rules)

    # Expand comma groups into (specificity, order, selector, decls-dict) rules.
    rules = []
    for order, (sel_group, decls) in enumerate(all_base):
        parsed = _parse_decls(decls)
        for sel in sel_group.split(","):
            sel = sel.strip()
            if sel:
                rules.append((_selector_specificity(sel), order, sel, parsed))
    rules.sort(key=lambda r: (r[0], r[1]))  # apply low→high so later/high win on merge

    def _rewrite(m):
        tag, attrs, closing = m.group(1), m.group(2), m.group(3)
        merged = {}
        for _spec, _order, sel, decls in rules:
            if _matches(tag, attrs, sel):
                merged.update(decls)
        if not merged:
            return m.group(0)
        existing = ""
        sm = re.search(r'(\s)style\s*=\s*"([^"]*)"', attrs)
        if sm:
            existing = sm.group(2)
            attrs = attrs[: sm.start()] + attrs[sm.end():]
        existing_decls = _parse_decls(existing)
        final = {**merged, **existing_decls}  # inline attribute wins
        style_str = "; ".join(f"{k}: {v}" for k, v in final.items())
        sep = "" if (not attrs or attrs.endswith(" ")) else " "
        return f"<{tag}{attrs}{sep}style=\"{style_str}\"{(' ' + closing) if closing else ''}>".replace(
            "  ", " "
        )

    html = _TAG_RE.sub(_rewrite, html)

    if all_at:
        head_style = "<style>\n" + "\n".join(all_at) + "\n</style>"
        if "</head>" in html:
            html = html.replace("</head>", head_style + "\n</head>", 1)
        else:
            html = head_style + html
    return html


# ------------------------------------------------------------------ block body render

# A merge field inside a block setting is a personalisation token, e.g. a Text block whose
# body is "Hi {{ contact.name }}". String settings are rendered through the recipient context
# once (non-autoescaping — the values are author content, emitted via `| safe` in templates
# that opt into rich HTML). A token referencing a missing attribute renders empty, never errors.
_merge_env = install_translation_global(untrusted_environment(autoescape=False))


def _merge_fields(settings: dict, context: dict) -> dict:
    if not context.get("contact") and not context.get("record"):
        return settings  # no recipient (test/preview) — leave tokens verbatim
    out = {}
    for key, value in settings.items():
        if isinstance(value, str) and "{{" in value:
            try:
                out[key] = _merge_env.from_string(value).render(**context)
            except Exception:
                out[key] = value
        else:
            out[key] = value
    return out


def render_body(blocks: list, templates: dict, context: dict, *, preview: bool = False) -> str:
    """Render the ordered block tree (``Campaign.body_arch``) to a single body HTML string.

    ``blocks``    — list of ``{"template_identifier": str, "settings_data": {...}}`` (the
                    self-contained builder document; email has no per-section child records).
    ``templates`` — ``{block_identifier: (jinja_template_str, default_settings_dict)}``.
    ``context``   — merge context (the recipient record etc.) exposed to every block so a
                    block can use ``{{ contact.name }}``.
    ``preview``   — wrap each block in ``data-block-index`` for the editor iframe (Phase 2);
                    inert in a real inbox and never emitted in the final send.

    A block whose identifier is unknown (e.g. its module was uninstalled) is skipped rather
    than crashing the whole render — a missing block must not break a send.
    """
    parts = []
    for index, block in enumerate(blocks or []):
        identifier = (block or {}).get("template_identifier")
        entry = templates.get(identifier)
        if not entry:
            continue
        template_str, default_settings = entry
        settings = {**(default_settings or {}), **((block or {}).get("settings_data") or {})}
        settings = _merge_fields(settings, context)
        try:
            rendered = block_jinja_env.from_string(template_str).render(settings=settings, **context)
        except Exception as exc:  # a bad block must not sink the whole email
            rendered = f"<!-- block {escape(str(identifier))} failed: {escape(str(exc))} -->"
        if preview:
            rendered = (
                f'<div data-block-index="{index}" data-block-identifier="{escape(str(identifier))}">'
                f"{rendered}</div>"
            )
        parts.append(rendered)
    return "\n".join(parts)


# ------------------------------------------------------------------ skeleton + assembly

# Responsive + reset rules that stay in <head> (media queries can't be inlined; the base
# reset is inlined onto the body table by inline_css). Mobile clients honour @media; the
# rest fall back to the fixed 600px table gracefully.
_HEAD_STYLE = """
<style>
  body { margin: 0; padding: 0; width: 100% !important; }
  table { border-collapse: collapse; }
  img { border: 0; outline: none; text-decoration: none; -ms-interpolation-mode: bicubic; }
  a { color: var(--brand-primary); }
  .ff-body { background-color: var(--brand-bg); }
  .ff-container { width: 600px; max-width: 600px; }
  /* Container goes fluid as soon as the viewport is narrower than the 600px design (a
     constrained preview pane, a narrow window) — this only reflows width, it must NOT
     stack columns, or a desktop-width preview would collapse every multi-column block. */
  @media only screen and (max-width: 620px) {
    .ff-container { width: 100% !important; }
    .ff-pad { padding-left: 20px !important; padding-right: 20px !important; }
  }
  /* Columns stack only at genuine phone widths, well below the 600px content width. */
  @media only screen and (max-width: 480px) {
    .ff-col { display: block !important; width: 100% !important; }
  }
</style>
""".strip()

_SKELETON = """<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<meta http-equiv="X-UA-Compatible" content="IE=edge"/>
<meta name="color-scheme" content="light dark"/>
<title>{title}</title>
{head_style}
</head>
<body class="ff-body" style="margin:0; padding:0; font-family: var(--brand-font); color: var(--brand-text);">
<div style="display:none; max-height:0; overflow:hidden; opacity:0;">{preheader}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="ff-body">
<tr><td align="center" style="padding: 24px 12px;">
<table role="presentation" cellpadding="0" cellspacing="0" class="ff-container" style="width:600px; max-width:600px; background-color: var(--brand-surface); border-radius: var(--brand-radius); overflow:hidden;">
<tr><td>
{body}
</td></tr>
</table>
{footer}
</td></tr>
</table>
</body>
</html>"""

# Editor-only overlay: hover/selected outlines on blocks, and a message bridge so the builder
# updates a single block in place (no iframe reload → no flicker) and reflects click-to-select.
# Injected AFTER the CSS inliner so its hover/class selectors aren't flattened into inline styles.
_EDITOR_STYLE = """
<style>
  [data-block-index]{ cursor: pointer; }
  [data-block-index]:hover{ outline: 2px dotted #cbd5e1; outline-offset: -2px; }
  [data-block-index].ff-selected{ outline: 2px dotted #94a3b8; outline-offset: -2px; }
</style>""".strip()

_EDITOR_SCRIPT = """
<script>
(function(){
  function node(el){ while(el && !(el.getAttribute && el.getAttribute('data-block-index')!==null)) el=el.parentElement; return el; }
  function blockAt(i){ return document.querySelector('[data-block-index="'+i+'"]'); }
  function indexOf(el){ return parseInt(el.getAttribute('data-block-index'),10); }
  document.addEventListener('click', function(e){
    var el = node(e.target);
    if(el){ e.preventDefault(); parent.postMessage({ff:'select', index: indexOf(el)}, '*'); }
  }, true);
  // Scroll sync: while the reader scrolls, report the block under a line 30% down the viewport
  // (at the very bottom, the last block in view, which may never reach that line) so the
  // builder's list follows the preview. Only on scroll — never on load — and never for a scroll
  // the builder asked for, or a reload would steal the selection back to the first block.
  var quietUntil = 0, reported = null, timer = null;
  function inView(){
    var blocks = document.querySelectorAll('[data-block-index]'), h = window.innerHeight, pick = null;
    var atBottom = window.scrollY + h >= document.documentElement.scrollHeight - 2;
    for(var k=0;k<blocks.length;k++){
      var r = blocks[k].getBoundingClientRect();
      if(atBottom){ if(r.top < h && r.bottom > 0) pick = blocks[k]; }
      else if(r.top <= h*0.3 && r.bottom > h*0.3){ pick = blocks[k]; break; }
    }
    return pick;
  }
  window.addEventListener('scroll', function(){
    clearTimeout(timer);
    timer = setTimeout(function(){
      if(Date.now() < quietUntil) return;
      var el = inView(); if(!el) return;
      var i = indexOf(el);
      if(i !== reported){ reported = i; parent.postMessage({ff:'in-view', index: i}, '*'); }
    }, 80);
  }, {passive:true});
  window.addEventListener('message', function(e){
    // Only the editor that frames this preview: any window holding a reference to the app can
    // post here, and `block-update` writes HTML.
    if(window.parent === window || e.source !== window.parent) return;
    var d = e.data || {};
    if(d.ff==='block-update'){ var el=blockAt(d.index); if(el) el.innerHTML=d.html; }
    else if(d.ff==='select'){
      document.querySelectorAll('.ff-selected').forEach(function(x){ x.classList.remove('ff-selected'); });
      var el=blockAt(d.index); if(el) el.classList.add('ff-selected');
      if(el && d.scroll){
        quietUntil = Date.now() + 1000; reported = d.index;
        el.scrollIntoView({behavior: d.instant ? 'instant' : 'smooth', block: 'start'});
      }
    }
  });
})();
</script>""".strip()

_FOOTER = """
<table role="presentation" cellpadding="0" cellspacing="0" class="ff-container" style="width:600px; max-width:600px;">
<tr><td class="ff-pad" style="padding: 16px 30px; text-align:center; font-family: var(--brand-font); font-size:12px; line-height:18px; color: var(--brand-muted);">
{address}
<br/>
<a href="{unsubscribe_url}" style="color: var(--brand-muted); text-decoration:underline;">Unsubscribe</a>{browser}
</td></tr>
</table>
""".strip()


def assemble_email(
    body_html: str,
    *,
    subject: str,
    preview_text: str = "",
    unsubscribe_url: str = "#unsubscribe",
    view_in_browser_url: str | None = None,
    address: str = "",
    brand: dict | None = None,
    inline: bool = True,
    editor: bool = False,
) -> str:
    """Wrap a rendered block body in the email skeleton (preheader + 600px table + footer),
    resolve brand ``var()`` tokens, and (for the final send) inline the CSS.

    ``unsubscribe_url`` and the optional "view in browser" link are injected by the wrapper
    here — never hand-placed by the user — so every send carries a working one-click
    unsubscribe. ``inline=False`` keeps the ``<style>`` blocks intact for the live builder
    preview (the editor iframe can render them); ``inline=True`` produces the sent HTML."""
    tokens = {**DEFAULT_BRAND, **(brand or {})}
    browser = ""
    if view_in_browser_url:
        browser = (
            f'&nbsp;&middot;&nbsp;<a href="{view_in_browser_url}" '
            f'style="color: var(--brand-muted); text-decoration:underline;">View in browser</a>'
        )
    footer = _FOOTER.format(unsubscribe_url=unsubscribe_url, browser=browser, address=escape(address or ""))
    body_slot = f'<div id="ff-blocks">{body_html or ""}</div>' if editor else (body_html or "")
    html = _SKELETON.format(
        title=escape(subject or ""),
        head_style=_HEAD_STYLE,
        preheader=escape(preview_text or ""),
        body=body_slot,
        footer=footer,
    )
    html = resolve_vars(html, tokens)
    if inline:
        html = inline_css(html)
    if editor:
        # Overlay + message bridge go in AFTER inlining so their hover/class selectors survive.
        html = html.replace("</head>", _EDITOR_STYLE + "</head>", 1)
        html = html.replace("</body>", _EDITOR_SCRIPT + "</body>", 1)
    return html
