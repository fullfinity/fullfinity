# SPDX-License-Identifier: Apache-2.0
"""What the developer docs show must be code that works and uses only the public surface.

Both failures here are silent. A doc example that assigns on the recordset inside a
calculation (`self.total = ...`) raises the moment a reader copies it — the docs home page
shipped one. A doc that teaches a private attribute (`record._ctx`) teaches third-party
developers to break the rule this project holds its own code to, and our own modules did
it in 36 places because there was no public way to read the context. Reading it is
`record.ctx` now; these pin that nothing goes back.
"""

import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _files(root, subdirs, suffixes, skip_tests=False):
    for sub in subdirs:
        base = os.path.join(root, sub)
        for dirpath, _dirnames, filenames in os.walk(base):
            if skip_tests and f"{os.sep}tests" in dirpath:
                continue
            if "node_modules" in dirpath:
                continue
            for name in filenames:
                if name.endswith(suffixes):
                    yield os.path.join(dirpath, name)


_PRIVATE_CONTEXT = re.compile(r"(?<![\w])\w+(?:\[\d+\])?\._ctx\b")
# Engine-private knobs a doc must never hand a reader.
_PRIVATE_KNOBS = re.compile(r"\b(_skip_defaults|_is_through_table|_original_data)\b|\._data\b")


class TestContextIsReadPublicly(TestCase):
    def test_no_module_reads_the_private_context(self):
        root = _repo_root()
        offenders = []
        for path in _files(
            root, ("fullfinity/modules", "fullfinity/enterprise", "custom"), (".py",), skip_tests=True
        ):
            for number, line in enumerate(open(path, encoding="utf-8"), 1):
                if _PRIVATE_CONTEXT.search(line):
                    offenders.append(f"{os.path.relpath(path, root)}:{number}")
        self.assertEqual(
            offenders, [], "read the caller's context as record.ctx; pass it with with_ctx(...)"
        )

    async def test_ctx_is_read_only_and_never_none(self):
        from fullfinity.engine.base import get_model

        contact = (await get_model("Contact").create(name="Ctx Reader"))[0]
        self.assertEqual(dict(contact.ctx), {})
        with self.assertRaises(TypeError):
            contact.ctx["from_sync"] = True  # pass context with with_ctx(...), not by writing


class TestDocExamples(TestCase):
    def _doc_files(self):
        return list(_files(_repo_root(), ("docs/src/content/docs",), (".md", ".mdx")))

    def test_docs_use_only_the_public_surface(self):
        root = _repo_root()
        offenders = []
        for path in self._doc_files():
            for number, line in enumerate(open(path, encoding="utf-8"), 1):
                if _PRIVATE_CONTEXT.search(line) or _PRIVATE_KNOBS.search(line):
                    offenders.append(f"{os.path.relpath(path, root)}:{number}: {line.strip()[:80]}")
        self.assertEqual(offenders, [], "a doc teaches an engine-private name")

    def test_calculation_examples_iterate_the_recordset(self):
        """`self` in a calculation is the RECORDSET: `self.x = ...` raises. Only an example
        that says so on the line itself (the deliberate counter-example) may show it."""
        root = _repo_root()
        offenders = []
        for path in self._doc_files():
            lines = open(path, encoding="utf-8").read().split("\n")
            for index, line in enumerate(lines):
                if "@Model.calculate(" not in line:
                    continue
                # The decorated def is the next code line; a decorator mentioned in prose
                # has none, and must not borrow the next function's body.
                body = index + 1
                while body < len(lines) and lines[body].strip().startswith("@"):
                    body += 1
                if body >= len(lines) or not re.match(r"\s*(async )?def ", lines[body]):
                    continue
                indent = len(lines[body]) - len(lines[body].lstrip())
                cursor = body + 1
                while cursor < len(lines) and (
                    not lines[cursor].strip()
                    or len(lines[cursor]) - len(lines[cursor].lstrip()) > indent
                ):
                    text = lines[cursor]
                    if re.match(r"\s*self\.\w+\s*=", text) and "raises" not in text:
                        offenders.append(f"{os.path.relpath(path, root)}:{cursor + 1}: {text.strip()[:80]}")
                    cursor += 1
        self.assertEqual(offenders, [], "a calculation example assigns on the recordset")
