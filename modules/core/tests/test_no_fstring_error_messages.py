# SPDX-License-Identifier: Apache-2.0
"""Guard: user-facing error messages must not be built with f-strings.

The i18n pipeline is keyed by the ENGLISH source text, so a message must be a static
template that the extractor can capture and the runtime can look up. An f-string bakes
its values in before anything can translate it, so `raise UserError(f"...{x}...")` is
never translatable. Dynamic messages must use the `t()` helper instead:

    raise UserError(t("You can return at most {qty} of {name}.", qty=q, name=n))

`t()` is synchronous, so this holds in both sync and async code — there's no excuse to
fall back to an f-string. This test scans (statically, no DB) every module + enterprise
file and fails if a Fullfinity error is raised with an f-string argument, so the
codebase can't regress after the sweep that converted them all.

The one exemption is `# i18n: diagnostic` on the raise: output aimed at whoever authored
the module (file paths, line numbers, CLI hints, a parser quoting itself) is not end-user
text and is deliberately never translated. Both gates below read that marker through
`has_diagnostic_marker`, the same function the extractor uses to decide what to collect —
one definition, so a marked raise cannot be excluded from the catalogue by one tool and
required to be in it by another.
"""

import ast
import glob
import os

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.translation import has_diagnostic_marker

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
ERROR_TYPES = {
    "UserError",
    "ValidationError",
    "AccessError",
    "MissingError",
    "InternalError",
    "ConfigurationError",
    "ORMError",
}


class TestNoFStringErrorMessages(TestCase):
    async def test_error_messages_are_not_fstrings(self):
        offenders = []
        files = glob.glob(os.path.join(REPO_ROOT, "fullfinity/modules/**/*.py"), recursive=True)
        files += glob.glob(os.path.join(REPO_ROOT, "fullfinity/enterprise/**/*.py"), recursive=True)
        for path in files:
            try:
                source = open(path, encoding="utf-8").read()
                tree = ast.parse(source)
            except Exception:
                continue
            lines = source.splitlines()
            rel = os.path.relpath(path, REPO_ROOT)
            for node in ast.walk(tree):
                # raise <FullfinityError>(f"...")
                if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    fn = node.exc.func
                    name = getattr(fn, "id", getattr(fn, "attr", None))
                    if name in ERROR_TYPES and node.exc.args and isinstance(node.exc.args[0], ast.JoinedStr):
                        # `# i18n: diagnostic` exempts it — the SAME marker the extractor
                        # reads, so a raise it keeps out of the catalogue is not then failed
                        # here for not being in it. See has_diagnostic_marker.
                        if not has_diagnostic_marker(node, lines):
                            offenders.append(f"{rel}:{node.lineno}")
                # {"notify": f"..."} — action-result toast strings must be translatable too
                elif isinstance(node, ast.Dict):
                    for k, v in zip(node.keys, node.values):
                        if isinstance(k, ast.Constant) and k.value == "notify" and isinstance(v, ast.JoinedStr):
                            offenders.append(f"{rel}:{v.lineno}")

        self.assertEqual(
            offenders,
            [],
            "User-facing errors and notify toasts must not use f-strings (untranslatable). "
            "Use the t() helper, e.g. raise UserError(t(\"...{x}...\", x=x)) or "
            "\"notify\": t(\"...{x}...\", x=x). Offending sites:\n  "
            + "\n  ".join(offenders),
        )

    async def test_error_messages_do_not_name_python_classes(self):
        """A user reads "Sales Order", not `SaleOrder` — and never `commitment_date`.

        `Model.__name__` in a message is the detectable half of that mistake (a field name
        interpolated from a variable isn't), so it's pinned here. Use `model_label(model)` /
        `field_label(model, name)` from `fullfinity.engine.fields`, which resolve
        `_verbose_name` / `description=` and fall back to readable text — never an identifier.
        """
        offenders = []
        files = glob.glob(os.path.join(REPO_ROOT, "fullfinity/modules/**/*.py"), recursive=True)
        files += glob.glob(os.path.join(REPO_ROOT, "fullfinity/enterprise/**/*.py"), recursive=True)
        for path in files:
            try:
                source = open(path, encoding="utf-8").read()
                tree = ast.parse(source)
            except Exception:
                continue
            lines = source.splitlines()
            rel = os.path.relpath(path, REPO_ROOT)
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)):
                    continue
                fn = node.exc.func
                name = getattr(fn, "id", getattr(fn, "attr", None))
                if name not in ERROR_TYPES:
                    continue
                # A developer-facing diagnostic SHOULD name the identifier — that is its
                # audience. Same marker, same meaning as above.
                if has_diagnostic_marker(node, lines):
                    continue
                for sub in ast.walk(node.exc):
                    if isinstance(sub, ast.Attribute) and sub.attr == "__name__":
                        offenders.append(f"{rel}:{node.lineno}")
                        break

        self.assertEqual(
            offenders,
            [],
            "User-facing errors must name a model's label, not its Python class name. "
            "Use model_label(model) / field_label(model, field_name). Offending sites:\n  "
            + "\n  ".join(offenders),
        )
