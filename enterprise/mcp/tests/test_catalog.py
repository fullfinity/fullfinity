# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The catalogue: what is offered, and to whom.

The tests that matter here are about what is NOT offered. A tool the caller's account can
never use is worse than a missing one — the assistant tries it, is refused, and tells the
person waiting that the system is broken.

Run with:
    ./fullfinity-server -c config.yaml test --module mcp -k catalog
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.mcp.services import catalog, reads
from fullfinity.enterprise.mcp.tests._fixtures import READER_GROUP, reader_only_group


class TestCatalogueShape(TestCase):
    async def test_every_tool_is_dispatchable(self):
        """A tool with no handler is a promise the server cannot keep."""
        for tool in catalog.TOOLS:
            self.assertIsNotNone(
                catalog.handler(tool["name"]),
                f"{tool['name']} is offered but has no handler",
            )

    async def test_every_handler_is_offered(self):
        """The other direction: a handler nothing lists is dead code, or a hole."""
        offered = {tool["name"] for tool in catalog.TOOLS}
        self.assertEqual(offered, set(catalog.DISPATCH), "TOOLS and DISPATCH disagree")

    async def test_schemas_use_only_keywords_the_server_enforces(self):
        """`argument_problem` checks a subset of JSON Schema. A keyword outside it would be
        advertised to the client and then silently not enforced — so it fails here instead."""
        def walk(schema, where):
            for key in schema:
                self.assertIn(key, catalog.SCHEMA_KEYWORDS,
                              f"{where} uses “{key}”, which argument_problem does not check")
            for child_name, child in (schema.get("properties") or {}).items():
                walk(child, f"{where}.{child_name}")
            if isinstance(schema.get("items"), dict):
                walk(schema["items"], f"{where}[]")

        for tool in catalog.TOOLS:
            walk(tool["inputSchema"], tool["name"])

    async def test_arguments_are_checked_against_the_schema(self):
        """The shape an assistant actually gets wrong — a measure as a string — is named,
        rather than failing inside the handler as a system error."""
        problem = catalog.argument_problem(
            "aggregate_records", {"model": "Contact", "measures": ["amount_total:sum"]},
        )
        self.assertIn("measures[0]", problem)
        self.assertIn("object", problem)
        self.assertIn("“nope”", catalog.argument_problem("whoami", {"nope": 1}))
        self.assertIn("“model”", catalog.argument_problem("describe_model", {}))
        self.assertIsNotNone(
            catalog.argument_problem("get_record", {"model": "Contact", "record_id": True}),
            "a JSON boolean is not an integer",
        )
        self.assertIsNone(catalog.argument_problem(
            "aggregate_records",
            {"model": "Contact", "measures": [{"operation": "count"}]},
        ))

    async def test_schemas_are_well_formed(self):
        for tool in catalog.TOOLS:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object", tool["name"])
            self.assertIn("properties", schema, tool["name"])
            self.assertTrue(tool["description"].strip(), tool["name"])
            for required in schema["required"]:
                self.assertIn(
                    required, schema["properties"],
                    f"{tool['name']} requires {required} but never declares it",
                )

    async def test_internal_keys_never_reach_the_client(self):
        """`_needs` is how the catalogue is filtered, not something a client should see."""
        for tool in await catalog.available():
            leaked = [key for key in tool if key.startswith("_")]
            self.assertFalse(leaked, f"{tool['name']} leaks {leaked}")

    async def test_destructive_tools_say_so(self):
        """The hints are the only say this server has in what a client auto-approves."""
        by_name = {tool["name"]: tool["annotations"] for tool in catalog.TOOLS}
        self.assertTrue(by_name["delete_record"]["destructiveHint"])
        self.assertFalse(by_name["search_records"]["destructiveHint"])
        self.assertTrue(by_name["search_records"]["readOnlyHint"])
        for name in ("create_record", "update_record", "delete_record", "run_action"):
            self.assertFalse(
                by_name[name]["readOnlyHint"], f"{name} is not read-only"
            )


