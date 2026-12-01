# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The protocol: what a client is answered, and how a refusal travels.

The distinction under test throughout is between a REFUSAL and an ERROR. An assistant that
names a field wrongly must get a result it can read and correct on its next turn; a
transport error ends the exchange instead of teaching it. Getting that backwards turns every
small mistake into a dead conversation.

Run with:
    ./fullfinity-server -c config.yaml test --module mcp -k transport
"""
import json

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.mcp.routes import mcp
from fullfinity.enterprise.mcp.tests._fixtures import READER_GROUP, reader_only_group


class TestHandshake(TestCase):
    async def test_initialize_echoes_a_version_it_speaks(self):
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(reply["result"]["serverInfo"]["name"], "fullfinity")

    async def test_an_unknown_version_is_answered_not_refused(self):
        """An older client against a newer server keeps working — the spec's own rule."""
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        })
        self.assertIn(reply["result"]["protocolVersion"], mcp._SUPPORTED)

    async def test_only_capabilities_actually_served_are_declared(self):
        """Declaring resources or prompts would have clients list them and find nothing."""
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
        })
        capabilities = reply["result"]["capabilities"]
        self.assertIn("tools", capabilities)
        self.assertNotIn("resources", capabilities)
        self.assertNotIn("prompts", capabilities)

    async def test_instructions_tell_the_assistant_to_orient_itself(self):
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
        })
        self.assertIn("whoami", reply["result"]["instructions"])


class TestTransportChecks(TestCase):
    """What the transport refuses before authentication or the tools are reached."""

    def _headers(self, **extra):
        headers = {"host": "acme.test"}
        headers.update({k.replace("_", "-"): v for k, v in extra.items()})
        return headers

    async def test_a_page_on_another_origin_is_refused(self):
        """The specification's DNS-rebinding defence: a browser page elsewhere must not be able
        to drive the endpoint with whatever credential that browser carries."""
        response = mcp._transport_refusal(self._headers(origin="https://evil.test"))
        self.assertIsNotNone(response, "a foreign Origin was let through")
        self.assertEqual(response.status_code, 403)
        body = json.loads(bytes(response.body))
        self.assertIsNone(body["id"])
        self.assertIn("error", body)

    async def test_an_opaque_origin_is_refused(self):
        response = mcp._transport_refusal(self._headers(origin="null"))
        self.assertEqual(response.status_code, 403)

    async def test_the_same_origin_is_accepted(self):
        self.assertIsNone(mcp._transport_refusal(self._headers(origin="https://acme.test")))

    async def test_a_connector_with_no_origin_is_accepted(self):
        """Assistant connectors call server-to-server and send no Origin at all."""
        self.assertIsNone(mcp._transport_refusal(self._headers()))

    async def test_an_unsupported_protocol_version_is_a_400(self):
        response = mcp._transport_refusal(self._headers(mcp_protocol_version="1999-01-01"))
        self.assertIsNotNone(response)
        self.assertEqual(response.status_code, 400)

    async def test_a_newer_revision_is_told_to_fall_back_to_initialize(self):
        """A client speaking 2026-07-28 and the older revisions tries the new shape first and
        falls back only when the 400 carries NO modern error. Answering with the modern
        "unsupported version" code would have it retry in a shape this server cannot read."""
        response = mcp._transport_refusal(self._headers(mcp_protocol_version="2026-07-28"))
        self.assertEqual(response.status_code, 400)
        body = json.loads(bytes(response.body))
        self.assertNotEqual(body["error"]["code"], -32022)
        self.assertEqual(body["error"]["code"], -32600)

    async def test_every_spoken_version_is_accepted(self):
        for version in mcp._SUPPORTED:
            self.assertIsNone(
                mcp._transport_refusal(self._headers(mcp_protocol_version=version)), version,
            )

    async def test_a_client_older_than_the_header_is_served(self):
        self.assertIsNone(mcp._transport_refusal(self._headers()))

    async def test_the_current_legacy_revision_is_negotiated(self):
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        })
        self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")


