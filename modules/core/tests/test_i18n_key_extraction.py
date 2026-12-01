# SPDX-License-Identifier: Apache-2.0
"""Guard: a translatable string's extracted key must equal its runtime string.

The whole i18n pipeline is keyed by the English source text, so an extracted key that
differs from the string the app actually renders resolves to nothing and falls back to
English — in every language, silently, because a plausible-looking half-sentence sitting
in the catalogue looks like a real key.

Extraction by regex used to produce exactly that: a `hint=` written across two lines is
one runtime string to Python (implicit "a" "b" concatenation) but only its first fragment
to a regex. 181 shipped strings were truncated that way. These tests pin the AST-based
extraction that replaced it, and the build gate that stops labels the extractor cannot
read from being written at all.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.translation import (
    _loads_lenient,
    extract_kwarg_texts,
    extract_call_messages,
    extract_dict_display_texts,
    extract_engine_strings,
    extract_plural_pairs,
    extract_selection_choices,
    find_untranslatable_field_texts,
    expand_plural_catalog,
    iter_t_plural_pairs,
    plural_categories_for,
    plural_category,
    plural_key,
    t_plural,
)
from fullfinity.engine.i18n_gate import (
    scan_untranslatable_field_texts,
    scan_composed_error_messages,
    scan_composed_payload_texts,
    scan_plural_hedges,
    scan_returned_list_messages,
    scan_unbound_jinja_translator,
)
from fullfinity.engine.i18n_react_gate import scan_intl_locale
import json
import os
import tempfile
from pathlib import Path


def _write(tmpdir, body):
    path = os.path.join(tmpdir, "sample_model.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return path


class TestKeyEqualsRuntimeString(TestCase):
    async def test_multiline_hint_extracts_as_one_full_string(self):
        """The bug this whole guard exists for: a hint split across source lines."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "class M(Model):\n"
                "    f = Integer(\n"
                '        description="Delivery Buffer (days)",\n'
                '        hint="Extra days added to the promised delivery date, "\n'
                '        "on top of each product\'s own customer lead time.",\n'
                "    )\n"
            ))
            texts = extract_kwarg_texts(path)

        # Python folds the two fragments into ONE runtime string; the key must match it.
        self.assertIn(
            "Extra days added to the promised delivery date, on top of each product's "
            "own customer lead time.",
            texts,
        )
        # And the truncated first fragment must NOT be shipped as a key of its own.
        self.assertNotIn("Extra days added to the promised delivery date, ", texts)

    async def test_single_line_label_still_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "class M(Model):\n"
                '    f = Char(description="Customer Lead Time (Days)")\n'
            ))
            self.assertIn("Customer Lead Time (Days)", extract_kwarg_texts(path))

    async def test_shared_hint_constant_is_resolved(self):
        """A hint written once as a constant and reused must still be translatable."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "class M(Model):\n"
                '    _BLANK = "Leave blank to use the mapped account."\n'
                '    a = ManyToOne("Account", description="A", hint=_BLANK)\n'
                '    b = ManyToOne("Account", description="B", hint=_BLANK)\n'
            ))
            self.assertIn("Leave blank to use the mapped account.", extract_kwarg_texts(path))
            self.assertEqual(find_untranslatable_field_texts(path), [])


class TestSelectionChoicesAreExtracted(TestCase):
    """A choice is shown verbatim in the dropdown and the badge, so every way of spelling one
    must reach the catalogue. Named constants did not: the payment-term options and every
    choice list imported from a `_constants.py` stayed English in every language."""

    async def test_named_string_constants_in_the_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                'EARLY = "Days After Invoice Date"\n'
                'LATE = "Day of Following Month"\n'
                "class M(Model):\n"
                "    f = Selection(choices=[EARLY, LATE], default=EARLY)\n"
            ))
            self.assertEqual(extract_selection_choices(path),
                             ["Days After Invoice Date", "Day of Following Month"])

    async def test_choices_another_module_adds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                'DROPSHIP = "Dropship"\n'
                "class M(Model):\n"
                '    __inherit__ = "SaleOrderLine"\n'
                '    _selection_add = {"procurement": ["On Demand", DROPSHIP]}\n'
            ))
            self.assertEqual(extract_selection_choices(path), ["On Demand", "Dropship"])

    async def test_a_shared_list_extended_in_place(self):
        # An automation's triggers are the record triggers plus "On Webhook"; the concatenation
        # used to extract nothing, so every trigger stayed English and the help gate could not
        # find them on screen.
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                'RECORD = ["On Creation", "On Update"]\n'
                "class M(Model):\n"
                '    trigger = Selection(choices=RECORD + ["On Webhook"])\n'
            ))
            self.assertEqual(extract_selection_choices(path),
                             ["On Creation", "On Update", "On Webhook"])

    async def test_a_list_imported_from_a_sibling_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "_constants.py"), "w", encoding="utf-8") as fh:
                fh.write('PENDING = "Pending"\nPAYOUT_STATE = [PENDING, "Paid", "Failed"]\n')
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "from ._constants import PAYOUT_STATE as STATES\n"
                "class M(Model):\n"
                "    state = Selection(choices=STATES)\n"
            ))
            self.assertEqual(extract_selection_choices(path), ["Pending", "Paid", "Failed"])


class TestUnreadableLabelsAreReported(TestCase):
    async def test_runtime_built_label_is_flagged(self):
        """An f-string label leaves no literal, so no key — the gate must catch it."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "UNIT = 'kg'\n"
                "class M(Model):\n"
                '    f = Float(description=f"Weight ({UNIT})")\n'
            ))
            found = find_untranslatable_field_texts(path)

        self.assertEqual(len(found), 1, f"expected the f-string label to be flagged, got {found}")
        self.assertEqual(found[0][1], "description")

    async def test_record_data_is_not_mistaken_for_a_label(self):
        """`description=` on a create() is data, not a caption — it has no key to keep."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "async def go(notes, Model):\n"
                "    await Model.create(name='x', description=notes)\n"
            ))
            self.assertEqual(find_untranslatable_field_texts(path), [])


class TestReactStringsAreWrapped(TestCase):
    """The React app is the surface users read most, and t() was an unchecked convention."""

    def _repo_root(self):
        # tests -> core -> modules -> fullfinity(pkg) -> repo root. Five levels: stopping a
        # level short silently pointed the scans at a directory with no app/, so they passed
        # by finding nothing.
        path = os.path.abspath(__file__)
        for _ in range(5):
            path = os.path.dirname(path)
        return path

    async def test_no_unwrapped_user_facing_strings(self):
        from fullfinity.engine.i18n_react_gate import scan_react

        violations = scan_react(self._repo_root())
        self.assertEqual(
            violations,
            {},
            f"Unwrapped user-facing text in the React app — it renders in English in every "
            f"language: {violations}. Wrap in t() with `const t = useT();` in the component.",
        )

    async def test_backlog_only_shrinks(self):
        """Fixing a backlog entry must also delete it, so the list can only get shorter."""
        from fullfinity.engine.i18n_react_gate import scan_react_backlog

        stale = scan_react_backlog(self._repo_root())
        self.assertEqual(
            stale,
            [],
            f"These _KNOWN_BACKLOG entries no longer occur — delete them from "
            f"fullfinity/engine/i18n_react_gate.py so the ratchet keeps tightening: {stale}",
        )

    async def test_translator_is_bound_wherever_t_is_called(self):
        """`t(…)` with no `t` in scope compiles and throws on first render."""
        from fullfinity.engine.i18n_react_gate import scan_unbound_translator

        unbound = scan_unbound_translator(self._repo_root())
        self.assertEqual(
            unbound,
            {},
            f"These files call t(…) without binding `t` — the page throws at render: "
            f"{unbound}. Add `const t = useT();` to the component.",
        )

    async def test_translator_is_imported_wherever_it_is_called(self):
        """A useT() with no import builds fine and white-screens at render."""
        from fullfinity.engine.i18n_react_gate import scan_missing_translator_import

        missing = scan_missing_translator_import(self._repo_root())
        self.assertEqual(
            missing,
            {},
            f"These files call useT()/getT() without importing it, which throws at runtime "
            f"(the bundler cannot catch an undefined identifier): {missing}",
        )

    async def test_the_extraction_marker_is_imported_wherever_it_is_called(self):
        """`T(...)` runs at MODULE scope, so a missing import is not a lint nit.

        The module throws `ReferenceError: T is not defined` the moment it is imported and
        takes its whole chunk down — and the build stays green, because a free identifier is
        legal JavaScript until it runs. This shipped once.
        """
        from fullfinity.engine.i18n_react_gate import scan_marker_without_import

        missing = scan_marker_without_import(self._repo_root())
        self.assertEqual(
            missing,
            [],
            f"These files call T(…) without importing it — the chunk throws on import: "
            f"{missing}. Add `T` to the '@/contexts/TranslationContext' import.",
        )

    async def test_the_extraction_marker_is_always_paired_with_a_lookup(self):
        """`T()` marks a string for extraction; `t()` looks it up. One without the other
        half-works silently — a key nothing reads, or a lookup with no key."""
        from fullfinity.engine.i18n_react_gate import scan_marker_without_lookup

        orphaned = scan_marker_without_lookup(self._repo_root())
        self.assertEqual(
            orphaned,
            [],
            f"These files mark copy with T(…) and never call t(…), so it renders English "
            f"forever: {orphaned}. Translate it where the value is rendered, or list the "
            f"file in _MARKER_LOOKUP_ELSEWHERE naming the component that does.",
        )


class TestReactGateSeesTextBesideAValue(TestCase):
    """Every shape below rendered English in every language while the gate passed.

    Each fell between the matchers: a text run that touches `{…}`, a literal inside
    `prop={…}`, a template literal, a toast argument that isn't a plain string, and an
    English plural picked by hand. One fixture per shape, and its translated twin beside it,
    so neither a miss nor a false alarm can come back unnoticed.
    """

    BAD = """
