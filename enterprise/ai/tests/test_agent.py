# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The agent loop, driven by a fake client.

The loop is the part that is wrong until it is run: accumulating messages, formatting
tool results, deciding when to stop. Testing it against the live API would mean a test
that needs a key and costs money, which is a test nobody runs — so the client is faked
and the loop is exercised for real.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k agent
"""

import json
from types import SimpleNamespace

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant import agent
from fullfinity.engine.assistant.providers import AnthropicProvider


def _usage(input_tokens=10, output_tokens=5, cache_read=0):
    return SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_input_tokens=cache_read,
    )


def _text_block(text):
    return SimpleNamespace(type="text", text=text)


def _tool_block(name, arguments, block_id="toolu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=arguments, id=block_id)


def _sent_text(message):
    """The text of a message as the request carried it.

    The last message of every request is wrapped in blocks so a cache breakpoint can be
    attached to it, so a test that reads the content has to accept either shape.
    """
    content = message["content"]
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content)


def _text_of_blocks(response):
    return " ".join(b.text for b in response.content if b.type == "text")


def _response(content, stop_reason="end_turn", usage=None):
    return SimpleNamespace(content=content, stop_reason=stop_reason, usage=usage or _usage())


class FakeStream:
    """The shape `client.messages.stream(...)` returns: an async context manager whose
    `text_stream` yields deltas and whose `get_final_message()` closes the turn."""

    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def text_stream(self):
        async def deltas():
            for block in self._response.content:
                if block.type == "text":
                    # Split so the tests exercise accumulation rather than one whole
                    # string arriving at once, which is what really happens.
                    for word in block.text.split(" "):
                        yield word + " "
        return deltas()

    async def get_final_message(self):
        return self._response


class FakeClient:
    """Returns scripted responses and records what it was sent."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []
        self.messages = self

    def stream(self, **kwargs):
        self.requests.append(kwargs)
        response = self._responses.pop(0)
        # The API cannot return a tool call when tool_choice forbids one, and the loop
        # depends on that to land its final turn. A fake that ignored it would let a test
        # pass on behaviour the real API makes impossible.
        if kwargs.get("tool_choice") == {"type": "none"}:
            text = _text_of_blocks(response) or "Here is what I found."
            response = _response([_text_block(text)])
        return FakeStream(response)


class AgentTestCase(TestCase):
    """The agent is HANDED a client, so a test just builds a fake one and passes it.

    This used to monkeypatch `agent.get_client` and restore it in tearDown, because the agent
    reached for the credential itself. It no longer does — resolving the key is the app's job and
    the engine takes the client as an argument — which removes the patching entirely.
    """

    def _patch(self, responses):
        self._client = FakeClient(responses)
        # The real Anthropic adapter over a fake SDK client: what is under test is the loop AND
        # the requests the adapter builds from it.
        self._provider = AnthropicProvider(self._client)
        return self._client


