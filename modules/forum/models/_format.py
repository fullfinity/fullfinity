# SPDX-License-Identifier: Apache-2.0
"""How a member's post becomes HTML — escape first, then a small, closed set of markup.

A forum post is text a stranger typed, shown to every other visitor. So nothing a member
writes is ever trusted as HTML: the whole body is escaped BEFORE any formatting is applied,
and the formatting only ever wraps already-escaped text in tags this module writes itself.
There is no sanitizer to configure and no allow-list to keep current, because there is no
member-supplied markup left to sanitize by the time a tag is added.

The vocabulary is what people reach for in a support forum, in the spelling they already
know from chat tools:

    ```            fenced code block (verbatim, no formatting inside)
    `code`         inline code
    **bold**       *italic*
    > quote        quoted line(s)
    - item         bulleted list (also "* item")
    [text](url)    link — http(s) and mailto only
    https://…      bare links are linked automatically

Every link a member writes carries rel="nofollow ugc noopener" and opens in a new tab:
search engines must not read a member's link as the site's endorsement, which is the
whole incentive behind forum spam.

Module-level functions, not model methods, so they are callable from a compute over a
whole recordset, a route and a test alike.
"""

import html
import re

_FENCE = re.compile(r"^\s*```")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_MD_LINK = re.compile(r"\[([^\]\n]{1,300})\]\(((?:https?://|mailto:)[^\s)]{1,2000})\)")
_BARE_URL = re.compile(r"(?<![\w/\"'=])(https?://[^\s<]{2,2000})")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC = re.compile(r"(?<![\*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\*\w])")
_LIST_ITEM = re.compile(r"^\s*[-*]\s+(.*)$")
_QUOTE = re.compile(r"^\s*&gt;\s?(.*)$")
_TRAILING_PUNCT = ".,;:!?)"

_LINK_ATTRS = 'rel="nofollow ugc noopener" target="_blank"'


def _link(href, label):
    return f'<a href="{href}" {_LINK_ATTRS}>{label}</a>'


def _inline(escaped):
    """Inline markup over ONE line of already-escaped text."""
    slots = []

    def _stash(fragment):
        slots.append(fragment)
        return f"\x00{len(slots) - 1}\x00"

    # Code first, and stashed: nothing inside backticks is formatted or linked.
    escaped = _INLINE_CODE.sub(lambda m: _stash(f"<code>{m.group(1)}</code>"), escaped)
    escaped = _MD_LINK.sub(lambda m: _stash(_link(m.group(2), m.group(1))), escaped)

    def _bare(m):
        url = m.group(1)
        tail = ""
        while url and url[-1] in _TRAILING_PUNCT:
            tail = url[-1] + tail
            url = url[:-1]
        # An escaped entity at the end ("…&quot;") is punctuation too, not part of the URL.
        entity = re.search(r"&(?:quot|#x27|gt|lt);$", url)
        if entity:
            tail = url[entity.start():] + tail
            url = url[: entity.start()]
        return _stash(_link(url, url)) + tail

    escaped = _BARE_URL.sub(_bare, escaped)
    escaped = _BOLD.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC.sub(r"<em>\1</em>", escaped)
    return re.sub(r"\x00(\d+)\x00", lambda m: slots[int(m.group(1))], escaped)


def _paragraphs(lines):
    """Blocks (paragraphs, lists, quotes) from a run of escaped, non-code lines."""
    out = []
    para, items, quote = [], [], []

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(_inline(line) for line in para) + "</p>")
            para.clear()

    def flush_items():
        if items:
            out.append("<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + "</ul>")
            items.clear()

    def flush_quote():
        if quote:
            out.append("<blockquote>" + _paragraphs_inner(quote) + "</blockquote>")
            quote.clear()

    for line in lines:
        if not line.strip():
            flush_para(), flush_items(), flush_quote()
            continue
        q = _QUOTE.match(line)
        if q:
            flush_para(), flush_items()
            quote.append(q.group(1))
            continue
        li = _LIST_ITEM.match(line)
        if li:
            flush_para(), flush_quote()
            items.append(li.group(1))
            continue
        flush_items(), flush_quote()
        para.append(line.strip())
    flush_para(), flush_items(), flush_quote()
    return out


def _paragraphs_inner(lines):
    return "".join(_paragraphs(lines))


def render_post_html(text):
    """The safe HTML for a post body. Empty input gives an empty string."""
    if not text:
        return ""
    escaped = html.escape(str(text).replace("\r\n", "\n").replace("\r", "\n"), quote=True)
    blocks = []
    prose, code = [], None
    for line in escaped.split("\n"):
        if _FENCE.match(line):
            if code is None:
                blocks.extend(_paragraphs(prose))
                prose = []
                code = []
            else:
                blocks.append("<pre><code>" + "\n".join(code) + "</code></pre>")
                code = None
            continue
        if code is not None:
            code.append(line)
        else:
            prose.append(line)
    if code is not None:
        # An unclosed fence still shows as code — the member plainly meant it as code.
        blocks.append("<pre><code>" + "\n".join(code) + "</code></pre>")
    blocks.extend(_paragraphs(prose))
    return "\n".join(blocks)


def plain_excerpt(text, length=180):
    """A one-line, markup-free summary — for topic lists, meta descriptions and emails."""
    if not text:
        return ""
    flat = re.sub(r"```.*?(```|$)", " ", str(text), flags=re.DOTALL)
    flat = _MD_LINK.sub(r"\1", flat)
    flat = re.sub(r"[`*>#]", "", flat)
    flat = re.sub(r"^\s*-\s+", "", flat, flags=re.MULTILINE)
    flat = " ".join(flat.split())
    if len(flat) <= length:
        return flat
    cut = flat[:length].rsplit(" ", 1)[0]
    return cut.rstrip(",.;:") + "…"


def slugify(text):
    """A URL-safe slug: lowercase letters, digits and single hyphens."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:80].rstrip("-")