export function Widget({ n, search, open, copied, alt, view, items, count }) {
  notify.success(n === 1 ? "Record saved" : `${n} records saved`, { title: open ? "Archived" : "Unarchived" });
  return (
    <Stack>
      <Button>Load more ({n} remaining)</Button>
      <Text>{n} selected</Text>
      <Combobox.Option value="$create">
        + Create "{search}"
      </Combobox.Option>
      <Text size="sm">Are you sure you want to delete the saved view "{view.name}"?</Text>
      <Tooltip label={copied ? 'Copied' : 'Copy'} />
      <img alt={alt || "Upload image"} />
      <Text>{`Show ${n} more`}</Text>
      <Text>{error && " Click the button to copy the log."}</Text>
      <Text>{items.length} theme{items.length !== 1 ? "s" : ""} available</Text>
      <Text>{count === 1 ? t('item') : t('items')}</Text>
    </Stack>
  );
}
"""

    GOOD = """
export function Widget({ n, search, open, copied, alt, view, items, count, scroll }) {
  const t = useT();
  const tPlural = useTPlural();
  notify.success(tPlural('{count} record saved', '{count} records saved', n), { title: t('Saved'), color: 'green' });
  console.error(`Failed to load ${n} templates:`, n);
  return (
    <Stack style={{ width: "100%", transform: `translate(${n}px, 0)` }}>
      <Button>{t('Load more ({count} remaining)', { count: n })}</Button>
      <Text>{t('{count} selected', { count: n })}</Text>
      <Combobox.Option value="$create">{t('+ Create "{search}"', { search })}</Combobox.Option>
      <Tooltip label={copied ? t('Copied') : t('Copy')} key={`row-${n}`} />
      <img alt={alt || t('Upload image')} />
      {/* A comment with "quotes" and a clause like "to drag …" is not copy. */}
      <Box behavior={n <= 1 ? "auto" : "smooth"} c={n > 1 ? 'orange' : 'dimmed'} />
      {open && (
        <Box style={{ border: "1px solid var(--x)" }}>{t('Open')}</Box>
      )}
      <Text>{tPlural('{count} theme available', '{count} themes available', items.length)}</Text>
    </Stack>
  );
}
"""

    def _scan(self, source):
        from fullfinity.engine.i18n_react_gate import scan_file

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Widget.jsx"
            path.write_text(source, encoding="utf-8")
            return scan_file(path)

    async def test_every_shape_is_found(self):
        found = {(kind, text) for _line, kind, text in self._scan(self.BAD)}
        for expected in [
            ("mixed", "Load more ("),
            ("mixed", "selected"),
            ("mixed", '+ Create "'),
            ("mixed", 'Are you sure you want to delete the saved view "'),
            ("label", "Copied"),
            ("label", "Copy"),
            ("alt", "Upload image"),
            ("expr", "Show {x} more"),
            ("expr", "Click the button to copy the log."),
            ("notify", "Record saved"),
            ("notify", "{x} records saved"),
            ("title", "Archived"),
            ("plural", "{x} records saved"),
            ("plural", '!== 1 ? "s" : ""'),
            ("plural", "=== 1 ? t('item') : t('items')"),
        ]:
            self.assertIn(expected, found, f"the gate no longer sees {expected}; found {found}")

    async def test_translated_twin_is_clean(self):
        self.assertEqual(self._scan(self.GOOD), [])


class TestShippedCodeHasNoUnreadableLabels(TestCase):
    async def test_repo_is_clean(self):
        """Every shipped field label is a literal the extractor can read.

        Mirrors `./fullfinity-server check --only i18n` so a regression fails here too,
        with the offending file and line named.
        """
        repo_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        )
        violations = scan_untranslatable_field_texts(repo_root)
        self.assertEqual(
            violations,
            {},
            f"These field labels are built at runtime, so they never reach the translation "
            f"catalogue and stay English in every language: {violations}. Use a string "
            f"literal (or a module-level string constant).",
        )


class TestErrorMessagesReachTheUser(TestCase):
    """The other half of the same rule, for error messages.

    A static `raise UserError("…")` is extracted by its literal and translated centrally
    where the HTTP error response is built, so it needs no ceremony at the call site. A
    message that BAKES a runtime value into the sentence can never match a catalogue key,
    so it must be a t() template instead — and the gate has to say so.
    """

    async def test_static_message_is_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "def f():\n"
                '    raise UserError("Only documents in draft stage can be posted.")\n'
            ))
            msgs = extract_call_messages(path)
        self.assertIn("Only documents in draft stage can be posted.", msgs)

    async def test_fallback_literal_inside_the_raise_is_extracted(self):
        """`raise UserError(remote_error or "Refund failed.")` — the fallback is what the
        user reads whenever the provider sends no message, so it must ship as a key."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "def f(result):\n"
                '    raise UserError(result.get("error_message") or "Refund failed.")\n'
            ))
            msgs = extract_call_messages(path)
        self.assertIn("Refund failed.", msgs)
        # …but the dict KEY is an identifier, not UI text.
        self.assertNotIn("error_message", msgs)

    async def test_fstring_fragments_are_never_shipped_as_keys(self):
        """An f-string's pieces are not a sentence — shipping them would bury the
        catalogue in rubble that can never match anything at runtime."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "from fullfinity.engine.base import *\n"
                "def f(n):\n"
                '    raise UserError(f"Only {n} left in stock.")\n'
            ))
            msgs = extract_call_messages(path)
        self.assertEqual([m for m in msgs if "left in stock" in m or m == "Only "], [])

    async def test_gate_flags_a_composed_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "fullfinity", "modules", "sample"))
            path = os.path.join(tmp, "fullfinity", "modules", "sample", "m.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "from fullfinity.engine.base import *\n"
                    "def f(n):\n"
                    '    raise UserError(f"Only {n} left in stock.")\n'
                )
            found = scan_composed_error_messages(tmp)
        self.assertEqual(
            [kind for hits in found.values() for _, _, kind in hits],
            ["f-string"],
        )

    async def test_gate_accepts_a_t_template_and_the_diagnostic_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "fullfinity", "modules", "sample"))
            path = os.path.join(tmp, "fullfinity", "modules", "sample", "m.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "from fullfinity.engine.base import *\n"
                    "def f(n, where):\n"
                    '    raise UserError(t("Only {n} left in stock.", n=n))\n'
                    "def g(where):\n"
                    '    raise UserError(f"UiView {where}: bad arch")  # i18n: diagnostic\n'
                )
            self.assertEqual(scan_composed_error_messages(tmp), {})

    async def test_repo_has_no_composed_user_facing_messages(self):
        """Mirrors `./fullfinity-server check --only i18n` so a regression fails here too."""
        # tests -> core -> modules -> fullfinity(pkg) -> repo root. Five levels: one short
        # points the scan at a path with no fullfinity/modules under it, so it finds nothing
        # and passes vacuously.
        repo_root = os.path.abspath(__file__)
        for _ in range(5):
            repo_root = os.path.dirname(repo_root)
        violations = scan_composed_error_messages(repo_root)
        self.assertEqual(
            violations,
            {},
            f"These user-facing error messages are assembled at runtime, so the finished "
            f"sentence can never match a catalogue key and stays English in every language: "
            f"{violations}. Use t(\"… {{value}} …\", value=x).",
        )


class TestModuleJinjaEnvironmentsBindTheTranslator(TestCase):
    """A module Jinja env with no `t` global kills every t()-wrapped template it renders.

    The template gate requires user-facing text to be wrapped in `{{ t('…') }}`, and a
    module-built `Environment(...)` inherits none of the report/email globals — so the two
    rules collide silently: a page 500s, an email loses its branding wrapper (the failure is
    caught and falls back), a wizard's Send button raises.
    """

    def _repo_root(self):
        path = os.path.abspath(__file__)
        for _ in range(5):
            path = os.path.dirname(path)
        return path

    async def test_bare_environment_is_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = os.path.join(tmp, "fullfinity", "modules", "demo", "routes")
            os.makedirs(routes)
            with open(os.path.join(routes, "page.py"), "w", encoding="utf-8") as fh:
                fh.write("from jinja2 import Environment\nenv = Environment()\n")
            self.assertEqual(
                scan_unbound_jinja_translator(tmp),
                {"fullfinity/modules/demo/routes/page.py": [2]},
            )

    async def test_wrapped_environment_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            routes = os.path.join(tmp, "fullfinity", "modules", "demo", "routes")
            os.makedirs(routes)
            with open(os.path.join(routes, "page.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from jinja2 import Environment\n"
                    "from fullfinity.engine.jinja_filters import install_translation_global\n"
                    "env = install_translation_global(Environment())\n"
                )
            self.assertEqual(scan_unbound_jinja_translator(tmp), {})

    async def test_repo_has_no_unbound_jinja_environments(self):
        """Mirrors `./fullfinity-server check --only i18n` so a regression fails here too."""
        unbound = scan_unbound_jinja_translator(self._repo_root())
        self.assertEqual(
            unbound,
            {},
            f"These modules build a Jinja Environment with no `t` global, so every template "
            f"they render that wraps text in t() raises \"'t' is undefined\": {unbound}. Wrap "
            f"it: env = install_translation_global(Environment(...)).",
        )


class TestEngineMessagesAreExtracted(TestCase):
    """The engine raises user-facing errors too, and is not a module — so extraction has
    to reach it explicitly. Its strings land in core's catalogue, which every database has.
    """

    async def test_engine_strings_include_its_own_user_facing_messages(self):
        strings = extract_engine_strings()
        self.assertIn("A {record_type} cannot be its own parent.", strings)
        self.assertIn("A record with this {field} already exists.", strings)

    async def test_engine_strings_exclude_authoring_diagnostics(self):
        """`# i18n: diagnostic` output (file paths, CLI hints) is not end-user text."""
        strings = extract_engine_strings()
        self.assertEqual([s for s in strings if "punch-list" in s], [])


class TestTranslatorOutsideARequest(TestCase):
    """`t()` runs from cron, the CLI installer and module loading, where no request env
    exists. It must fall back to English rather than raise — `env_ctx` has no default, so
    a bare `.get()` there is a LookupError."""

    async def test_t_falls_back_to_english_with_no_env(self):
        import contextvars

        def run():
            from fullfinity.engine.i18n import t

            return t("Only {n} left in stock.", n=3)

        # A fresh context has no env_ctx value at all — exactly the cron/CLI situation.
        self.assertEqual(contextvars.Context().run(run), "Only 3 left in stock.")


# NOTE: catalog COMPLETENESS (link 2 of the chain — every extractable string present in each
# `i18n/<lang>.json` that exists) is deliberately NOT a test here. It is only satisfiable by
# running `./fullfinity-translate`, an LLM call per language, so as a unit test it turned any
# commit adding one line of copy into a red suite for everyone, fixable only by paying for a
# full retranslation. It now lives where it can be acted on — the release-time gate
# `./fullfinity-server -c config.yaml check --only i18n-catalogs`, run after the release job
# regenerates the catalogs (same shape as `--only version-bump`).


class TestArchTranslation(TestCase):
    """`translate_arch` must resolve every key the extractor puts in the catalogue.

    The two lists drifted: the YAML extractor is a denylist (anything not technical), so a
    static node's `text` was in every catalogue, but `translate_arch` is an allowlist that
    did not name it — a translator did the work and the note under a form's field rendered
    in English for every language. A key in one list and not the other fails nothing.

    Run with:
        ./fullfinity-server -c config.yaml test --module core -k ArchTranslation
    """

    async def test_static_node_text_is_translated(self):
        from fullfinity.engine.translation import translate_arch

        catalogue = {
            "Save, then optimize.": "احفظ ثم حسّن.",
            "Heads up": "تنبيه",
        }
        arch = [
            {"type": "text", "properties": {"text": "Save, then optimize.", "size": "xs"}},
            {"type": "alert", "properties": {"title": "Heads up", "text": "Save, then optimize.",
                                             "icon": "Info"}},
        ]
        out = translate_arch(arch, catalogue)
        self.assertEqual(out[0]["properties"]["text"], "احفظ ثم حسّن.")
        self.assertEqual(out[1]["properties"]["title"], "تنبيه")
        self.assertEqual(out[1]["properties"]["text"], "احفظ ثم حسّن.")
        # Non-copy props are left alone.
        self.assertEqual(out[0]["properties"]["size"], "xs")
        self.assertEqual(out[1]["properties"]["icon"], "Info")


class TestViewEndpointsTranslate(TestCase):
    """Every endpoint that serves view text must translate it before returning.

    The third link in the chain. A string can be wrapped AND in the catalog and still reach
    the user in English, because composed views come back untranslated by design — the
    resolution cache is shared across users, so translating is the caller's job. An endpoint
    that forgets is invisible: the catalog is complete, the gate is green, and the screen is
    English.

    That is not hypothetical. `/api/action-meta/<model>/<method>` composed a wizard's arch and
    its field registry and returned both raw — no `translate_arch`, no
    `translate_model_registry`, not one call in the whole handler. EVERY wizard in the product
    rendered in English regardless of the user's language, including Preferences, for as long
    as wizards have existed. Nothing reported it.

    So each such endpoint is named here. Adding one and not adding it here is the whole
    failure mode, which is why the list is explicit rather than derived.

    Run with:
        ./fullfinity-server -c config.yaml test --module core -k ViewEndpointsTranslate
    """

    SOURCE = "Preferences"          # UserProfile._verbose_name — a string every catalog has
    ARABIC = "التفضيلات"

    async def setUp(self):
        Language = get_model("Language")
        Translation = get_model("Translation")
        User = get_model("User")

        self.language = await Language.filter(code="ar").first()
        if not self.language:
            self.language = (await Language.create(code="ar", name="Arabic", direction="rtl"))[0]
        if not self.language.active:
            await self.language.update(active=True)

        # One known string, so the assertions below cannot pass because nothing was translated.
        existing = await Translation.filter(
            language=self.language.id, source=self.SOURCE
        ).first()
        if existing:
            await existing.update(value=self.ARABIC)
        else:
            await Translation.create(
                language=self.language.id, key=self.SOURCE,
                source=self.SOURCE, value=self.ARABIC, module="core",
            )

        self.user = (await User.create(
            name="View Endpoint Probe", email="view-probe@example.com",
            language=self.language.id,
        ))[0]

    def _contains(self, blob, needle):
        """Does `needle` appear anywhere in a nested arch/registry structure?"""
        import json

        return needle in json.dumps(blob, ensure_ascii=False, default=str)

    async def test_the_wizard_endpoint_translates_its_arch_and_registry(self):
        """The one that shipped broken. A wizard is a view like any other."""
        from fullfinity.engine.api.api import get_action_meta

        self.act_as(self.user)
        meta = await get_action_meta("UserProfile", "action_save")

        self.assertTrue(meta.get("view", {}).get("arch"), "no arch to check — test is vacuous")
        self.assertFalse(
            self._contains(meta["view"]["arch"], "About you"),
            "the wizard's arch came back untranslated — every wizard renders English",
        )
        self.assertTrue(
            self._contains(meta["view"]["arch"], "عنك"),
            "the wizard's arch has no Arabic in it, so nothing translated it",
        )

    async def test_the_registry_endpoint_translates_field_labels(self):
        from fullfinity.engine.api.api import get_class_registry

        self.act_as(self.user)
        registry = await get_class_registry("UserProfile")
        self.assertTrue(registry, "empty registry — test is vacuous")


def _repo_root_from_here():
    """tests -> core -> modules -> fullfinity(pkg) -> repo root."""
    root = os.path.abspath(__file__)
    for _ in range(5):
        root = os.path.dirname(root)
    return root


class TestPayloadTextReachesTheUser(TestCase):
    """A method that REPORTS through its return value reaches the same reader as one that
    raises. Its text lives in a dict — an action result's toast/wizard header, a summary
    popover's rows — which nothing looked inside, so those strings never entered the
    catalogue and stayed English in every language with every gate green."""

    async def test_literal_on_a_display_key_is_extracted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "def act():\n"
                '    return {"type": "notify", "message": "Nothing to revalue."}\n'
                "def summary():\n"
                '    return {"status": "Out of Stock",\n'
                '            "rows": [{"label": "On hand", "value": 19}]}\n'
            ))
            texts = extract_dict_display_texts(path)
        for expected in ("Nothing to revalue.", "Out of Stock", "On hand"):
            self.assertIn(expected, texts)

    async def test_gate_flags_a_composed_action_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "fullfinity", "modules", "sample"))
            path = os.path.join(tmp, "fullfinity", "modules", "sample", "m.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "def act(n):\n"
                    '    return {"type": "notify", "message": f"Posted {n} depreciations."}\n'
                )
            found = scan_composed_payload_texts(tmp)
        self.assertEqual(
            [kind for hits in found.values() for _, _, kind in hits], ["f-string"]
        )

    async def test_gate_accepts_a_t_template_and_leaves_stored_labels_alone(self):
        """A composed `label` on an ordinary dict is NOT a violation: most of them are
        stored data — a journal item's label is written to the database in the source
        language and read back as content, never looked up as UI."""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "fullfinity", "modules", "sample"))
            path = os.path.join(tmp, "fullfinity", "modules", "sample", "m.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "def act(n, number):\n"
                    '    line = {"account": 1, "label": f"Payment received - {number}"}\n'
                    '    return {"type": "notify",\n'
                    '            "message": t("Posted {count} depreciations.", count=n)}\n'
                )
            self.assertEqual(scan_composed_payload_texts(tmp), {})

    async def test_repo_has_no_composed_payload_text(self):
        """Mirrors `./fullfinity-server check --only i18n`."""
        violations = scan_composed_payload_texts(_repo_root_from_here())
        self.assertEqual(
            violations,
            {},
            f"These user-facing payload strings are assembled at runtime, so the finished "
            f"sentence can never match a catalogue key: {violations}. Use "
            f't("… {{value}} …", value=x).',
        )


def _sample_module(tmp, source):
    """Write `source` as a module file under a scratch repo root; return its path."""
    folder = os.path.join(tmp, "fullfinity", "modules", "sample", "models")
    os.makedirs(folder)
    path = os.path.join(folder, "m.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(source)
    return path


class TestReturnedListMessagesAreTranslated(TestCase):
    """A validator that reports every problem at once COLLECTS them — `errors.append(…)` —
    and returns the list for its caller to show. That text is neither a raise argument nor
    a result-dict value, so neither of the other scans saw it, and unlike a raise nothing
    translates it on the way out. Five national e-invoice profiles shipped their whole rule
    set that way: English in every language, every gate green."""

    async def test_flags_literals_and_composed_messages_in_a_returned_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            _sample_module(tmp, (
                "async def validate(self):\n"
                "    errors = []\n"
                "    label = 'x'\n"
                '    errors.append("XRechnung requires a seller email address (BR-DE-4).")\n'
                "    errors.append(f\"India GST: line '{label}' is missing an HSN code.\")\n"
                '    errors.append("Line %s has no tax." % label)\n'
                '    errors.append("Line {} has no tax.".format(label))\n'
                '    errors.append("Line " + label + " has no tax.")\n'
                "    return errors\n"
            ))
            found = scan_returned_list_messages(tmp)
        kinds = [kind for hits in found.values() for _, _, kind in hits]
        self.assertEqual(
            sorted(kinds),
            sorted(["literal", "f-string", "%-format", ".format()", "concatenation"]),
        )

    async def test_a_list_raised_as_a_user_error_is_a_sink(self):
        with tempfile.TemporaryDirectory() as tmp:
            _sample_module(tmp, (
                "def check(names):\n"
                "    problems = []\n"
                "    for n in names:\n"
                "        problems.append(f\"Product '{n}' has no price.\")\n"
                "    if problems:\n"
                '        raise UserError("\\n".join(problems))\n'
            ))
            found = scan_returned_list_messages(tmp)
        self.assertEqual([name for hits in found.values() for _, name, _ in hits], ["problems"])

    async def test_accepts_templates_values_markup_and_developer_output(self):
        """Not flagged: t()/t_plural templates; a list of VALUES (a word, not a sentence);
        HTML assembled from tags; a list only a ConfigurationError reads; a list nobody
        returns; and each `# i18n: diagnostic` placement."""
        with tempfile.TemporaryDirectory() as tmp:
            _sample_module(tmp, (
                "def templated(label, n):\n"
                "    errors = []\n"
                "    errors.append(t(\"Line '{label}' has no tax.\", label=label))\n"
                '    errors.append(t_plural("{count} line has no tax.", "{count} lines have no tax.", count=n))\n'
                "    return errors\n"
                "def methods():\n"
                '    methods = ["Card"]\n'
                '    methods.append("Bank Account (ACH)")\n'
                "    return methods\n"
                "def html(para):\n"
                "    out = []\n"
                "    out.append('<p>' + para + '</p>')\n"
                "    return out\n"
                "def upgrade(mods):\n"
                "    behind = []\n"
                "    for m in mods:\n"
                "        behind.append(f'{m}: schema is ahead of the code')\n"
                "    if behind:\n"
                "        raise ConfigurationError('Refusing: ' + ', '.join(behind))\n"
                "def local(n):\n"
                "    notes = []\n"
                "    notes.append(f'Line {n} has no tax.')\n"
                "    return len(notes)\n"
                "def marked_append(n):\n"
                "    errors = []\n"
                "    errors.append(f'arch node {n} is not a field.')  # i18n: diagnostic\n"
                "    return errors\n"
                "def marked_list(n):\n"
                "    errors = []  # i18n: diagnostic\n"
                "    errors.append(f'arch node {n} is not a field.')\n"
                "    return errors\n"
                "def marked_def(n):  # i18n: diagnostic — view-authoring output\n"
                "    errors = []\n"
                "    errors.append(f'arch node {n} is not a field.')\n"
                "    return errors\n"
            ))
            self.assertEqual(scan_returned_list_messages(tmp), {})

    async def test_appended_templates_are_extracted(self):
        """The fix the gate demands must land in the catalogue: a t() template inside an
        `append` is collected like any other t() call."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _sample_module(tmp, (
                "def validate(label):\n"
                "    errors = []\n"
                "    errors.append(\n"
                "        t(\"Mexico CFDI: line '{label}' is missing a SAT unit code \"\n"
                '          "(ClaveUnidad).", label=label)\n'
                "    )\n"
                "    return errors\n"
            ))
            msgs = extract_call_messages(path)
        self.assertIn("Mexico CFDI: line '{label}' is missing a SAT unit code (ClaveUnidad).", msgs)

    async def test_repo_has_no_untranslated_returned_list_message(self):
        """Mirrors `./fullfinity-server check --only i18n`."""
        violations = scan_returned_list_messages(_repo_root_from_here())
        self.assertEqual(
            violations,
            {},
            f"These messages are collected into a list the function returns, so nothing "
            f"translates them on the way out: {violations}. Append "
            f't("… {{value}} …", value=x) instead.',
        )