class TestAnswering(AgentTestCase):
    async def test_a_prose_answer_comes_straight_back(self):
        self._patch([_response([_text_block("There are 12 open tickets.")])])
        result = await agent.answer(self._provider, "How many open tickets?")
        self.assertEqual(result["text"], "There are 12 open tickets.")
        self.assertIsNone(result["view"])

    async def test_a_tool_call_is_executed_and_fed_back(self):
        client = self._patch([
            _response([_tool_block("list_models", {})], stop_reason="tool_use"),
            _response([_text_block("Contacts and bills, among others.")]),
        ])
        result = await agent.answer(self._provider, "What can I ask about?")
        self.assertEqual(result["text"], "Contacts and bills, among others.")

        # The second request carries the assistant turn and the tool result, in order.
        second = client.requests[1]["messages"]
        self.assertEqual(second[1]["role"], "assistant")
        self.assertEqual(second[2]["content"][0]["type"], "tool_result")
        self.assertFalse(second[2]["content"][0]["is_error"])

    async def test_a_composed_view_is_returned_as_the_answer(self):
        """A set of records is answered by a view, not by rows typed into the reply."""
        self._patch([
            _response(
                [_tool_block("compose_view", {"model": "Contact", "view_type": "List"})],
                stop_reason="tool_use",
            ),
            _response([_text_block("Here they are.")]),
        ])
        result = await agent.answer(self._provider, "Show me the vendors")
        self.assertEqual(result["view"]["view_type"], "List")
        self.assertEqual(result["view"]["model"], "Contact")

    async def test_a_later_view_supersedes_an_earlier_one(self):
        """Refinement replaces what it refined rather than accumulating."""
        self._patch([
            _response(
                [_tool_block("compose_view", {"model": "Contact", "view_type": "List"})],
                stop_reason="tool_use",
            ),
            _response(
                [_tool_block("compose_view", {"model": "Contact", "view_type": "Kanban"}, "toolu_2")],
                stop_reason="tool_use",
            ),
            _response([_text_block("Updated.")]),
        ])
        result = await agent.answer(self._provider, "Show vendors, actually as a board")
        self.assertEqual(result["view"]["view_type"], "Kanban")


class TestReasoningTravels(AgentTestCase):
    """The model thinks before it calls a tool, and the API expects that reasoning back —
    signature and all — on the turn that carries the results. Dropping it threw away why the
    call was made, and on models that bind reasoning to the conversation, a history with
    blocks removed from the middle is refused outright."""

    def _thinking(self, signature="sig-1"):
        return SimpleNamespace(type="thinking", thinking="", signature=signature)

    async def test_the_reasoning_goes_back_with_the_tool_call(self):
        client = self._patch([
            _response([self._thinking(), _tool_block("list_models", {})], stop_reason="tool_use"),
            _response([_text_block("Contacts and bills.")]),
        ])
        await agent.answer(self._provider, "What can I ask about?")

        assistant = client.requests[1]["messages"][1]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(
            [block["type"] for block in assistant["content"]], ["thinking", "tool_use"],
            "the reasoning was dropped from the turn that called the tool",
        )
        self.assertEqual(assistant["content"][0]["signature"], "sig-1")

    async def test_redacted_reasoning_goes_back_too(self):
        redacted = SimpleNamespace(type="redacted_thinking", data="opaque")
        client = self._patch([
            _response([redacted, _tool_block("list_models", {})], stop_reason="tool_use"),
            _response([_text_block("ok")]),
        ])
        await agent.answer(self._provider, "anything")
        sent = client.requests[1]["messages"][1]["content"][0]
        self.assertEqual(sent, {"type": "redacted_thinking", "data": "opaque"})

    async def test_the_closing_turn_keeps_its_reasoning_for_the_follow_up(self):
        self._patch([_response([self._thinking("sig-9"), _text_block("There are 12.")])])
        events = [e async for e in agent.answer_stream(self._provider, "How many?")]
        done = [e for e in events if e["type"] == "done"][0]
        closing = done["messages"]["items"][-1]
        self.assertEqual(closing["role"], "assistant")
        self.assertEqual([b["type"] for b in closing["content"]], ["thinking", "text"])
        self.assertEqual(closing["content"][0]["signature"], "sig-9")


class TestCutOff(AgentTestCase):
    """A turn that hits the output ceiling. It used to be read as finished: the answer simply
    stopped, and nothing said so."""

    async def test_a_cut_off_answer_says_so(self):
        self._patch([_response([_text_block("The first half of")], stop_reason="max_tokens")])
        result = await agent.answer(self._provider, "Explain everything")
        self.assertIn("The first half of", result["text"])
        self.assertIn("cut off", result["text"])

    async def test_a_half_written_tool_call_is_never_run(self):
        """A tool call in a truncated turn is incomplete. Running it would act on arguments the
        model never finished writing."""
        ran = []

        async def _spy(**kwargs):
            ran.append(kwargs)
            return []

        original = agent._DISPATCH["query_records"]
        agent._DISPATCH["query_records"] = _spy
        try:
            client = self._patch([
                _response([_tool_block("query_records", {"model": "Contact"})],
                          stop_reason="max_tokens"),
            ])
            result = await agent.answer(self._provider, "anything")
        finally:
            agent._DISPATCH["query_records"] = original

        self.assertEqual(ran, [], "a truncated tool call was executed")
        self.assertEqual(len(client.requests), 1)
        self.assertIn("cut off", result["text"])

    async def test_the_ceiling_leaves_room_for_reasoning(self):
        """The default model thinks on every turn and the ceiling covers thinking AND text —
        sized for the visible answer alone, it cut answers off mid-sentence."""
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, "anything")
        self.assertGreaterEqual(client.requests[0]["max_tokens"], 32000)