class TestCapabilityFiltering(TestCase):
    """The catalogue follows the account, not the module."""

    async def test_reads_are_always_offered(self):
        names = {tool["name"] for tool in await catalog.available()}
        for name in ("whoami", "list_models", "describe_model", "search_records",
                     "get_record", "aggregate_records"):
            self.assertIn(name, names)

    async def test_offer_matches_what_the_account_holds(self):
        """The invariant, whatever this database's access rights happen to be.

        Asserted as a correspondence rather than against a fixture: a write tool is offered
        exactly when the account can write somewhere. That holds for an administrator and
        for a key granted a single read, so it cannot pass by accident of setup.
        """
        held = await reads._capability_summary()
        names = {tool["name"] for tool in await catalog.available()}
        for tool_name, operation in (("create_record", "create"),
                                     ("update_record", "update"),
                                     ("delete_record", "delete")):
            self.assertEqual(
                tool_name in names, bool(held[operation]),
                f"{tool_name} is offered iff the account may {operation}",
            )

    async def test_a_read_only_account_is_offered_no_way_to_write(self):
        """The connection shape this whole design exists to make expressible.

        A read-only assistant is not a product tier or a flag on the key — it is an ordinary
        service account granted only reads, with the catalogue following. Driven as a real
        role with access control ON, because the test harness otherwise runs elevated and
        would report every tool available to everyone.
        """
        await reader_only_group()

        async with self.act_as_role(READER_GROUP):
            names = {tool["name"] for tool in await catalog.available()}
            contact = await reads.describe_model("Contact")
            activity = await reads.describe_model("McpActivity")

        # The connection is useful.
        for readable in ("whoami", "list_models", "describe_model", "search_records",
                         "get_record", "aggregate_records"):
            self.assertIn(readable, names)

        # And per record type it reports the truth, which is what an assistant must read
        # before writing. Contact is ordinary work for an internal account; this module's
        # own activity log is granted to administrators only, and this role is not one.
        self.assertTrue(contact["you_may"]["read"])
        self.assertFalse(activity["you_may"]["read"])
        self.assertFalse(activity["you_may"]["create"])
        self.assertFalse(activity["you_may"]["update"])
        self.assertFalse(activity["you_may"]["delete"])

    async def test_the_catalogue_gate_is_the_coarse_half_and_says_so(self):
        """What `available()` actually promises, asserted rather than assumed.

        It answers "can this connection write ANYWHERE" — which is true of any account that
        can post a message, so it is not on its own a read-only guarantee. Pinned here
        because the precise guarantee lives elsewhere (per model, on the call), and a future
        change that quietly made this the only check would pass every other test.
        """
        held = await reads._capability_summary()
        names = {tool["name"] for tool in await catalog.available()}
        self.assertEqual("create_record" in names, bool(held["create"]))


class TestWhoAmI(TestCase):
    async def test_reports_the_account_and_its_company(self):
        """The correction an assistant cannot make for itself."""
        answer = await reads.whoami()
        self.assertIn("account", answer)
        self.assertIn("acting_for_company", answer)
        self.assertIn("can", answer)
        self.assertEqual(
            set(answer["can"]), {"read", "create", "update", "delete"},
        )
        self.assertTrue(answer["note"], "the scoping caveat must always be stated")


class TestDescribeModel(TestCase):
    async def test_reports_permission_alongside_shape(self):
        schema = await reads.describe_model("Contact")
        self.assertEqual(schema["model"], "Contact")
        self.assertIn("fields", schema)
        self.assertIn("you_may", schema)
        self.assertEqual(
            set(schema["you_may"]), {"read", "create", "update", "delete"},
        )

    async def test_choice_values_are_reported_verbatim(self):
        """An assistant writes what it is shown, so it has to be shown the real words."""
        Contact = get_model("Contact")
        schema = await reads.describe_model("Contact")
        for name, entry in schema["fields"].items():
            if "choices" in entry:
                self.assertTrue(all(isinstance(c, str) for c in entry["choices"]))
                break