class TestJsonRpc(TestCase):
    async def test_a_notification_gets_no_reply(self):
        reply = await mcp._handle({
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        self.assertIsNone(reply)

    async def test_an_unknown_method_is_a_protocol_error(self):
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 7, "method": "resources/list",
        })
        self.assertEqual(reply["error"]["code"], mcp._METHOD_NOT_FOUND)

    async def test_a_non_jsonrpc_message_is_rejected(self):
        reply = await mcp._handle({"id": 1, "method": "ping"})
        self.assertEqual(reply["error"]["code"], mcp._INVALID_REQUEST)

    async def test_ping_is_answered(self):
        reply = await mcp._handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(reply["result"], {})

    async def test_tools_list_is_the_filtered_catalogue(self):
        reply = await mcp._handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = {tool["name"] for tool in reply["result"]["tools"]}
        self.assertIn("whoami", names)
        self.assertIn("search_records", names)

    async def test_a_call_without_a_name_is_a_protocol_error(self):
        reply = await mcp._handle({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {},
        })
        self.assertEqual(reply["error"]["code"], mcp._INVALID_PARAMS)


class TestToolResults(TestCase):
    async def test_a_working_call_returns_content_and_structure(self):
        result = await mcp._call_tool("list_models", {})
        self.assertFalse(result["isError"])
        self.assertEqual(result["content"][0]["type"], "text")
        # Parsable, because a model reads it as text and a client may read it as data.
        json.loads(result["content"][0]["text"])

    async def test_structured_content_is_only_ever_an_object(self):
        """The spec types `structuredContent` as an object, and the official SDKs reject the
        WHOLE result otherwise — a list there made `list_models` fail in every strict client
        while this suite, which reads the dict directly, stayed green."""
        listing = await mcp._call_tool("list_models", {})
        self.assertFalse(listing["isError"])
        self.assertIsInstance(json.loads(listing["content"][0]["text"]), list)
        self.assertNotIn("structuredContent", listing)

        whoami = await mcp._call_tool("whoami", {})
        self.assertIsInstance(whoami["structuredContent"], dict)

    async def test_an_unknown_model_is_a_correctable_refusal(self):
        """The central case: wrong guess in, correction out — never an exception."""
        result = await mcp._call_tool("search_records", {"model": "NoSuchThing"})
        self.assertTrue(result["isError"])
        self.assertIn("NoSuchThing", result["content"][0]["text"])

    async def test_a_result_holding_dates_survives_the_wire(self):
        """The reply is encoded by the HTTP response, with no fallback for Python values. A
        `structuredContent` carrying a raw datetime failed the whole response after the tool
        had run — a create was written, and the assistant was told it was not."""
        result = await mcp._call_tool(
            "search_records", {"model": "Contact", "fields": ["name", "created_date"]},
        )
        self.assertFalse(result["isError"])
        json.dumps(result)  # no `default=` — exactly what the response encoder does
        self.assertEqual(
            result["structuredContent"], json.loads(result["content"][0]["text"]),
            "the text and the structured copy must be one encoding",
        )

    async def test_an_unknown_field_in_a_filter_is_a_correctable_refusal(self):
        """A bad filter raises QParseError — a ValueError, not a FullfinityError — and used to
        be reported as a system failure with the parser's useful message thrown away."""
        result = await mcp._call_tool(
            "search_records", {"model": "Contact", "filter": "Q(not_a_field=1)"},
        )
        self.assertTrue(result["isError"])
        self.assertIn("not_a_field", result["content"][0]["text"])

    async def test_an_unknown_field_is_a_correctable_refusal(self):
        result = await mcp._call_tool(
            "search_records", {"model": "Contact", "fields": ["not_a_field"]},
        )
        self.assertTrue(result["isError"])
        self.assertIn("not_a_field", result["content"][0]["text"])

    async def test_a_wrong_argument_name_is_answered_not_raised(self):
        """A signature mismatch is the assistant's mistake, and it can fix it."""
        result = await mcp._call_tool("get_record", {"model": "Contact", "nope": 1})
        self.assertTrue(result["isError"])
        self.assertIn("inputSchema", result["content"][0]["text"])

    async def test_an_unknown_tool_is_refused(self):
        result = await mcp._call_tool("drop_everything", {})
        self.assertTrue(result["isError"])

    async def test_writing_a_model_the_account_may_not_write_is_refused(self):
        """The boundary that actually protects a record.

        The role still passes the catalogue gate — every internal account may create a
        message or an attachment, which is what working in the product means — so the coarse
        check is not what stops this. The per-model one is, and it stops it before the
        handler runs.

        Aimed at this module's own activity log, which is granted to administrators only.
        Most core models are writable by any internal user (adding a customer is ordinary
        work), so they would prove nothing here; this one is denied by its own shipped
        security, in every install, which is what makes the assertion real.
        """
        await reader_only_group()

        async with self.act_as_role(READER_GROUP):
            refused = await mcp._call_tool("create_record", {
                "model": "McpActivity", "values": {"tool": "forged", "outcome": "Succeeded"},
            })

        self.assertTrue(refused["isError"], refused["content"][0]["text"])
        text = refused["content"][0]["text"]
        self.assertIn("may not create McpActivity", text)
        # It must also say where the per-record-type answer lives, or the assistant has been
        # told no without being told how to find out in advance.
        self.assertIn("describe_model", text)

        # And nothing happened. Refusing in the catalogue while the handler ran regardless
        # would satisfy every assertion above and still write the record.
        McpActivity = get_model("McpActivity")
        self.assertIsNone(
            await McpActivity.filter(tool="forged").first(),
            "a refused tool still wrote to the database",
        )

    async def test_reading_a_model_the_account_may_read_still_works(self):
        """A narrow connection has to be narrow, not broken."""
        await reader_only_group()
        async with self.act_as_role(READER_GROUP):
            result = await mcp._call_tool("search_records", {"model": "Contact"})
        self.assertFalse(result["isError"], result["content"][0]["text"])