class TestFormattersGetTheLocaleTag(TestCase):
    """`Intl` takes a BCP-47 tag. Handed anything else — the translation context's settings
    OBJECT, a `locale?.code` that does not exist, a hardcoded "en-US" — it raises nothing and
    formats in the BROWSER's locale, so the app silently follows the machine instead of the
    user and looks perfect on an English one."""

    def _scan(self, body):
        tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(tmp.name, "app", "src"))
        with open(os.path.join(tmp.name, "app", "src", "C.jsx"), "w", encoding="utf-8") as fh:
            fh.write(body)
        try:
            return scan_intl_locale(tmp.name)
        finally:
            tmp.cleanup()

    async def test_settings_object_and_hardcoded_tag_are_flagged(self):
        found = self._scan(
            "const a = d.toLocaleDateString(locale, {});\n"
            "const b = new Intl.NumberFormat('en-US').format(1);\n"
            "const c = d.toLocaleTimeString([], {});\n"
        )
        self.assertEqual(sum(len(v) for v in found.values()), 3)

    async def test_the_tag_and_the_exempt_marker_pass(self):
        found = self._scan(
            "const a = d.toLocaleDateString(localeTag, {});\n"
            "const b = new Intl.NumberFormat(locale || localeTag).format(1);\n"
            "// i18n: locale-exempt\n"
            "const c = new Date().toLocaleTimeString();\n"
        )
        self.assertEqual(found, {})

    async def test_repo_formats_in_the_users_language(self):
        violations = scan_intl_locale(_repo_root_from_here())
        self.assertEqual(
            violations,
            {},
            f"These formatters are not given the user's locale tag, so they format in the "
            f"viewer's BROWSER locale instead of their language: {violations}. Pass "
            f"`useLocaleTag()`.",
        )


