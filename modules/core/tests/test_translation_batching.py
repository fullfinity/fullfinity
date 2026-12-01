# SPDX-License-Identifier: Apache-2.0
"""A failed translation call must leave the string UNTRANSLATED, never English-as-done.

The whole pipeline is incremental: a run translates only the keys absent from
`i18n/<lang>.json`. That makes what happens on failure load-bearing. Writing the English
source in as the translation marks the key finished, so no later run ever revisits it —
one rate-limited call used to bake 40 strings into a language file permanently, and
nothing anywhere reported it. Omitting the key instead leaves it looking exactly like what
it is (not yet translated), so the next run picks it up and repeated runs converge.

These pin that contract, plus the two things that make a long unattended backfill viable:
batches bounded so a response cannot be truncated, and transient failures retried rather
than counted as permanent.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k TranslationBatch
"""

from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.testing import TestCase

from fullfinity.engine.translation import (
    _TRANSLATION_BATCH_CHARS,
    _TRANSLATION_BATCH_ITEMS,
    _translate_batch,
    _translation_batches,
)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    """Replays a scripted list of responses (or exceptions), recording call count."""

    def __init__(self, script):
        self._script = list(script)
        self.calls = 0

    async def post(self, *_args, **_kwargs):
        self.calls += 1
        item = self._script.pop(0) if self._script else self._script_exhausted()
        if isinstance(item, Exception):
            raise item
        return item

    def _script_exhausted(self):
        raise AssertionError("more calls than the test scripted")


def _anthropic_body(mapping):
    import json as _json

    return _FakeResponse(payload={"content": [{"text": _json.dumps(mapping)}]})