class TestTheDoor(TestCase):
    """`/mcp` is declared `public` so an anonymous call can be answered with the discovery
    challenge instead of a bare refusal. That is only safe if an anonymous caller is still
    turned away, and only useful if an authenticated one gets through.

    The decision is tested as the pure function it was refactored into. Driving the route
    itself proved nothing: the harness has no request behind it, so `env.user` is None and
    every caller looks anonymous — a test that would have passed whatever the logic said.
    """

    async def test_no_credential_is_anonymous(self):
        self.assertTrue(mcp._is_anonymous(None, None))
        self.assertTrue(mcp._is_anonymous(0, ["core_internal"]))

    async def test_the_public_visitor_is_anonymous(self):
        """What `auth="public"` falls back to when no credential was presented."""
        self.assertTrue(mcp._is_anonymous(7, ["core_public"]))

    async def test_a_real_account_is_not(self):
        self.assertFalse(mcp._is_anonymous(7, ["core_internal"]))
        self.assertFalse(mcp._is_anonymous(7, ["core_portal"]))
        self.assertFalse(mcp._is_anonymous(7, ["core_internal", "sales_user_group"]))

    async def test_an_unresolved_group_list_does_not_refuse_a_real_account(self):
        """The reason this is a positive test. An authenticated user whose groups came back
        empty is a user, not a visitor — and refusing them here would look like the server
        being broken rather than like an access decision."""
        self.assertFalse(mcp._is_anonymous(7, []))
        self.assertFalse(mcp._is_anonymous(7, None))

    async def test_the_challenge_points_at_the_discovery_document(self):
        """The header is the whole reason the route is public: without it a connector learns
        only that it was refused, not where to go to fix that."""
        class _Req:
            base_url = "https://acme.test/"
            headers = {}

        response = await mcp._challenge_if_anonymous(_Req())
        self.assertIsNotNone(response, "the harness has no user, so this must challenge")
        self.assertEqual(response.status_code, 401)
        header = response.headers.get("www-authenticate", "")
        self.assertIn("Bearer", header)
        self.assertIn("resource_metadata=", header)
        self.assertIn("/.well-known/oauth-protected-resource", header)


