# SPDX-License-Identifier: Apache-2.0
"""The model-level switches — each one changes how the ORM treats an entire model.

Two of them are not written by hand at all: declaring an `active` Boolean makes a model
archivable, and declaring an `is_system` Boolean makes it system-protected. That is worth
modelling precisely because it is invisible — a model acquires the behaviour by declaring a
field, so nobody chooses it and nobody reviews it.
"""

from fullfinity.engine.base import *


class OrmArchivable(Model):
    """`_archivable` is DERIVED from declaring `active`.

    The archived filter, the three-dot Archive action and the default read filter all key
    on it, so a model gains the whole behaviour by naming one field.
    """

    _verbose_name = "ORM Archivable"

    name = Char(max_length=255, required=True, description="Name")
    active = Boolean(default=True, description="Active")


class OrmProtected(Model):
    """`_system_protected` is DERIVED from declaring `is_system`.

    Deleting a row flagged `is_system=True` is refused — the guard that stops a seeded
    record being removed. The flag is explicit DATA: seeds set it, nothing infers it.
    """

    _verbose_name = "ORM Protected"

    name = Char(max_length=255, required=True, description="Name")
    is_system = Boolean(default=False, description="System")


class OrmOrdered(Model):
    """`_order_by` — the default sort every unordered read inherits.

    Two keys, so the test can prove the SECOND is honoured: a single-key order passes
    whether or not the tail is applied.
    """

    _verbose_name = "ORM Ordered"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    sequence = Integer(default=10, description="Sequence")


class OrmTracked(Model):
    """`_track = True` — field changes are logged to the record's messages."""

    _verbose_name = "ORM Tracked"
    # An ORM fixture: `state` exists to be tracked into the record's messages, not to lock anything. The
    # freeze primitive is exercised by its own zoo model (computes.py).
    _controlled_edits = []
    _track = True

    name = Char(max_length=255, required=True, description="Name")
    state = Selection(choices=["Draft", "Done"], default="Draft", track=True, description="State")

    # The two halves of `track`'s three-valued default, side by side. Both are DERIVED, so
    # neither was edited by anyone; what separates them is whether the author called the
    # value an event. `name_length` says nothing and is dropped from the log — a rollup
    # moving is a consequence of the change that moved it, already logged on `name`.
    # `size` says `track=True` and keeps its line, which is the only way a derived value
    # (a `payment_status` reaching Paid) can still be one.
    name_length = Integer(calculate="_compute_from_name", store=True, description="Name Length")
    size = Selection(
        choices=["Short", "Long"],
        calculate="_compute_from_name",
        store=True,
        track=True,
        description="Size",
    )

    @Model.calculate("name")
    async def _compute_from_name(self):
        for record in self:
            record.name_length = len(record.name or "")
            record.size = "Long" if record.name_length > 3 else "Short"

    # Money, so the log has to resolve the currency the amount is HELD in before it can
    # print it — the entry carries that currency's symbol, placement and separators, and
    # without them an amount reaches the panel as whatever `str(float)` produces.
    currency = ManyToOne(
        "Currency", related_name="orm_tracked_records", on_delete="SET NULL",
        description="Currency",
    )
    amount = Monetary(currency_field="currency", description="Amount")

    # The same question asked of a currency that has NO COLUMN — the shape
    # `Contact.active_currency` uses (the acting company's currency, worked out per read).
    # Asking the database for `<field>__id` here compiles a JOIN on a column that does not
    # exist, and the driver error aborts the CALLER's transaction, not just the lookup —
    # three POS tests died that way on a change log entry they never asked for.
    live_currency = ManyToOne(
        "Currency",
        related_name="orm_tracked_live",
        store=False,
        calculate="_compute_live_currency",
        on_delete="SET NULL",
        description="Live Currency",
    )
    live_amount = Monetary(currency_field="live_currency", description="Live Amount")

    @Model.calculate("currency")
    async def _compute_live_currency(self):
        for record in self:
            record.live_currency = record.currency


# NOTE: there is no `_abstract` switch. The engine never reads such an attribute — the name
# appears only in a `getattr(model, "_abstract", False)` probe in test code, which made it
# LOOK supported. Declaring it does nothing and the model gets a table like any other, so a
# zoo model asserting otherwise would be pinning a feature that does not exist. Shared
# fields come from `__inherit__`, which is real and covered elsewhere.