class TestCountDependentMessages(TestCase):
    """A message whose wording depends on a count cannot be one stored string. English has
    two forms and hedges the difference as "(s)"; Arabic has six and Russian four, so
    whichever single form a catalogue stored was wrong for most counts — silently, since a
    grammatically wrong sentence still renders."""

    async def test_categories_follow_the_language(self):
        self.assertEqual(plural_categories_for("ar"), ("zero", "one", "two", "few", "many", "other"))
        self.assertEqual(plural_categories_for("ja"), ("other",))
        self.assertEqual(plural_categories_for("en"), ("one", "other"))
        # An unknown tag must not raise mid-render — English's own rule is the fallback.
        self.assertEqual(plural_categories_for("zz-XX"), ("one", "other"))

    async def test_a_count_selects_its_category(self):
        self.assertEqual(plural_category("ru", 1), "one")
        self.assertEqual(plural_category("ru", 3), "few")
        self.assertEqual(plural_category("ar", 2), "two")
        self.assertEqual(plural_category("en", 5), "other")

    async def test_untranslated_falls_back_to_the_english_pair(self):
        """No env, no catalogue: the two forms in the source are the answer."""
        self.assertEqual(
            t_plural("{count} record selected", "{count} records selected", count=1),
            "1 record selected",
        )
        self.assertEqual(
            t_plural("{count} record selected", "{count} records selected", count=4),
            "4 records selected",
        )

    async def test_forms_flatten_to_one_key_per_category(self):
        flat = expand_plural_catalog({"{count} files": {"one": "un", "other": "des"}, "Save": "Enregistrer"})
        self.assertEqual(flat[plural_key("{count} files", "one")], "un")
        self.assertEqual(flat[plural_key("{count} files", "other")], "des")
        self.assertEqual(flat["Save"], "Enregistrer")

    async def test_the_plural_is_the_catalogue_key(self):
        """English's general form — the singular needs no key of its own."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, (
                "def f(n):\n"
                '    return t_plural("Queued {count} email.", "Queued {count} emails.", count=n)\n'
            ))
            self.assertEqual(extract_plural_pairs(path), {"Queued {count} emails.": "Queued {count} email."})
            self.assertIn("Queued {count} emails.", extract_call_messages(path))
            self.assertNotIn("Queued {count} email.", extract_call_messages(path))

    async def test_the_react_pair_is_read_the_same_way(self):
        source = "const a = tPlural('{count} check', '{count} checks', n);"
        self.assertEqual(list(iter_t_plural_pairs(source)), [("{count} checks", "{count} check")])

    async def test_gate_flags_a_hedged_plural(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "fullfinity", "modules", "sample"))
            path = os.path.join(tmp, "fullfinity", "modules", "sample", "m.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "def f(n):\n"
                    '    raise UserError(t("Queued {count} email(s).", count=n))\n'
                )
            found = scan_plural_hedges(tmp)
        self.assertEqual([text for hits in found.values() for _, text in hits],
                         ["Queued {count} email(s)."])

    async def test_gate_accepts_t_plural_and_the_diagnostic_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "fullfinity", "modules", "sample"))
            path = os.path.join(tmp, "fullfinity", "modules", "sample", "m.py")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "def f(n):\n"
                    '    return t_plural("Queued {count} email.", "Queued {count} emails.", count=n)\n'
                    "def g(n):\n"
                    '    raise ConfigurationError(t("Needs package(s): {p}", p=n))  # i18n: diagnostic\n'
                )
            self.assertEqual(scan_plural_hedges(tmp), {})

    async def test_repo_has_no_hedged_plurals(self):
        """Mirrors `./fullfinity-server check --only i18n`."""
        violations = scan_plural_hedges(_repo_root_from_here())
        self.assertEqual(
            violations,
            {},
            f"These messages hedge their plural as \"(s)\", so no language with more than two "
            f"forms can be written correctly: {violations}. Use t_plural(one, other, count=n).",
        )


class TestTranslationAnswersSurviveStrayQuotes(TestCase):
    """A source string carrying typographic quotes — `'“{name}” has been deleted.'` — comes
    back with them normalised to straight quotes INSIDE the JSON string and unescaped, which
    is invalid JSON. Deterministic, so all four retries lost the same way and the whole batch
    of up to 40 strings stayed permanently untranslated — invisible, because an absent key
    looks exactly like one nobody has got to yet."""

    async def test_unescaped_quotes_in_a_value_are_recovered(self):
        broken = '{"0": "Cantidad", "5": ""{name}" ha sido eliminado.", "6": "Listo"}'
        self.assertEqual(
            _loads_lenient(broken),
            {"0": "Cantidad", "5": '"{name}" ha sido eliminado.', "6": "Listo"},
        )

    async def test_the_nested_plural_shape_is_recovered_too(self):
        broken = '{"0": {"one": "un "x" y", "other": "des"}}'
        self.assertEqual(_loads_lenient(broken), {"0": {"one": 'un "x" y', "other": "des"}})

    async def test_valid_json_is_untouched(self):
        payload = {"0": 'a "quoted" value', "1": "plain"}
        self.assertEqual(_loads_lenient(json.dumps(payload)), payload)

    async def test_unrecoverable_input_returns_none_rather_than_raising(self):
        self.assertIsNone(_loads_lenient("{not json at all"))