class TestToolErrors(AgentTestCase):
    async def test_a_bad_field_is_returned_for_correction_not_raised(self):
        """A correctable mistake must not end the request — the model gets another turn."""
        client = self._patch([
            _response(
                [_tool_block("query_records", {"model": "Contact", "fields": ["not_a_field"]})],
                stop_reason="tool_use",
            ),
            _response([_text_block("Corrected.")]),
        ])
        result = await agent.answer(self._provider, "List contacts")
        self.assertEqual(result["text"], "Corrected.")

        tool_result = client.requests[1]["messages"][2]["content"][0]
        self.assertTrue(tool_result["is_error"])
        self.assertIn("not_a_field", tool_result["content"])

    async def test_an_unknown_tool_is_reported_rather_than_crashing(self):
        client = self._patch([
            _response([_tool_block("delete_everything", {})], stop_reason="tool_use"),
            _response([_text_block("I can't do that.")]),
        ])
        await agent.answer(self._provider, "Delete everything")
        self.assertTrue(client.requests[1]["messages"][2]["content"][0]["is_error"])


class TestLoopSafety(AgentTestCase):
    async def test_a_refusal_is_a_readable_error(self):
        self._patch([_response([], stop_reason="refusal")])
        with self.assertRaises(UserError):
            await agent.answer(self._provider, "something declined")

    async def test_the_loop_is_bounded(self):
        """Without a ceiling a confused assistant spends the customer's money in circles.

        It ends with an ANSWER now rather than an exception — the last turn has its tools
        taken away — but the ceiling on requests is what this is guarding.
        """
        forever = [
            _response([_tool_block("list_models", {}, f"toolu_{i}")], stop_reason="tool_use")
            for i in range(agent._MAX_TURNS + 2)
        ]
        client = self._patch(forever)
        result = await agent.answer(self._provider, "go round in circles")
        self.assertLessEqual(len(client.requests), agent._MAX_TURNS)
        self.assertTrue(result["text"])


