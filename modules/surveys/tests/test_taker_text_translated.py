# SPDX-License-Identifier: Apache-2.0
"""The survey-taking page speaks the respondent's language.

The taking island's buttons and messages (Start, Next, Submit, Download certificate…) were
bare English in the component, so no catalogue could reach them: a respondent reading the
survey in Arabic still pressed "Next" and "Submit". They go through `t()` now, which is what
the translation extractor collects.

Run: ./fullfinity-server -c config.yaml test --module surveys -k test_taker_text_translated
"""

from pathlib import Path

from fullfinity.engine.testing import TestCase


class TestTakerTextTranslated(TestCase):
    async def test_taker_labels_are_extracted_for_translation(self):
        from fullfinity.engine.translation import extract_module_strings

        strings = set(extract_module_strings(Path(__file__).resolve().parents[1]))
        for label in ("Start", "Back", "Next", "Submit", "All done!", "Passed", "Not passed",
                      "Download certificate", "Could not submit your response."):
            self.assertIn(label, strings)