class TestActivityIsRecorded(TestCase):
    async def test_a_successful_read_is_logged(self):
        McpActivity = get_model("McpActivity")
        before = len(await McpActivity.filter(tool="list_models").all())
        await mcp._call_tool("list_models", {})
        after = await McpActivity.filter(tool="list_models").all()
        self.assertEqual(len(after), before + 1, "a read must be recorded like a write")
        self.assertEqual(after[-1].outcome, "Succeeded")

    async def test_a_refusal_is_logged_with_its_reason(self):
        McpActivity = get_model("McpActivity")
        await mcp._call_tool("search_records", {"model": "NoSuchThing"})
        entry = (await McpActivity.filter(tool="search_records").all())[-1]
        self.assertEqual(entry.outcome, "Refused")
        self.assertIn("NoSuchThing", entry.detail)

    async def test_a_refusal_decided_before_the_handler_is_still_recorded(self):
        """The most interesting line in an audit log is an attempt that was turned away.

        These refusals are decided by the permission checks, before any handler runs — the
        easiest place for a log entry to be forgotten, and the place it matters most.
        """
        from fullfinity.enterprise.mcp.tests._fixtures import READER_GROUP, reader_only_group

        McpActivity = get_model("McpActivity")
        await reader_only_group()

        async with self.act_as_role(READER_GROUP):
            await mcp._call_tool("create_record", {
                "model": "McpActivity", "values": {"tool": "forged", "outcome": "Succeeded"},
            })

        entry = (await McpActivity.filter(tool="create_record").all())[-1]
        self.assertEqual(entry.outcome, "Refused")
        self.assertEqual(entry.model_name, "McpActivity")
        self.assertIn("may not create", entry.detail)

    async def test_an_unknown_tool_is_recorded_too(self):
        McpActivity = get_model("McpActivity")
        await mcp._call_tool("drop_everything", {})
        entry = (await McpActivity.filter(tool="drop_everything").all())[-1]
        self.assertEqual(entry.outcome, "Refused")

    async def test_the_arguments_are_kept(self):
        """`created_by` says who. Only this says what was asked."""
        McpActivity = get_model("McpActivity")
        await mcp._call_tool(
            "search_records", {"model": "Contact", "filter": "Q(name='x')"},
        )
        entry = (await McpActivity.filter(tool="search_records").all())[-1]
        self.assertEqual(entry.arguments.get("filter"), "Q(name='x')")

    async def test_the_arguments_are_kept_as_sent_even_when_the_handler_changes_them(self):
        """The ORM fills a create's nested line dicts in place. An order created with its
        lines left records inside the arguments, the entry could not be stored, and the most
        important call of the conversation was the one missing from the log."""
        values = {"lines": [["create", {"name": "Desk"}]]}

        async def fills_lines_in_place(model, values):
            values["lines"][0][1]["product"] = object()   # not storable, as a record is not
            return {"model": model, "created": {"id": 4242}}

        original = mcp.catalog.DISPATCH["create_record"]
        mcp.catalog.DISPATCH["create_record"] = fills_lines_in_place
        self.addCleanup(mcp.catalog.DISPATCH.__setitem__, "create_record", original)

        await mcp._call_tool("create_record", {"model": "Contact", "values": values})

        entry = (await get_model("McpActivity").filter(tool="create_record").all())[-1]
        self.assertEqual(entry.outcome, "Succeeded")
        self.assertEqual(entry.arguments["values"], {"lines": [["create", {"name": "Desk"}]]})

    async def test_a_table_spelling_is_answered_with_the_model_name(self):
        """An assistant's first guess is the table spelling. Seen live: `contact` and
        `product_variant`, each answered with a bare no and a list_models round trip."""
        for asked, meant in (("contact", "Contact"), ("mcp_activity", "McpActivity")):
            for tool, args in (
                ("search_records", {"model": asked}),
                ("create_record", {"model": asked, "values": {"name": "x"}}),
                ("list_actions", {"model": asked}),
                ("run_action", {"model": asked, "action": "action_x", "record_ids": [1]}),
            ):
                result = await mcp._call_tool(tool, args)
                self.assertTrue(result["isError"])
                self.assertIn(f"“{meant}”", result["content"][0]["text"], f"{tool} {asked}")

    async def test_a_create_records_which_record_it_made(self):
        result = await mcp._call_tool(
            "create_record", {"model": "Contact", "values": {"name": "MCP logged create"}},
        )
        self.assertFalse(result["isError"])
        made = await get_model("Contact").filter(name="MCP logged create").get()
        entry = (await get_model("McpActivity").filter(tool="create_record").all())[-1]
        self.assertEqual(entry.record_id, made.id)