class TestGrounding(AgentTestCase):
    async def test_context_is_stated_not_applied_as_a_filter(self):
        """Looking at one bill must not stop you asking about all of them."""
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, 
            "How many are overdue?", context={"model": "FinancialDocument", "record_id": 45}
        )
        opening = _sent_text(client.requests[0]["messages"][0])
        self.assertIn("currently looking at", opening)
        self.assertIn("How many are overdue?", opening)

    async def test_the_open_record_travels_so_it_can_be_read(self):
        """"Any others for this customer?" is answerable only if the record travels.

        Grounded at the model alone, the only honest reply is to ask which record — of
        someone looking straight at one.
        """
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, 
            "Do we have any other invoices for this customer?",
            context={"model": "Contact", "record_id": 45, "label": "Customer"},
        )
        opening = _sent_text(client.requests[0]["messages"][0])
        self.assertIn("45", opening)
        # The label to write with, the identifier to call tools with — both, or the reply
        # names a class nobody has seen, or no tool can reach the record.
        self.assertIn("Customer", opening)
        self.assertIn("Contact", opening)

    async def test_the_record_is_named_the_way_the_person_sees_it(self):
        """A record's identity is its NAME — an invoice's is its number, not its row id.

        "#45" appears nowhere on their screen, and repeated back on an invoice it reads
        like the number of a different invoice entirely.
        """
        contact = await get_model("Contact").create(name="Acme Industries")
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, 
            "Do we have any other invoices for this customer?",
            context={"model": "Contact", "record_id": contact.id, "label": "Customer"},
        )
        opening = _sent_text(client.requests[0]["messages"][0])
        self.assertIn("Acme Industries", opening)

    async def test_a_referring_question_is_answered_rather_than_bounced_back(self):
        """"this customer" is the normal way to ask on an open record.

        Naming the screen and stopping there leaves the reference dangling, which is how
        the question comes back as "which customer?" instead of an answer.
        """
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, 
            "Do we have any other invoices for this customer?",
            context={"model": "Contact", "record_id": 45, "label": "Customer"},
        )
        opening = _sent_text(client.requests[0]["messages"][0])
        self.assertIn("get_record", opening)
        self.assertIn('"this"', opening)

    async def test_an_unnameable_record_costs_the_name_and_nothing_else(self):
        """A record that is gone, or not theirs, must not take the question down with it."""
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, 
            "How many are overdue?",
            context={"model": "NoSuchModelHere", "record_id": 9, "label": "Thing"},
        )
        opening = _sent_text(client.requests[0]["messages"][0])
        self.assertIn("How many are overdue?", opening)
        self.assertIn("unnamed Thing", opening)

    async def test_no_context_sends_the_question_alone(self):
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, "How many are overdue?")
        self.assertEqual(_sent_text(client.requests[0]["messages"][0]), "How many are overdue?")


class TestCaching(AgentTestCase):
    async def test_the_system_prefix_is_marked_cacheable(self):
        """The tool schemas and system text are most of each request; uncached they are
        paid in full on every question."""
        client = self._patch([_response([_text_block("ok")])])
        await agent.answer(self._provider, "anything")
        system = client.requests[0]["system"]
        self.assertEqual(system[0]["cache_control"], {"type": "ephemeral"})

    async def test_the_conversation_itself_is_cached_turn_by_turn(self):
        """The system text is the small fixed part. What grows — the model list, every
        schema, every row already fetched — was re-sent at full price on every later turn,
        so a question cost the square of its length."""
        client = self._patch([
            _response([_tool_block("list_models", {})], stop_reason="tool_use"),
            _response([_text_block("done")]),
        ])
        await agent.answer(self._provider, "what exists?")

        for request in client.requests:
            self.assertEqual(
                request["messages"][-1]["content"][-1]["cache_control"],
                {"type": "ephemeral"},
            )

    async def test_the_breakpoint_does_not_follow_the_conversation_home(self):
        """It is a detail of how we bill one request. Handed back to the client it would
        return with the next question and spend one of the four breakpoints available."""
        self._patch([_response([_text_block("ok")])])
        done = [e async for e in agent.answer_stream(self._provider, "anything") if e["type"] == "done"][0]
        self.assertNotIn("cache_control", json.dumps(done["messages"]))

    async def test_usage_accumulates_across_turns(self):
        """One question is several requests; a per-request figure understates the cost."""
        self._patch([
            _response([_tool_block("list_models", {})], stop_reason="tool_use",
                      usage=_usage(100, 20)),
            _response([_text_block("done")], usage=_usage(150, 30)),
        ])
        result = await agent.answer(self._provider, "what exists?")
        self.assertEqual(result["usage"]["input_tokens"], 250)
        self.assertEqual(result["usage"]["output_tokens"], 50)