class OrmLinked(Model):
    """A SELF-referential ManyToMany, which is the case `through_fields` exists for.

    Both ends point at the same model, so `warehouse`/`source_warehouse` cannot be inferred
    — the pair has to be named or the engine cannot tell which column is which side.
    """

    _verbose_name = "ORM Linked"

    name = Char(max_length=255, required=True, description="Name")
    peers = ManyToMany(
        "OrmLinked",
        related_name="peer_of",
        through="FkOrmLinkedPeer",
        through_fields=("node", "peer"),
        description="Peers",
    )
    # A count over the REVERSE side, which is read from the other end of the same link table.
    peer_of_count = Integer(aggregate=Count("peer_of"), store=False, description="Peer Of Count")


class FkOrmLinkedPeer(Model):
    """The join table, written by hand rather than generated.

    `_is_through_table` exempts a model from record rules — it is plumbing, and a rule
    applied to a join row would filter the relation rather than the records. Declared
    explicitly here; the engine also infers it for a table named by a `through=`.
    """

    _verbose_name = "ORM Linked Peer"
    _is_through_table = True

    node = ManyToOne(
        "OrmLinked", related_name="peer_links", on_delete="CASCADE", description="Node"
    )
    peer = ManyToOne(
        "OrmLinked", related_name="peered_by", on_delete="CASCADE", description="Peer"
    )


class OrmTranslatable(Model):
    """`translate=True` — the model gains a per-record, per-language overlay column.

    Declaring one translatable field is the whole opt-in: the metaclass adds a single JSON
    column holding every language for the row, keyed field -> language. The source value
    never leaves its own column, which is what keeps lookups, uniqueness and integrations
    working without anybody having to remember a rule.

    `code` sits beside `title` deliberately. It is the same type and it is NOT translatable,
    which is the distinction the whole feature turns on — no rule over the field type could
    separate a product name from the barcode declared two lines below it.
    """

    _verbose_name = "ORM Translatable"
    _name_field = "title"

    title = Char(max_length=255, required=True, description="Title", translate=True)
    body = Text(description="Body", translate=True)
    code = Char(max_length=64, description="Code")


class OrmPhoneBook(Model):
    """`phone=True` — a telephone number has ONE stored form (E.164).

    `number` beside `note`: the same type, and only one of them is a phone number. The
    flag is what makes "+1 (415) 555-0112" and "+14155550112" the same value — on the
    write path AND in both filter compilers — while `note` keeps exactly what was typed.
    """

    _verbose_name = "ORM Phone Book"
    _name_field = "number"

    number = Char(max_length=64, phone=True, description="Number")
    note = Char(max_length=64, description="Note")


class OrmLinkList(Model):
    """`url=True` — a web address a person follows is stored with its scheme.

    `site` beside `note`: the same type, and only one of them is a link. The flag makes a bare
    host typed as `acme.com` store as `https://acme.com` on every WRITE path (create, update,
    a queryset update), so the link it draws as opens — while a FILTER value is never
    rewritten (a search for "acme" stays a search for "acme") and `note` keeps what was typed.
    """

    _verbose_name = "ORM Link List"
    _name_field = "site"

    site = Char(max_length=255, url=True, description="Site")
    note = Char(max_length=255, description="Note")


class OrmSearchable(Model):
    """`searchable=True` — the column gets a full-text index the `__search` lookup is served by.

    `body` beside `note`: the same type, and only one is indexed. The LOOKUP works on both (it
    is a meaning, not an index); the flag decides only whether the database can answer it
    without reading every row — which is why the control is here.
    """

    _verbose_name = "ORM Searchable"
    _name_field = "body"

    body = Text(description="Body", searchable=True)
    note = Text(description="Note")


class OrmUntranslatable(Model):
    """The control: text fields, no `translate=True`, therefore NO overlay column.

    Most models are this. A model that holds only codes, references and numbers must not
    pay for a column it can never use.
    """

    _verbose_name = "ORM Untranslatable"

    name = Char(max_length=255, required=True, description="Name")
    note = Text(description="Note")


class OrmNumbered(Model):
    """`_numbering` — the engine fills a column from the documents that already exist.

    Two shapes matter and both are here: a column filled as the row is written
    (`when: "create"`), and one the model asks for later (`when: "assign"`), which is how
    a document that earns its reference at posting avoids spending one on every abandoned
    draft. The zoo has no company and constrains neither column, so both derive the same
    empty scope: one series for the whole install.
    """

    _verbose_name = "ORM Numbered"
    _numbering = {
        "reference": {
            "when": "create",
            "sequence": "orm_selftest_sequence",
            "date": None,
        },
        "posted_reference": {
            "when": "assign",
            "sequence": "orm_selftest_sequence",
            "date": None,
        },
    }

    name = Char(max_length=255, required=True, description="Name")
    reference = Char(max_length=50, description="Reference")
    posted_reference = Char(max_length=50, description="Posted Reference")