class TestACallLandsWholeOrLeavesNothing(TestCase):
    """Each tool call runs under its own savepoint. Without one, a call refused halfway was
    answered with a 200 result whose partial writes the request then committed, and a
    database error aborted the transaction so the call's own activity entry was dropped."""

    def _swap_handler(self, name, handler):
        original = mcp.catalog.DISPATCH[name]
        mcp.catalog.DISPATCH[name] = handler
        self.addCleanup(mcp.catalog.DISPATCH.__setitem__, name, original)

    async def test_a_refused_call_leaves_none_of_its_writes(self):
        Contact = get_model("Contact")

        async def writes_then_refuses():
            await Contact.create(name="MCP half-done write")
            raise UserError("Refused after writing.")

        self._swap_handler("whoami", writes_then_refuses)
        result = await mcp._call_tool("whoami", {})
        self.assertTrue(result["isError"])
        self.assertIsNone(await Contact.filter(name="MCP half-done write").first())

    async def test_an_action_that_is_not_a_button_is_answered_with_the_real_ones(self):
        """Seen live: `action_post` on an invoice whose button is `post` came back as
        "could not be completed" — a system failure, not something to correct."""
        result = await mcp._call_tool(
            "run_action", {"model": "McpClient", "action": "action_no_such_button", "record_ids": [1]},
        )
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertNotIn("could not be completed", text)
        self.assertIn("action_no_such_button", text)
        entry = (await get_model("McpActivity").filter(tool="run_action").all())[-1]
        self.assertEqual(entry.outcome, "Refused")

    async def test_a_data_api_refusal_is_a_refusal(self):
        from fastapi import HTTPException

        async def refused_by_the_data_api():
            raise HTTPException(status_code=403, detail="'x' is not an invokable action")

        self._swap_handler("whoami", refused_by_the_data_api)
        result = await mcp._call_tool("whoami", {})
        self.assertTrue(result["isError"])
        self.assertIn("not an invokable action", result["content"][0]["text"])
        entry = (await get_model("McpActivity").filter(tool="whoami").all())[-1]
        self.assertEqual(entry.outcome, "Refused")

    async def test_a_database_error_is_a_refusal_and_is_still_logged(self):
        from fullfinity.engine.context import env_ctx

        async def violates_not_null():
            await env_ctx.get().conn.execute("INSERT INTO contact (name) VALUES (NULL)")

        self._swap_handler("whoami", violates_not_null)
        result = await mcp._call_tool("whoami", {})
        self.assertTrue(result["isError"])
        self.assertIn("required", result["content"][0]["text"])

        entry = (await get_model("McpActivity").filter(tool="whoami").all())[-1]
        self.assertEqual(entry.outcome, "Refused", "the call's own entry must survive the error")


class TestAnOffChoiceFilterIsExplained(TestCase):
    async def test_a_count_over_a_value_no_choice_offers_carries_a_note(self):
        """A total of nothing reads as a fact. When the filter named a value the field does
        not offer, the answer says so — the count itself is unchanged."""
        result = await mcp._call_tool(
            "aggregate_records", {"model": "McpActivity", "filter": "Q(outcome='refused')"},
        )
        self.assertFalse(result["isError"])
        notes = result["structuredContent"].get("notes") or []
        self.assertEqual(len(notes), 1)
        self.assertIn("Refused", notes[0])


class TestAWizardCanBeAnswered(TestCase):
    """Answering a wizard is pressing its button. The per-model check asked whether the
    account may UPDATE the wizard model — a form with no stored rows, which no ordinary
    account holds a grant on — so every `needs_input` was a question nobody but an
    administrator could answer. Found by answering a discount wizard as a sales account."""

    async def test_the_wizard_itself_is_not_what_is_permission_checked(self):
        await reader_only_group()
        async with self.act_as_role(READER_GROUP):
            result = await mcp._call_tool("run_action", {
                "model": "McpClientNewWizard", "action": "action_create",
                "inputs": {"name": "Probe", "redirect_uris": "https://a.test/cb"},
            })
        text = result["content"][0]["text"]
        self.assertNotIn("may not update McpClientNewWizard", text)
        # What the wizard DOES is still checked as the account: registering a client is an
        # administrator's act, and a reader is refused that, now at the real boundary.
        self.assertTrue(result["isError"])
        self.assertIsNone(await get_model("McpClient").filter(name="Probe").first())