class TestStreaming(AgentTestCase):
    """The event stream is what the panel renders, so its shape is the contract."""

    async def _events(self, question="anything", **kwargs):
        return [event async for event in agent.answer_stream(self._provider, question, **kwargs)]

    async def test_text_arrives_as_deltas_before_the_turn_ends(self):
        """The point of streaming: readable while it arrives, not after."""
        self._patch([_response([_text_block("There are 12 open tickets.")])])
        events = await self._events()
        deltas = [e["delta"] for e in events if e["type"] == "text"]
        self.assertGreater(len(deltas), 1)
        self.assertEqual("".join(deltas).strip(), "There are 12 open tickets.")

    async def test_text_from_each_turn_starts_its_own_paragraph(self):
        """Text before a tool call and the answer after it are separate paragraphs, so a
        heading that opens the answer is still a heading."""
        self._patch([
            _response([_text_block("Let me look."), _tool_block("list_models", {})], stop_reason="tool_use"),
            _response([_text_block("## Answer")]),
        ])
        text = "".join(e["delta"] for e in await self._events() if e["type"] == "text")
        self.assertIn("look. \n\n## Answer", text)

    async def test_a_tool_call_narrates_what_it_is_doing(self):
        """Several seconds of silence cannot be told apart from a hang."""
        self._patch([
            _response([_tool_block("query_records", {"model": "Contact"})], stop_reason="tool_use"),
            _response([_text_block("Found them.")]),
        ])
        labels = [e["label"] for e in await self._events() if e["type"] == "tool"]
        self.assertEqual(labels, ["Searching your records"])

    async def test_help_articles_read_arrive_as_the_answer_s_only_links(self):
        """The panel draws a link only to an article the tool returned."""
        from unittest import mock

        async def search_help(topic):
            return {"articles": [{"title": "Credit notes", "url": "https://help.test/a", "text": "…"}]}

        self._patch([
            _response([_tool_block("search_help", {"topic": "credit note"})], stop_reason="tool_use"),
            _response([_text_block("See [Credit notes](https://help.test/a).")]),
        ])
        with mock.patch.dict(agent._DISPATCH, {"search_help": search_help}):
            events = await self._events()
        self.assertEqual(
            [e["sources"] for e in events if e["type"] == "sources"],
            [[{"title": "Credit notes", "url": "https://help.test/a"}]],
        )
        self.assertIn("Reading the help center", [e["label"] for e in events if e["type"] == "tool"])

    async def test_the_composed_view_arrives_as_an_action_event(self):
        self._patch([
            _response(
                [_tool_block("compose_view", {"model": "Contact", "view_type": "List"})],
                stop_reason="tool_use",
            ),
            _response([_text_block("Here.")]),
        ])
        actions = [e for e in await self._events() if e["type"] == "action"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["action"]["view_type"], "List")

    async def test_done_carries_the_conversation_for_the_next_turn(self):
        """Without it a follow-up is a fresh question and "only Acme's" means nothing."""
        self._patch([_response([_text_block("ok")])])
        done = [e for e in await self._events("first question") if e["type"] == "done"][0]
        self.assertTrue(done["messages"]["items"])
        self.assertEqual(done["messages"]["items"][0]["role"], "user")

    async def test_the_conversation_survives_a_json_round_trip(self):
        """It goes to the client and comes back, so anything in it that JSON cannot carry
        breaks the FOLLOW-UP rather than the question that produced it. A turn holding SDK
        block objects arrives back as the repr of itself and the API rejects the request."""
        import json

        self._patch([
            _response([_tool_block("list_models", {})], stop_reason="tool_use"),
            _response([_text_block("Contacts and bills.")]),
        ])
        done = [e for e in await self._events() if e["type"] == "done"][0]

        carried = json.loads(json.dumps(done["messages"]))
        self.assertEqual(carried, done["messages"])
        assistant = [m for m in carried["items"] if m["role"] == "assistant"][0]
        self.assertEqual(assistant["content"][0]["type"], "tool_use")
        self.assertEqual(assistant["content"][0]["name"], "list_models")

    async def test_history_makes_the_next_question_a_follow_up(self):
        client = self._patch([_response([_text_block("ok")])])
        history = self._provider.carry([
            {"role": "user", "content": "unpaid bills over 5000"},
            {"role": "assistant", "content": "Here they are."},
        ])
        await self._events("only Acme's", history=history)
        sent = client.requests[0]["messages"]
        self.assertEqual(_sent_text(sent[0]), "unpaid bills over 5000")
        self.assertEqual(_sent_text(sent[-1]), "only Acme's")

    async def test_a_conversation_another_provider_wrote_is_refused(self):
        """One service's history is not another's input: Anthropic's reasoning carries a
        signature only Anthropic verifies, OpenAI's is encrypted to the organization that made
        it. An admin switching provider mid-conversation gets a sentence, not a 400."""
        client = self._patch([_response([_text_block("ok")])])
        history = {"provider": "OpenAI:gpt-6.3-astra", "items": [{"role": "user", "content": "hi"}]}
        with self.assertRaises(UserError) as caught:
            await self._events("and then?", history=history)
        self.assertIn("new conversation", str(caught.exception))
        self.assertEqual(client.requests, [], "the other provider's history was sent on")

    async def test_the_conversation_says_who_wrote_it(self):
        self._patch([_response([_text_block("ok")])])
        done = [e for e in await self._events() if e["type"] == "done"][0]
        self.assertEqual(done["messages"]["provider"], f"Anthropic:{self._provider.model_for()}")

    async def test_no_action_event_when_nothing_was_composed(self):
        """A prose answer must not navigate the person somewhere they didn't ask to go."""
        self._patch([_response([_text_block("There are 12.")])])
        self.assertFalse([e for e in await self._events() if e["type"] == "action"])