class TestTranslationBatching(TestCase):
    async def test_batches_are_bounded_by_item_count(self):
        items = [(f"k{i}", "x") for i in range(_TRANSLATION_BATCH_ITEMS * 2 + 5)]

        batches = list(_translation_batches(items))

        self.assertTrue(all(len(b) <= _TRANSLATION_BATCH_ITEMS for b in batches))
        self.assertEqual(sum(len(b) for b in batches), len(items))

    async def test_batches_are_bounded_by_characters_too(self):
        """Item count alone let a batch of long strings produce a response past the
        model's output ceiling — the JSON truncated mid-object and the batch was lost."""
        long_string = "y" * (_TRANSLATION_BATCH_CHARS // 2)
        items = [(f"k{i}", long_string) for i in range(6)]

        batches = list(_translation_batches(items))

        self.assertTrue(len(batches) > 1, "a long-string batch was not split by character budget")
        for batch in batches:
            self.assertLessEqual(
                sum(len(source) for _k, source in batch),
                _TRANSLATION_BATCH_CHARS + len(long_string),
            )

    async def test_no_string_is_dropped_by_batching(self):
        items = [(f"k{i}", "z" * (i * 37 % 400)) for i in range(200)]

        batched = [pair for batch in _translation_batches(items) for pair in batch]

        self.assertEqual(batched, items)


class TestTranslationBatchFailure(TestCase):
    BATCH = [("greeting", "Hello"), ("farewell", "Goodbye")]

    async def _run(self, script):
        client = _FakeClient(script)
        result = await _translate_batch(
            client, self.BATCH, "es", "Spanish", anthropic_key="k", openai_key=None
        )
        return client, result

    async def test_a_successful_batch_returns_the_translations(self):
        _client, result = await self._run([_anthropic_body({"0": "Hola", "1": "Adiós"})])

        self.assertEqual(result, {"greeting": "Hola", "farewell": "Adiós"})

    async def test_a_permanently_failing_batch_returns_none_not_english(self):
        """The headline contract. `None` means "no answer" — the caller then writes
        nothing for these keys, so they stay untranslated and get retried."""
        _client, result = await self._run([_FakeResponse(status_code=429)] * 8)

        self.assertIsNone(
            result,
            "a failed batch returned a value — if that value is the English source it is "
            "written as the translation and the string is never retried",
        )

    async def test_a_transient_failure_is_retried(self):
        client, result = await self._run(
            [
                _FakeResponse(status_code=529, headers={"retry-after": "0"}),
                _anthropic_body({"0": "Hola", "1": "Adiós"}),
            ]
        )

        self.assertEqual(client.calls, 2)
        self.assertEqual(result, {"greeting": "Hola", "farewell": "Adiós"})

    async def test_a_truncated_response_is_retried(self):
        """A response with no parseable JSON object is usually a clipped one — worth
        another attempt rather than losing the batch."""
        client, result = await self._run(
            [
                _FakeResponse(payload={"content": [{"text": '{"0": "Ho'}]}),
                _anthropic_body({"0": "Hola", "1": "Adiós"}),
            ]
        )

        self.assertEqual(client.calls, 2)
        self.assertEqual(result["greeting"], "Hola")

    async def test_an_unreadable_batch_is_split_so_the_readable_strings_get_through(self):
        """One string that breaks the model's JSON breaks it on every attempt, so the whole
        batch used to fail on every run, forever. The batch is split in halves until the
        failure narrows to the string causing it; the rest are translated."""
        from unittest.mock import patch

        async def _no_wait(*_a, **_k):
            return None

        unreadable = _FakeResponse(payload={"content": [{"text": "not json at all"}]})
        script = [unreadable] * 4               # the whole batch: every attempt unreadable
        script += [_anthropic_body({"0": "Hola"})]   # first half alone: fine
        script += [unreadable] * 4              # second half alone: still unreadable
        with patch("fullfinity.engine.translation.asyncio.sleep", _no_wait):
            client, result = await self._run(script)

        self.assertEqual(result, {"greeting": "Hola"})
        self.assertEqual(client.calls, 9)

    async def test_an_account_out_of_credit_aborts_the_run(self):
        """A billing stop is a plain 400 that every later batch gets too; failing them one by
        one spent hours producing nothing. It stops the run like a rejected key does."""
        out_of_credit = _FakeResponse(
            status_code=400,
            payload={"error": {"message": "Your credit balance is too low to access the Anthropic API."}},
        )
        client = _FakeClient([out_of_credit])
        from fullfinity.engine.exceptions import UserError

        with self.assertRaises(UserError):
            await _translate_batch(
                client, self.BATCH, "es", "Spanish", anthropic_key="k", openai_key=None
            )
        self.assertEqual(client.calls, 1)

    async def test_a_rejected_key_aborts_instead_of_failing_every_batch(self):
        """An expired key fails identically on every batch of every language. Raising
        stops the run; retrying would spend the whole backfill producing nothing and
        report success at the end."""
        client = _FakeClient([_FakeResponse(status_code=401)])

        with self.assertRaises(ConfigurationError):
            await _translate_batch(
                client, self.BATCH, "es", "Spanish", anthropic_key="bad", openai_key=None
            )

        self.assertEqual(client.calls, 1, "a rejected key was retried instead of aborting")

    async def test_a_key_the_model_dropped_is_omitted_not_filled_with_english(self):
        _client, result = await self._run([_anthropic_body({"0": "Hola"})])

        self.assertEqual(result, {"greeting": "Hola"})
        self.assertNotIn(
            "farewell", result, "a string the model skipped was filled in with its English source"
        )


class TestQuotedSourceStrings(TestCase):
    """Source strings containing quotes must not be able to break a batch.

    The prompt used to key its JSON on the English text, which made the MODEL responsible
    for re-escaping it. On every batch holding a string with a quote, backslash or newline
    the reply came back malformed ("Expecting ':' delimiter") and all 40 translations in
    it were discarded. 20 strings in the tree are like this, so the failure recurred on
    every run and never converged. Indices cannot be mis-escaped.
    """

    BATCH = [
        ('No {type} matching "{query}"', 'No {type} matching "{query}"'),
        ("Features|/features\nPricing|/pricing", "Features|/features\nPricing|/pricing"),
    ]

    async def test_a_quoted_source_round_trips(self):
        client = _FakeClient([_anthropic_body({"0": "لا يوجد", "1": "الميزات"})])

        result = await _translate_batch(
            client, self.BATCH, "ar", "Arabic", anthropic_key="k", openai_key=None
        )

        self.assertEqual(result[self.BATCH[0][0]], "لا يوجد")
        self.assertEqual(result[self.BATCH[1][0]], "الميزات")

    async def test_the_english_is_not_echoed_back_in_the_prompt_keys(self):
        """The source appears once (the array), never as a key the model must re-emit."""
        from fullfinity.engine.translation import _translation_prompt

        prompt = _translation_prompt(self.BATCH, "ar", "Arabic")

        self.assertIn("index", prompt.lower())
        self.assertEqual(
            prompt.count('No {type} matching'), 1,
            "the source is still sent twice — that is the doubled token cost and the "
            "escaping hazard this format removed",
        )

class TestPluralAnswersAreAcceptedWhole(TestCase):
    """A plural answer missing a form the language needs, or dropping a placeholder, used to
    be written into the catalogue, read back as done, and never asked for again."""

    async def test_a_partial_or_placeholder_dropping_answer_is_not_complete(self):
        from fullfinity.engine.translation import _plural_entry_complete

        pairs = {"Marked {count} payslips paid.": "Marked {count} payslip paid."}
        key = "Marked {count} payslips paid."
        # French needs one/many/other — an answer with only one/many is incomplete.
        self.assertFalse(_plural_entry_complete(
            key, {"one": "Marqué {count} bulletin payé.", "many": "{count} bulletins payés."}, pairs, "fr"))
        # Every form present, but "other" lost {count}.
        self.assertFalse(_plural_entry_complete(
            key, {"one": "1 bulletin payé.", "many": "{count} bulletins payés.",
                  "other": "Bulletins payés."}, pairs, "fr"))
        # Complete: "one" may spell the number; the rest keep {count}.
        self.assertTrue(_plural_entry_complete(
            key, {"one": "Un bulletin marqué payé.", "many": "{count} bulletins marqués payés.",
                  "other": "{count} bulletins marqués payés."}, pairs, "fr"))

    async def test_each_plural_message_carries_its_own_index(self):
        """Listed bare, the model numbered the messages from 1 and every answer landed on the
        next message. The forms all kept {count}, so nothing downstream could notice."""
        from unittest.mock import patch

        from fullfinity.engine import translation

        prompts = []

        async def _capture(prompt, *_a, **_k):
            prompts.append(prompt)
            return {}

        pairs = {"Revalued {count} balances.": "Revalued {count} balance.",
                 "Skipped {count} lines.": "Skipped {count} line."}
        with patch.object(translation, "_call_translation_model", _capture), \
                patch.object(translation, "_require_ai_provider", lambda: ("k", None)):
            await translation.translate_plurals_with_ai(pairs, "de", "German")

        self.assertIn('"index": "0"', prompts[0])
        self.assertIn('"index": "1"', prompts[0])


class TestOneScanPerRun(TestCase):
    """A run asks each module once per language; the module's strings are scanned once."""

    async def test_aliases_are_copied_not_translated(self):
        from fullfinity.engine.translation import _catalog_languages
        self.assertEqual(_catalog_languages(["de", "en-AU", "en-GB", "en-CA", "fr"]),
                         ["de", "en-GB", "fr"])

    async def test_a_module_is_scanned_once_for_every_language(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        import fullfinity.engine.translation as tr

        scans = []

        def scan(path):
            scans.append(path)
            return {"Hello": "Hello"}

        async def translate(items, *args, **kwargs):
            return {k: k for k in items}

        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(tr, "extract_module_strings", scan), \
                mock.patch.object(tr, "module_plural_pairs", lambda path: {}), \
                mock.patch.object(tr, "translate_strings_with_ai", translate), \
                mock.patch.object(tr, "get_modules_in_path",
                                  lambda path: [("demo", Path(root) / "demo")]):
            (Path(root) / "demo").mkdir()
            results, untranslated = await tr.translate_path(Path(root), ["de", "fr", "en-AU"])
            self.assertEqual(len(scans), 1)
            self.assertEqual(sorted(results), ["de", "fr"])
            self.assertEqual(untranslated, 0)
            self.assertTrue((Path(root) / "demo" / "i18n" / "fr.json").exists())


class TestExistingOnly(TestCase):
    """A release fills the catalogs a module ships and never starts a language for it."""

    async def test_only_languages_the_module_has_are_filled(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock
        import fullfinity.engine.translation as tr

        async def translate(items, *args, **kwargs):
            return {k: k for k in items}

        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(tr, "extract_module_strings", lambda path: {"Hello": "Hello"}), \
                mock.patch.object(tr, "module_plural_pairs", lambda path: {}), \
                mock.patch.object(tr, "translate_strings_with_ai", translate), \
                mock.patch.object(tr, "get_modules_in_path",
                                  lambda path: [("demo", Path(root) / "demo")]):
            i18n = Path(root) / "demo" / "i18n"
            i18n.mkdir(parents=True)
            (i18n / "de.json").write_text(json.dumps({}))
            await tr.translate_path(Path(root), ["de", "fr"], existing_only=True)
            self.assertEqual(json.loads((i18n / "de.json").read_text()), {"Hello": "Hello"})
            self.assertFalse((i18n / "fr.json").exists(), "a module without fr is not given one")
