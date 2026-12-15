# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The OpenAI provider, driven by a fake Responses client that answers in the SDK's own types.

The loop, the document reader and the thread reader are the same code whichever service
answers; what differs is the request the provider builds and how it reads the answer back. So
the agent is run for real against a fake `client.responses`, and the tests read what it was sent
— shapes taken from OpenAI's API reference (developers.openai.com/api/reference/resources/
responses): `instructions` as the system text, stateless `store=False`, function tools that are
not strict, `function_call` / `function_call_output` items, reasoning replayed in place.

The answers are the SDK's real pydantic types, not stand-ins, because the provider hands them
back to the browser with `model_dump` — a stand-in would pass where the real object would not.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k test_openai
"""
import json
from unittest import mock

import httpx2
import openai
from openai.types.responses import (
    Response,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseUsage,
)

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant import agent, extraction, providers
from fullfinity.engine.assistant.providers import OpenAIProvider


def _message(text, item_id="msg_1"):
    return ResponseOutputMessage(
        id=item_id, type="message", role="assistant", status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    )


def _refusal():
    return ResponseOutputMessage(
        id="msg_r", type="message", role="assistant", status="completed",
        content=[ResponseOutputRefusal(type="refusal", refusal="I can't help with that.")],
    )


def _call(name, arguments, call_id="call_1"):
    return ResponseFunctionToolCall(
        type="function_call", call_id=call_id, name=name, arguments=json.dumps(arguments),
        id=f"fc_{call_id}", status="completed",
    )


def _reasoning(encrypted="enc-1"):
    return ResponseReasoningItem(
        id="rs_1", type="reasoning", summary=[], encrypted_content=encrypted,
    )


def _usage(input_tokens=100, output_tokens=20, cached=0):
    return ResponseUsage.model_validate({
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": 0},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": input_tokens + output_tokens,
    })


def _response(output, status="completed", incomplete=None, usage=None, model="gpt-6.3-astra"):
    return Response.model_construct(
        id="resp_1", object="response", created_at=0, model=model,
        output=output, status=status,
        incomplete_details=SimpleIncomplete(incomplete) if incomplete else None,
        usage=usage or _usage(), parallel_tool_calls=True, tool_choice="auto", tools=[],
    )


class SimpleIncomplete:
    def __init__(self, reason):
        self.reason = reason


class _Event:
    def __init__(self, type, delta=None, response=None):
        self.type = type
        self.delta = delta
        self.response = response


class FakeStream:
    """What `client.responses.stream(...)` returns: an async context manager that iterates
    events and closes with `get_final_response()`."""

    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        async def events():
            yield _Event("response.created", response=self._response)
            for item in self._response.output:
                if item.type != "message":
                    continue
                for part in item.content:
                    if part.type == "output_text":
                        for word in part.text.split(" "):
                            yield _Event("response.output_text.delta", word + " ")
            yield _Event("response.completed")
        return events()

    async def get_final_response(self):
        return self._response


class FakeResponses:
    def __init__(self, answers, error=None):
        self._answers = list(answers)
        self._error = error
        self.requests = []

    def stream(self, **kwargs):
        self.requests.append(kwargs)
        if self._error is not None:
            raise self._error
        answer = self._answers.pop(0)
        # No tools offered means none can be called — a fake that ignored that would let a test
        # pass on behaviour the real API makes impossible.
        if "tools" not in kwargs:
            text = " ".join(p.text for i in answer.output if i.type == "message"
                            for p in i.content if p.type == "output_text")
            answer = _response([_message(text or "Here is what I found.")])
        return FakeStream(answer)

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._answers.pop(0)


class FakeClient:
    def __init__(self, answers=(), error=None):
        self.responses = FakeResponses(answers, error)


def _request():
    return httpx2.Request("POST", "https://api.openai.com/v1/responses")


def _status(cls, status, body=None, message="error"):
    return cls(message, response=httpx2.Response(status, request=_request()), body=body)


class OpenAITestCase(TestCase):
    def _provider(self, answers=(), error=None, **kwargs):
        self.client = FakeClient(answers, error)
        self.provider = OpenAIProvider(self.client, **kwargs)
        return self.provider


class TestTheLoopSpeaksResponses(OpenAITestCase):
    async def test_a_prose_answer_streams_back(self):
        provider = self._provider([_response([_message("There are 12 open tickets.")])])
        events = [e async for e in agent.answer_stream(provider, "How many open tickets?")]
        deltas = [e["delta"] for e in events if e["type"] == "text"]
        self.assertGreater(len(deltas), 1)
        self.assertEqual("".join(deltas).strip(), "There are 12 open tickets.")

    async def test_the_request_is_stateless_and_says_its_system_text(self):
        """`store` defaults to true — every response kept thirty days at OpenAI. A company
        choosing a provider did not agree to that."""
        provider = self._provider([_response([_message("ok")])])
        await agent.answer(provider, "anything")
        sent = self.client.responses.requests[0]
        self.assertIs(sent["store"], False)
        self.assertEqual(sent["instructions"], agent.SYSTEM)
        self.assertEqual(sent["model"], providers.OPENAI_MODEL_DEFAULT)
        self.assertGreaterEqual(sent["max_output_tokens"], 32000)

    async def test_tools_are_declared_flat_and_not_strict(self):
        """Strict is the Responses default and requires every property to be required — our
        tools take optional arguments, so strict mode would refuse them."""
        provider = self._provider([_response([_message("ok")])])
        await agent.answer(provider, "anything")
        tools = self.client.responses.requests[0]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {tool["name"] for tool in agent.TOOLS})
        for tool in tools:
            self.assertEqual(tool["type"], "function")
            self.assertIs(tool["strict"], False)
            self.assertIn("parameters", tool)

    async def test_a_tool_call_is_run_and_its_result_sent_back(self):
        provider = self._provider([
            _response([_call("list_models", {})]),
            _response([_message("Contacts and bills, among others.")]),
        ])
        result = await agent.answer(provider, "What can I ask about?")
        self.assertEqual(result["text"], "Contacts and bills, among others.")

        second = self.client.responses.requests[1]["input"]
        call = [item for item in second if item.get("type") == "function_call"][0]
        output = [item for item in second if item.get("type") == "function_call_output"][0]
        self.assertEqual(call["call_id"], "call_1")
        self.assertEqual(output["call_id"], "call_1")
        self.assertTrue(output["output"])

    async def test_a_refused_tool_call_says_so_in_its_result(self):
        """There is no error flag on a Responses tool result, so the words carry it."""
        provider = self._provider([
            _response([_call("get_model_schema", {"model": "NoSuchModel"})]),
            _response([_message("ok")]),
        ])
        await agent.answer(provider, "anything")
        output = [item for item in self.client.responses.requests[1]["input"]
                  if item.get("type") == "function_call_output"][0]
        self.assertTrue(output["output"].startswith("Error: "))

    async def test_the_reasoning_is_replayed_in_place(self):
        """Stateless reasoning comes back encrypted and must be sent back with the call it led
        to, in order — the reasoning guide: preserve every output item."""
        provider = self._provider([
            _response([_reasoning("enc-7"), _call("list_models", {})]),
            _response([_message("ok")]),
        ])
        await agent.answer(provider, "anything")
        second = self.client.responses.requests[1]["input"]
        kinds = [item.get("type") for item in second if item.get("type")]
        self.assertEqual(kinds[:3], ["reasoning", "function_call", "function_call_output"])
        reasoning = [item for item in second if item.get("type") == "reasoning"][0]
        self.assertEqual(reasoning["encrypted_content"], "enc-7")

    async def test_the_last_turn_offers_no_tools(self):
        """The last turn is asked with nothing to call at all, so it cannot call anything."""
        forever = [_response([_call("list_models", {}, f"call_{i}")])
                   for i in range(agent._MAX_TURNS - 1)]
        forever.append(_response([_message("Roughly 40,000.")]))
        provider = self._provider(forever)
        result = await agent.answer(provider, "what is our inventory worth?")
        self.assertIn("40,000", result["text"])
        self.assertNotIn("tools", self.client.responses.requests[-1])
        self.assertIn("tools", self.client.responses.requests[0])

    async def test_a_cut_off_turn_says_so_and_runs_nothing(self):
        provider = self._provider([
            _response([_message("The first half of"), _call("list_models", {})],
                      status="incomplete", incomplete="max_output_tokens"),
        ])
        result = await agent.answer(provider, "Explain everything")
        self.assertIn("cut off", result["text"])
        self.assertEqual(len(self.client.responses.requests), 1)

    async def test_a_refusal_is_a_readable_error(self):
        provider = self._provider([_response([_refusal()])])
        with self.assertRaises(UserError):
            await agent.answer(provider, "anything")

    async def test_usage_counts_cached_tokens_apart(self):
        """OpenAI counts cached tokens inside input_tokens, Anthropic apart; a usage figure must
        mean one thing whoever answered."""
        provider = self._provider([
            _response([_message("ok")], usage=_usage(input_tokens=1000, cached=800)),
        ])
        result = await agent.answer(provider, "anything")
        self.assertEqual(result["usage"]["input_tokens"], 200)
        self.assertEqual(result["usage"]["cache_read_input_tokens"], 800)

    async def test_the_conversation_survives_a_json_round_trip_and_names_its_writer(self):
        provider = self._provider([
            _response([_reasoning(), _call("list_models", {})]),
            _response([_message("Contacts and bills.")]),
        ])
        done = [e async for e in agent.answer_stream(provider, "anything") if e["type"] == "done"][0]
        carried = json.loads(json.dumps(done["messages"]))
        self.assertEqual(carried, done["messages"])
        self.assertEqual(carried["provider"], "OpenAI:gpt-6.3-astra")

        # …and it is accepted as the next question's history.
        provider = self._provider([_response([_message("Only Acme's.")])])
        [e async for e in agent.answer_stream(provider, "only Acme's", history=carried)]
        sent = self.client.responses.requests[0]["input"]
        self.assertEqual(sent[0], {"role": "user", "content": "anything"})


class TestDocumentsAndThreads(OpenAITestCase):
    async def _extract(self, mimetype):
        provider = self._provider([_response([_message('{"name": "Acme"}')])])

        async def _block(attachment):
            return {"type": "file", "mimetype": mimetype, "data": "QUJD", "filename": "bill.pdf"}

        with mock.patch.object(extraction, "_document_block", _block):
            return await extraction.extract(provider, None, "Contact", ["name"])

    async def test_a_pdf_goes_as_a_file_and_the_answer_is_held_to_the_schema(self):
        result = await self._extract("application/pdf")
        self.assertEqual(result["values"], {"name": "Acme"})
        sent = self.client.responses.requests[0]
        part = sent["input"][0]["content"][0]
        self.assertEqual(part["type"], "input_file")
        self.assertEqual(part["file_data"], "data:application/pdf;base64,QUJD")
        fmt = sent["text"]["format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertIs(fmt["strict"], True)
        self.assertEqual(fmt["schema"]["additionalProperties"], False)

    async def test_a_photo_goes_as_an_image(self):
        await self._extract("image/png")
        part = self.client.responses.requests[0]["input"][0]["content"][0]
        self.assertEqual(part, {"type": "input_image", "image_url": "data:image/png;base64,QUJD"})

    async def test_a_cut_off_read_is_refused_rather_than_half_parsed(self):
        provider = self._provider([
            _response([_message('{"name": "Ac')], status="incomplete", incomplete="max_output_tokens"),
        ])

        async def _block(attachment):
            return {"type": "text", "text": "a bill"}

        with mock.patch.object(extraction, "_document_block", _block):
            with self.assertRaises(UserError):
                await extraction.extract(provider, None, "Contact", ["name"])

    async def test_summaries_use_the_fast_model(self):
        provider = self._provider([_response([_message("A summary.")])])
        reply = await provider.complete(system="s", content="thread", max_tokens=100, fast=True)
        self.assertEqual(reply.text, "A summary.")
        self.assertEqual(self.client.responses.requests[0]["model"], providers.OPENAI_MODEL_FAST)



class TestAzureRunsOnlyTestedModels(OpenAITestCase):
    """An Azure deployment is a name the customer chose; the model behind it is checked on
    every reply, because the name says nothing and the deployment can be changed later."""

    def _azure(self, answers=(), error=None, fast_deployment=None):
        return self._provider(answers, error, kind=providers.AZURE_OPENAI, resource="contoso-ai",
                              deployment="answers", fast_deployment=fast_deployment)

    async def test_the_deployment_goes_where_the_model_does(self):
        provider = self._azure([_response([_message("Hi.")])])
        await provider.complete(system="s", content="q", max_tokens=100)
        self.assertEqual(self.client.responses.requests[0]["model"], "answers")

    async def test_summaries_use_the_fast_deployment_when_there_is_one(self):
        provider = self._azure([_response([_message("S.")], model=providers.OPENAI_MODEL_FAST)],
                               fast_deployment="summaries")
        await provider.complete(system="s", content="q", max_tokens=100, fast=True)
        self.assertEqual(self.client.responses.requests[0]["model"], "summaries")

    async def test_without_one_summaries_use_the_main_deployment(self):
        provider = self._azure([_response([_message("S.")])])
        await provider.complete(system="s", content="q", max_tokens=100, fast=True)
        self.assertEqual(self.client.responses.requests[0]["model"], "answers")

    async def test_a_dated_snapshot_of_the_tested_model_is_accepted(self):
        provider = self._azure([_response([_message("Hi.")],
                                          model=f"{providers.OPENAI_MODEL_DEFAULT}-2026-11-20")])
        reply = await provider.complete(system="s", content="q", max_tokens=100)
        self.assertEqual(reply.text, "Hi.")

    async def test_another_model_behind_the_deployment_is_refused(self):
        provider = self._azure([_response([_message("Hi.")], model="gpt-4o-2024-08-06")])
        with self.assertRaises(UserError) as caught:
            await provider.complete(system="s", content="q", max_tokens=100)
        said = str(caught.exception)
        self.assertIn("gpt-4o-2024-08-06", said)
        self.assertIn("answers", said)
        self.assertIn(providers.OPENAI_MODEL_DEFAULT, said)

    async def test_a_smaller_variant_is_not_the_tested_model(self):
        """`-mini` after the name is a different model, not a version of it."""
        provider = self._azure([_response([_message("Hi.")],
                                          model=f"{providers.OPENAI_MODEL_DEFAULT}-mini")])
        with self.assertRaises(UserError):
            await provider.complete(system="s", content="q", max_tokens=100)

    async def test_the_main_deployment_must_run_the_flagship(self):
        """The assistant and the document reader were tested on the flagship."""
        provider = self._azure([_response([_message("Hi.")], model=providers.OPENAI_MODEL_FAST)])
        with self.assertRaises(UserError):
            await provider.complete(system="s", content="q", max_tokens=100)

    async def test_an_untested_model_streams_nothing(self):
        """Refused at the first event, before a word of its answer is shown."""
        provider = self._azure([_response([_message("An untested answer.")], model="phi-9")])
        events = []
        with self.assertRaises(UserError):
            async for event in agent.answer_stream(provider, "q"):
                events.append(event)
        self.assertFalse([e for e in events if e.get("type") == "text"])

    async def test_the_probe_tries_both_deployments(self):
        provider = self._azure(
            [_response([_message("OK")], model=providers.OPENAI_MODEL_FAST),
             _response([_message("OK")], model="gpt-4o")],
            fast_deployment="summaries",
        )
        with self.assertRaises(UserError) as caught:
            await provider.probe()
        self.assertEqual([r["model"] for r in self.client.responses.requests],
                         ["summaries", "answers"])
        self.assertIn("“answers”", str(caught.exception))

    async def test_openai_itself_is_not_second_guessed(self):
        """At OpenAI the model is the one we asked for by name."""
        provider = self._provider([_response([_message("Hi.")], model="gpt-whatever")])
        reply = await provider.complete(system="s", content="q", max_tokens=100)
        self.assertEqual(reply.text, "Hi.")


class TestFailuresAreSaidPlainly(OpenAITestCase):
    async def _said(self, error, **kwargs):
        provider = self._provider(error=error, **kwargs)
        with self.assertRaises(UserError) as caught:
            await agent.answer(provider, "anything")
        return str(caught.exception)

    async def test_a_rejected_key_points_at_where_it_is_set(self):
        said = await self._said(_status(openai.AuthenticationError, 401,
                                        {"code": "invalid_api_key", "message": "Incorrect key"}))
        self.assertIn("OpenAI API key was rejected", said)
        self.assertIn("Integrations", said)
        self.assertNotIn("invalid_api_key", said)

    async def test_an_empty_account_says_so(self):
        said = await self._said(_status(openai.RateLimitError, 429,
                                        {"code": "insufficient_quota", "type": "insufficient_quota"}))
        self.assertIn("no credit", said)

    async def test_a_rate_limit_says_so(self):
        said = await self._said(_status(openai.RateLimitError, 429, {"code": "rate_limit_exceeded"}))
        self.assertIn("rate-limiting", said)

    async def test_a_retired_model_says_to_update(self):
        """The model is ours, so the only fix for a missing one is a newer release."""
        said = await self._said(_status(openai.NotFoundError, 404))
        self.assertIn(providers.OPENAI_MODEL_DEFAULT, said)
        self.assertIn("Update Fullfinity", said)

    async def test_a_missing_azure_deployment_is_named(self):
        said = await self._said(_status(openai.NotFoundError, 404), kind=providers.AZURE_OPENAI,
                                resource="contoso-ai", deployment="answers")
        self.assertIn("“answers”", said)
        self.assertIn("contoso-ai", said)

    async def test_a_refused_summary_names_the_fast_model_it_asked_for(self):
        provider = self._provider(error=_status(openai.NotFoundError, 404))
        with self.assertRaises(UserError) as caught:
            await provider.complete(system="s", content="thread", max_tokens=100, fast=True)
        self.assertIn(providers.OPENAI_MODEL_FAST, str(caught.exception))

    async def test_an_overlong_conversation_says_what_would_work(self):
        said = await self._said(_status(openai.BadRequestError, 400,
                                        {"code": "context_length_exceeded"}))
        self.assertIn("new question", said)

    async def test_a_timeout_says_so(self):
        said = await self._said(openai.APITimeoutError(request=_request()))
        self.assertIn("too long", said)

    async def test_an_outage_says_so(self):
        said = await self._said(_status(openai.InternalServerError, 500))
        self.assertIn("unavailable", said)

    async def test_an_unreachable_azure_resource_is_named(self):
        """A misspelt resource name is an address that does not resolve."""
        said = await self._said(
            openai.APIConnectionError(request=_request()),
            kind=providers.AZURE_OPENAI, resource="contoso-ai", deployment="answers",
        )
        self.assertIn("contoso-ai", said)
        self.assertIn("resource name", said)

    async def test_an_unexplained_refusal_keeps_its_traceback(self):
        """A 400 is more likely a request we built wrong than a setting."""
        provider = self._provider(error=_status(openai.BadRequestError, 400, message="bad param"))
        with self.assertRaises(openai.BadRequestError):
            await agent.answer(provider, "anything")

    async def test_a_real_bug_keeps_its_traceback(self):
        provider = self._provider(error=ValueError("ours"))
        with self.assertRaises(ValueError):
            await agent.answer(provider, "anything")


class TestTheClientIsPinned(TestCase):
    """What the OpenAI client is built WITH. The constructor is recorded, never run."""

    def _built_with(self, *args):
        recorded = {}

        def _record(**kwargs):
            recorded.update(kwargs)
            return object()

        with mock.patch("openai.AsyncOpenAI", side_effect=_record):
            provider = providers.build_provider(*args)
        return recorded, provider

    async def test_the_key_goes_to_openai_whatever_the_environment_says(self):
        """The SDK falls back to OPENAI_BASE_URL when no base URL is passed."""
        built, provider = self._built_with("OpenAI", "sk-test")
        self.assertEqual(built["base_url"], "https://api.openai.com/v1")
        self.assertEqual(built["api_key"], "sk-test")
        self.assertEqual(provider.label, "OpenAI")

    async def test_the_environment_names_no_organization(self):
        """OPENAI_ORG_ID / OPENAI_PROJECT_ID in the environment would otherwise send this
        company's requests under another organization."""
        built, _ = self._built_with("OpenAI", "sk-test")
        for header in ("OpenAI-Organization", "OpenAI-Project"):
            self.assertIsInstance(built["default_headers"][header], openai.Omit)

    async def test_retries_and_a_timeout_are_set(self):
        built, _ = self._built_with("OpenAI", "sk-test")
        self.assertGreaterEqual(built["max_retries"], 2)
        self.assertEqual(built["timeout"], providers.anthropic_client.REQUEST_TIMEOUT)

    async def test_azure_is_reached_at_the_named_resource_only(self):
        built, provider = self._built_with("Azure OpenAI", "az-key", " Contoso-AI ", " answers ")
        self.assertEqual(built["base_url"], "https://contoso-ai.openai.azure.com/openai/v1/")
        self.assertEqual(built["api_key"], "az-key")
        self.assertEqual(provider.label, "Azure OpenAI")
        self.assertEqual(provider.model_for(), "answers")
        self.assertEqual(provider.model_for(fast=True), "answers")

    async def test_an_azure_resource_cannot_be_an_address(self):
        """Typed as a URL or a host, the resource would be a way to send the key — and this
        server's requests — anywhere. Only a bare name is accepted."""
        for resource in ("https://contoso-ai.openai.azure.com/", "evil.example.com",
                         "localhost:11434", "169.254.169.254", "-bad", "a"):
            problem = providers.setup_problem("Azure OpenAI", "az-key", resource, "answers")
            self.assertIsNotNone(problem, resource)

    async def test_azure_needs_a_deployment(self):
        with self.assertRaises(UserError) as caught:
            providers.build_provider("Azure OpenAI", "az-key", "contoso-ai", None)
        self.assertIn(providers.OPENAI_MODEL_DEFAULT, str(caught.exception))

    async def test_there_is_no_provider_for_any_server(self):
        self.assertEqual(providers.PROVIDERS, ("Anthropic", "OpenAI", "Azure OpenAI"))

    async def test_incomplete_settings_build_nothing(self):
        with self.assertRaises(UserError):
            providers.build_provider("OpenAI", None)