class TestToolFailures(AgentTestCase):
    """A tool that fails in a way nobody anticipated must not end the question."""

    async def test_an_unexpected_error_is_handed_back_for_another_attempt(self):
        """A computed field asked to sort itself reaches the database and is rejected there,
        as a driver error. Letting that out abandons a question a second phrasing answers."""
        async def _explode(**_):
            raise RuntimeError("column saleorder.invoices_count does not exist")

        original = agent._DISPATCH["query_records"]
        agent._DISPATCH["query_records"] = _explode
        try:
            client = self._patch([
                _response([_tool_block("query_records", {"model": "SaleOrder"})],
                          stop_reason="tool_use"),
                _response([_text_block("Counted them a different way.")]),
            ])
            result = await agent.answer(self._provider, "How many are uninvoiced?")
        finally:
            agent._DISPATCH["query_records"] = original

        self.assertEqual(result["text"], "Counted them a different way.")
        tool_result = client.requests[1]["messages"][2]["content"][0]
        self.assertTrue(tool_result["is_error"])
        self.assertIn("invoices_count", tool_result["content"])


class TestVendorFailures(AgentTestCase):
    """A lapsed card is not a bug in this system.

    Rendered as "something went wrong" it reads as a broken feature and gets reported as
    one, when the whole fix is a page on the billing console nobody was told to open.
    """

    def _raising(self, error):
        class Raising:
            def __init__(self):
                self.messages = self

            def stream(self, **_):
                raise error

        self._client = Raising()
        self._provider = AnthropicProvider(self._client)

    async def _message_for(self, error):
        self._raising(error)
        with self.assertRaises(UserError) as caught:
            await agent.answer(self._provider, "anything")
        return str(caught.exception)

    async def test_an_empty_account_says_so(self):
        import anthropic

        error = anthropic.BadRequestError(
            "Error code: 400 - {'error': {'message': 'Your credit balance is too low to "
            "access the Anthropic API.'}}",
            response=SimpleNamespace(status_code=400, headers={}, request=None),
            body=None,
        )
        message = await self._message_for(error)
        self.assertIn("lack of credit", message)
        self.assertIn("credit balance is too low", message, "Anthropic's own words must be quoted")
        self.assertIn("organization", message)

    async def test_a_rejected_key_points_at_where_it_is_set(self):
        import anthropic

        error = anthropic.AuthenticationError(
            "invalid x-api-key",
            response=SimpleNamespace(status_code=401, headers={}, request=None),
            body=None,
        )
        self.assertIn("Integrations", await self._message_for(error))

    def _status_error(self, cls, status, message="error"):
        return cls(
            message,
            response=SimpleNamespace(status_code=status, headers={}, request=None),
            body=None,
        )

    async def test_a_rate_limit_says_so(self):
        import anthropic

        said = await self._message_for(self._status_error(anthropic.RateLimitError, 429))
        self.assertIn("rate-limiting", said)

    async def test_an_overloaded_api_says_so(self):
        """529 arrives only after the SDK's own retries with backoff are spent."""
        import anthropic

        said = await self._message_for(self._status_error(anthropic.APIStatusError, 529))
        self.assertIn("overloaded", said)

    async def test_an_outage_says_so(self):
        import anthropic

        said = await self._message_for(self._status_error(anthropic.InternalServerError, 500))
        self.assertIn("unavailable", said)

    async def test_a_timeout_says_so(self):
        import anthropic

        said = await self._message_for(anthropic.APITimeoutError(request=None))
        self.assertIn("too long", said)

    async def test_an_overlong_conversation_says_what_would_work(self):
        import anthropic

        said = await self._message_for(self._status_error(
            anthropic.BadRequestError, 400, "prompt is too long: 1200000 tokens > 1000000 maximum",
        ))
        self.assertIn("new question", said)

    async def test_no_provider_detail_reaches_the_person(self):
        """What they read is a sentence about their situation, never Anthropic's error body."""
        import anthropic

        said = await self._message_for(self._status_error(
            anthropic.AuthenticationError, 401,
            "Error code: 401 - {'type': 'error', 'error': {'type': 'authentication_error'}}",
        ))
        self.assertNotIn("authentication_error", said)
        self.assertNotIn("{", said)

    async def test_a_real_bug_keeps_its_traceback(self):
        """Dressing every failure as a billing problem would hide the ones that are ours."""
        self._raising(ValueError("something genuinely broken"))
        with self.assertRaises(ValueError):
            await agent.answer(self._provider, "anything")


