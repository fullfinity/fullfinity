# SPDX-License-Identifier: Apache-2.0
"""A filter, sort or grouping a CLIENT sends is a read, and is held to what the user may read.

`serialize()` never sends a `write_only` field (reset tokens, TOTP secrets, API keys) and
withholds a `groups=`-gated one. But the query compiler used to accept either as a FILTER
from any client, so `Q(reset_token__startswith="Ab")` plus a count read the secret one
character at a time — trigger a reset for the admin, recover the token, own the install.
A relation path was joined with no regard for the joined model's ACL, read rule or company,
so a portal user could reach the same column through any readable model
(`WebPage` → `created_by__reset_token`), and a path into another company's rows matched
them.

The fix lives in the compiler (engine/query_access.py, called from `Q.parse` and
`QuerySet.order_by`) and keys on the `untrusted` mark the API boundary puts on a client's
query (`eval_client_q`, `order_by(..., untrusted=True)`). Server code is untouched.
"""

import os
import re

from fullfinity.engine.api.api import fetch_model_data
from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class ClientFilterSecretsTest(TestCase):
    async def test_internal_user_cannot_filter_users_on_reset_token(self):
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await fetch_model_data("User", filter_str="Q(reset_token__startswith='A')", counter=True)

    async def test_internal_user_cannot_filter_users_on_totp_secret(self):
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await fetch_model_data("User", filter_str="Q(totp_secret__isnull=False)", counter=True)

    async def test_admin_cannot_filter_on_a_secret_either(self):
        """write_only has no admin bypass in serialize(), so none in a filter."""
        async with self.act_as_role("core_admin"):
            with self.assertRaises(AccessError):
                await fetch_model_data("User", filter_str="Q(reset_token='x')", counter=True)

    async def test_a_secret_nested_in_a_combination_is_still_refused(self):
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "User", filter_str="Q(name='x') | ~Q(Q(reset_token__contains='a'))", counter=True
                )

    async def test_portal_user_cannot_reach_a_secret_through_a_readable_model(self):
        async with self.act_as_role("core_portal"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "WebPage", filter_str="Q(created_by__reset_token__startswith='A')", counter=True
                )

    async def test_a_link_s_own_column_is_not_a_read_of_what_it_names(self):
        """`created_by__isnull` asks about this row's foreign key; `created_by__name` reads
        the user. A role that cannot read users may ask the first (the Open Shifts board's
        "nobody has taken it" was refused) and still not the second."""
        async with self.act_as_role("core_portal"):
            await fetch_model_data("WebPage", filter_str="Q(created_by__isnull=False)", counter=True)
            with self.assertRaises(AccessError):
                await fetch_model_data("WebPage", filter_str="Q(created_by__name='Admin')", counter=True)

    async def test_ordering_by_a_secret_is_refused(self):
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await fetch_model_data("User", order_by=["reset_token ASC"], fields=["id", "name"])

    async def test_grouping_by_a_secret_is_refused(self):
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "User",
                    group_fields=[{"field": "reset_token"}],
                    measure="Count",
                    mode="count",
                    model_registry={"reset_token": {"type": "Char"}},
                )

    async def test_server_code_still_filters_on_its_own_secrets(self):
        """Auth looks a user up by token digest — an unmarked (server) Q is not checked."""
        User = get_model("User")
        async with self.act_as_role("core_internal"):
            await User.filter(Q(reset_token__startswith="A")).count()
            await User.filter(reset_token="nope").count()


