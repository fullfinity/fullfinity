# SPDX-License-Identifier: Apache-2.0
"""Terms of art reach the translator, and cost nothing on the batches that don't use them.

`Post` shipped in Spanish as `Publicar` — "publish" — because a one-word label carries no
context and a general model renders it by its everyday meaning. Every longer phrase around
it came back correct. The glossary fixes that class of error, and because translation runs
are incremental (a key already in the file is never sent again) it has to be right on the
first pass or the wrong term is permanent.

Two properties matter and neither is obvious from reading the code:

* the glossary is attached PER BATCH, only where a term actually occurs — attaching all
  ~500 entries to every batch of every language would cost several times the translation;
* regenerating candidates never overwrites a reviewed gloss, or reviewing the file would
  be pointless work.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k Glossary
"""

from pathlib import Path

import yaml

from fullfinity.engine.testing import TestCase

from fullfinity.engine.i18n_glossary import (
    extract_candidate_terms,
    glossary_for_strings,
    glossary_prompt_section,
    load_glossary,
    write_candidate_glossary,
)
from fullfinity.engine.translation import _translation_prompt


class TestGlossaryMatching(TestCase):
    GLOSSARY = {
        "Post": "Record a journal entry to the ledger. NOT publish.",
        "Pick": "Take goods from storage. NOT choose.",
        "Lot": "A traceability batch.",
    }

    def test_only_terms_present_in_the_strings_are_returned(self):
        """The cost control. A batch about invoices must not carry warehouse vocabulary."""
        entries = glossary_for_strings(self.GLOSSARY, ["Post", "Post Entry", "Due Date"])

        self.assertEqual([t for t, _g in entries], ["Post"])

    def test_matching_is_word_bounded(self):
        """`Post` must not match `Postal Code` — a false match spends tokens on every
        batch containing an unrelated word and teaches the model a rule that doesn't apply."""
        self.assertEqual(glossary_for_strings(self.GLOSSARY, ["Postal Code"]), [])

    def test_matching_ignores_case_so_hints_match_too(self):
        entries = glossary_for_strings(self.GLOSSARY, ["You must post this entry first"])

        self.assertEqual([t for t, _g in entries], ["Post"])

    def test_an_empty_glossary_is_not_an_error(self):
        self.assertEqual(glossary_for_strings({}, ["Post"]), [])
        self.assertEqual(glossary_prompt_section([]), "")

    def test_no_matches_produces_no_prompt_section(self):
        """A batch with no terms of art must add zero characters to its prompt."""
        entries = glossary_for_strings(self.GLOSSARY, ["Save", "Cancel", "Delete"])

        self.assertEqual(glossary_prompt_section(entries), "")


class TestGlossaryReachesThePrompt(TestCase):
    GLOSSARY = {"Post": "Record a journal entry to the ledger. NOT publish."}

    def test_a_matching_term_and_its_gloss_are_in_the_prompt(self):
        prompt = _translation_prompt(
            [("Post", "Post")], "es", "Spanish", glossary=self.GLOSSARY
        )

        self.assertIn("Record a journal entry to the ledger", prompt)
        self.assertIn("NOT publish", prompt)

    def test_an_unrelated_batch_carries_no_glossary_text(self):
        with_glossary = _translation_prompt(
            [("Save", "Save")], "es", "Spanish", glossary=self.GLOSSARY
        )
        without = _translation_prompt([("Save", "Save")], "es", "Spanish", glossary=None)

        self.assertEqual(
            with_glossary,
            without,
            "an unrelated batch paid for glossary text — multiplied by every batch of "
            "every language, that is several times the cost of the translation",
        )

    def test_the_prompt_is_unchanged_when_no_glossary_is_configured(self):
        """A missing glossary file degrades to the previous behaviour, never an error."""
        prompt = _translation_prompt([("Post", "Post")], "es", "Spanish", glossary={})

        self.assertIn("Strings to translate:", prompt)
        self.assertNotIn("terms of art", prompt)


class TestGlossaryCandidateExtraction(TestCase):
    """Candidates come from `Selection` choices — the workflow vocabulary the codebase
    already declares — so the seed involves no guessing about what is a term of art."""

    def _module(self, tmp: Path, body: str) -> Path:
        models = tmp / "somemodule" / "models"
        models.mkdir(parents=True, exist_ok=True)
        (models / "thing.py").write_text(body, encoding="utf-8")
        return tmp

    async def test_selection_choices_are_extracted_with_their_declaration_count(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = self._module(
                Path(td),
                'state = Selection(choices=["Draft", "Posted"])\n'
                'other = Selection(choices=["Draft"])\n',
            )

            counts = extract_candidate_terms(root)

            self.assertEqual(counts.get("Draft"), 2)
            self.assertEqual(counts.get("Posted"), 1)

    async def test_placeholder_values_are_skipped(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = self._module(Path(td), 'x = Selection(choices=["None", "All", "Draft"])\n')

            counts = extract_candidate_terms(root)

            self.assertNotIn("None", counts)
            self.assertNotIn("All", counts)
            self.assertIn("Draft", counts)

    async def test_regenerating_never_overwrites_a_reviewed_gloss(self):
        """The file is reviewed by hand. A regeneration that clobbered that review would
        make reviewing it pointless, and the review is the expensive part."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            glossary_file = tmp / "g.yaml"
            glossary_file.write_text(
                yaml.safe_dump({"terms": {"Post": "MY REVIEWED GLOSS"}, "needs_gloss": {}}),
                encoding="utf-8",
            )
            root = self._module(tmp, 'x = Selection(choices=["Post", "Shipped"])\n')

            write_candidate_glossary(root, glossary_file)

            data = yaml.safe_load(glossary_file.read_text(encoding="utf-8"))
            self.assertEqual(data["terms"]["Post"], "MY REVIEWED GLOSS")
            self.assertIn("Shipped", data["needs_gloss"])
            self.assertNotIn("Post", data["needs_gloss"], "a reviewed term was re-queued")

    async def test_a_missing_glossary_file_loads_as_empty(self):
        self.assertEqual(load_glossary(Path("/nonexistent/glossary.yaml")), {})


class TestShippedGlossary(TestCase):
    """The committed file itself — a malformed one silently disables the feature."""

    async def test_the_shipped_glossary_parses_and_covers_the_known_failure(self):
        glossary = load_glossary()

        self.assertTrue(glossary, "the shipped glossary is empty or unparseable")
        self.assertIn("Post", glossary, "the term that shipped wrong in Spanish is not glossed")

    async def test_glosses_are_english_not_translations(self):
        """A glossary entry explains the term; it never dictates a target-language word.
        Putting a translation here would need reviewing in all 15 languages instead of one."""
        glossary = load_glossary()

        for term, gloss in glossary.items():
            self.assertTrue(gloss.strip(), f"{term} has an empty gloss")
            self.assertGreater(
                len(gloss.split()), 2, f"{term}'s gloss looks like a translation, not an explanation"
            )