class TestRunningOutOfSteps(AgentTestCase):
    """Reaching the ceiling used to throw away everything found on the way.

    "What is our inventory worth" reads stock, finds cost at zero, works out that value
    lives in the valuation layers — and came back as "that took too many steps", one look-up
    from the answer. All of the cost, none of the answer.
    """

    async def test_the_last_turn_answers_instead_of_looking(self):
        forever = [
            _response([_tool_block("list_models", {}, f"toolu_{i}")], stop_reason="tool_use")
            for i in range(agent._MAX_TURNS - 1)
        ]
        forever.append(_response([_text_block("Roughly 40,000, but I could not check one warehouse.")]))
        client = self._patch(forever)

        result = await agent.answer(self._provider, "what is our inventory worth?")
        self.assertIn("40,000", result["text"])

    async def test_the_last_turn_cannot_call_a_tool(self):
        """Asking it to answer is not enough — with the tools still offered it keeps
        searching, and the turn is spent on another look-up instead of the answer."""
        forever = [
            _response([_tool_block("list_models", {}, f"toolu_{i}")], stop_reason="tool_use")
            for i in range(agent._MAX_TURNS - 1)
        ]
        forever.append(_response([_text_block("Here is what I found.")]))
        client = self._patch(forever)
        await agent.answer(self._provider, "anything")

        self.assertEqual(client.requests[-1]["tool_choice"], {"type": "none"})
        self.assertNotEqual(client.requests[0]["tool_choice"], {"type": "none"})

    async def test_it_is_told_what_to_do_with_the_last_turn(self):
        forever = [
            _response([_tool_block("list_models", {}, f"toolu_{i}")], stop_reason="tool_use")
            for i in range(agent._MAX_TURNS - 1)
        ]
        forever.append(_response([_text_block("ok")]))
        client = self._patch(forever)
        await agent.answer(self._provider, "anything")

        self.assertIn("out of look-up steps", _sent_text(client.requests[-1]["messages"][-1]))