class ClientFilterJoinIsolationTest(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        user = await self.role_user("core_internal")
        self.home_cid = user.default_company_id
        other = await Company.create(name="Client Query Other Co")

        # A child in the user's company whose parent ends up private to ANOTHER company.
        # The write gate refuses that reference outright, so it is reached the way it is
        # reached in production: the parent was shared, then re-companied.
        self.hidden_parent = (await Contact.create(name="Zq Hidden Parent Corp", entity_type="Company"))[0]
        self.child = (
            await Contact.create(name="Zq Child Of Hidden", company=self.home_cid, parent=self.hidden_parent.id)
        )[0]
        await self.hidden_parent.update(company=other.id)

        self.shared_parent = (await Contact.create(name="Zq Shared Parent Corp", entity_type="Company"))[0]
        self.child_of_shared = (
            await Contact.create(name="Zq Child Of Shared", company=self.home_cid, parent=self.shared_parent.id)
        )[0]
        # And a child of the shared parent that is private to the other company.
        self.hidden_child = (await Contact.create(name="Zq Hidden Child", parent=self.shared_parent.id))[0]
        await self.hidden_child.update(company=other.id)

    async def _ids(self, filter_str, **kw):
        rows, _ = await fetch_model_data("Contact", filter_str=filter_str, fields=["id", "name"], **kw)
        return {row["id"] for row in rows}

    async def test_a_join_into_another_companys_rows_does_not_match_them(self):
        async with self.act_as_role("core_internal"):
            self.assertEqual(await self._ids("Q(parent__name__startswith='Zq Hidden')"), set())
            # The negation reveals nothing either: guessing the hidden parent's name right
            # and guessing it wrong give the same answer (it used to drop the child).
            right = await self._ids("Q(name__startswith='Zq Child') & ~Q(parent__name='Zq Hidden Parent Corp')")
            wrong = await self._ids("Q(name__startswith='Zq Child') & ~Q(parent__name='Something Else')")
            self.assertIn(self.child.id, wrong)
            self.assertEqual(right, wrong)

    async def test_a_legitimate_relational_filter_still_matches(self):
        async with self.act_as_role("core_internal"):
            self.assertEqual(
                await self._ids("Q(parent__name__startswith='Zq Shared')"), {self.child_of_shared.id}
            )
            # Sorting by the relation, as a list column header does, still runs.
            ids = await self._ids("Q(name__startswith='Zq Child')", order_by=["parent DESC"])
            self.assertIn(self.child_of_shared.id, ids)

    async def test_a_to_many_path_matches_only_readable_children(self):
        async with self.act_as_role("core_internal"):
            self.assertEqual(await self._ids("Q(contacts__name='Zq Child Of Shared')"), {self.shared_parent.id})
            # Another company's child is not there to be found...
            self.assertEqual(await self._ids("Q(contacts__name='Zq Hidden Child')"), set())
            # ...nor to be excluded by (the correlated NOT EXISTS form).
            self.assertIn(
                self.shared_parent.id,
                await self._ids("Q(name='Zq Shared Parent Corp') & ~Q(contacts__name='Zq Hidden Child')"),
            )


class ClientFilterEntryPointGate(TestCase):
    """Every API surface turns a client's string into a Q with `eval_client_q`.

    A route that called `eval_q` would compile the client's filter as if the server wrote
    it, and nothing would say so — the query just answers. So the surfaces are scanned.
    """

    async def test_no_api_surface_evaluates_a_client_filter_as_trusted(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        surfaces = [os.path.join(root, "engine", "api"), os.path.join(root, "engine", "assistant")]
        for base in ("modules", "enterprise"):
            base_dir = os.path.join(root, base)
            if not os.path.isdir(base_dir):
                continue
            for module in os.listdir(base_dir):
                for sub in ("routes", "services", "controllers"):
                    surfaces.append(os.path.join(base_dir, module, sub))
        offenders = []
        call = re.compile(r"(?<![\w.])eval_q\(")
        for surface in surfaces:
            for dirpath, _dirs, files in os.walk(surface):
                for name in files:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    with open(path, encoding="utf-8") as handle:
                        for lineno, line in enumerate(handle, 1):
                            # A string the server itself stores (a document type's own
                            # filter) is not a client's — say so on the line.
                            if call.search(line) and "def eval_q" not in line and "# server-authored" not in line:
                                offenders.append(f"{os.path.relpath(path, root)}:{lineno}")
        self.assertEqual(
            offenders,
            [],
            "An API surface parses a client filter with eval_q — use eval_client_q so its "
            "paths are access-checked: " + ", ".join(offenders),
        )
