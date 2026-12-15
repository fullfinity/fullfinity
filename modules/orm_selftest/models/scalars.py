# SPDX-License-Identifier: Apache-2.0
"""Every scalar field type the ORM ships, and every flag that changes how one behaves.

The point of declaring them here rather than testing whichever fields an app happens to
have: the write path is generic — it dispatches on field metadata, not on which module
declared the field — so a defect in it is a defect in a TYPE or a FLAG, reproducible on a
model of four lines. Every ORM bug found during the columnar migration was of that shape
(an async converter handed to a column setter, a mirror that could never read as null and
so was never refreshed). None of them needed a real business model to surface; each needed
exactly one field declared exactly this way.

So this file is the enumeration, and `tests/test_field_matrix.py` asserts it stays the
enumeration — a field type or flag that appears in the tree and not here fails that test.
"""

from fullfinity.engine.base import *


class OrmScalar(Model):
    """One field of every scalar type, with nothing else going on.

    Deliberately plain: when a type's round-trip breaks, the failure should name the type
    and not make anyone wonder which of six interacting features caused it.
    """

    _verbose_name = "ORM Scalar"
    # An ORM fixture: `state` is one Selection among every scalar type, round-tripped as a
    # value. The freeze primitive is exercised by its own zoo model (computes.py).
    _controlled_edits = []
    _name_field = "name"

    name = Char(max_length=255, required=True, description="Name")
    note = Text(description="Note")
    secret = Encrypted(max_length=255, description="Secret")
    count = Integer(description="Count")
    big_count = BigInt(description="Big Count")
    ratio = Float(description="Ratio")
    # `nullable=True`: blank is a value of its own, distinct from zero — a reading not taken,
    # a cap not set. Every other number reads 0 when unset and its column forbids NULL.
    reading = Float(nullable=True, description="Reading")
    cap = Integer(nullable=True, description="Cap")
    allowance = Monetary(currency_field="currency", nullable=True, description="Allowance")
    price = Monetary(currency_field="currency", description="Price")
    currency = ManyToOne(
        "Currency", related_name="orm_scalars", on_delete="SET NULL", description="Currency"
    )
    enabled = Boolean(description="Enabled")
    start_date = Date(description="Start Date")
    start_time = Datetime(description="Start Time")
    state = Selection(
        choices=["Draft", "Confirmed", "Done"], default="Draft", description="State"
    )
    payload = JSON(description="Payload")
    document = File(description="Document")
    blob = Binary(description="Blob")


class OrmRequiredFile(Model):
    """A required field whose converter is ASYNC.

    `File` creates an attachment row on the way to storage, so its conversion cannot happen
    inline with the other columns — which means a supplied file is NOT yet in the row when
    validation runs. Judging required-ness on the row alone therefore called an uploaded
    image missing, and blocked saving a product image the user had just picked.

    The only field type in the tree with this property, and the zoo had no model for it.
    """

    _verbose_name = "ORM Required File"

    name = Char(max_length=255, required=True, description="Name")
    document = File(required=True, description="Document")


def _callable_default(record):
    """A default computed per record at create time.

    Distinct from a constant one in a way that matters: a constant is applied by the
    additive migration at ADD COLUMN and is visible to `get_config`, a callable is neither.
    """
    return f"derived-{record.name or 'anonymous'}"


class OrmFlags(Model):
    """The flags that change a field's behaviour, one field each.

    `unique` and `required` are declared together with their opposites so a test can assert
    the refusal AND the acceptance side by side — a constraint that never fires and a
    constraint that always fires both pass a test that only checks one direction.
    """

    _verbose_name = "ORM Flags"

    name = Char(max_length=255, required=True, description="Name")
    code = Char(max_length=64, unique=True, description="Code")
    optional_code = Char(max_length=64, description="Optional Code")

    constant_default = Char(max_length=64, default="constant", description="Constant Default")
    callable_default = Char(
        max_length=64, default=_callable_default, description="Callable Default"
    )
    number_default = Integer(default=42, description="Number Default")
    flag_default = Boolean(default=True, description="Flag Default")
    choice_default = Selection(
        choices=["Alpha", "Beta"], default="Beta", description="Choice Default"
    )

    # `precision` rounds the stored value — an ORM concern, not a display one: what the
    # column holds differs, so two records that "look equal" can compare unequal without it.
    # 4, not the declared default of 2 — a value equal to the default proves nothing.
    rounded = Float(precision=4, description="Rounded")
    # `setter` names the method that runs when a COMPUTED field is assigned. Without one a
    # computed field is read-only; with one, writing it pushes a value back through the
    # compute's inputs. It is the only way a derived field accepts a write at all.
    doubled = Integer(
        calculate="calc_doubled", setter="set_doubled", store=True, description="Doubled"
    )
    # `calculate_elevated` runs the compute with permissions lifted, for a value every user
    # must see even when the records behind it are not theirs to read.
    peer_total = Integer(
        calculate="calc_peer_total",
        calculate_elevated=True,
        store=True,
        description="Peer Total",
    )
    # `company_scoped` stores a per-company MAP in one column rather than a plain value, so
    # the same record answers differently depending on the company in force.
    per_company_note = Char(
        max_length=64, company_scoped=True, description="Per Company Note"
    )
    # Company-scoped WITH a default: a company that has no entry reads the default, as an
    # ordinary field does — a number's implicit 0, a selection's declared choice.
    per_company_level = Integer(company_scoped=True, description="Per Company Level")
    per_company_mode = Selection(
        ["Standard", "Express"], default="Standard", company_scoped=True,
        description="Per Company Mode",
    )
    # Derived from a company-scoped value, so it too is one company's answer.
    per_company_shout = Char(
        max_length=64, store=False, calculate="calc_per_company_shout",
        description="Per Company Shout",
    )

    frozen = Char(max_length=64, readonly=True, description="Frozen")
    indexed = Char(max_length=64, index=True, description="Indexed")
    # store=False: derived on every read, never a column, so it can never disagree with a
    # row — the one field kind the coherence question does not apply to.
    transient_label = Char(
        max_length=128, store=False, calculate="calc_transient_label", description="Label"
    )

    @Model.calculate("per_company_note")
    async def calc_per_company_shout(self):
        for record in self:
            record.per_company_shout = (record.per_company_note or "").upper()

    @Model.calculate("name", "code")
    async def calc_transient_label(self):
        for record in self:
            record.transient_label = f"{record.name}:{record.code or '-'}"

    @Model.calculate("number_default")
    async def calc_doubled(self):
        for record in self:
            record.doubled = record.number_default * 2

    async def set_doubled(self):
        """The inverse: writing `doubled` pushes the halved value back into its input."""
        for record in self:
            record.number_default = int(record.doubled / 2)

    @Model.validate("number_default")
    async def validate_number_default(self):
        """A model-level constraint, declared with the decorator rather than a field flag —
        the only way to express a rule the field types cannot."""
        if self.number_default is not None and self.number_default < 0:
            raise ValidationError(t("Number Default: must not be negative."))

    @Model.method
    async def action_bump(cls, records):
        """A method the UI can call by NAME (an action button's `properties.method`).
        The decorator is what makes it addressable from outside Python."""
        for record in records:
            await record.update(number_default=record.number_default + 1)
        return len(records)

    @Model.calculate("name")
    async def calc_peer_total(self):
        """Counts rows the CALLER may not be allowed to read — the reason for
        `calculate_elevated`. Without it this compute sees only the caller's own rows and
        every user gets a different answer for the same record."""
        OrmFlags = get_model("OrmFlags")
        total = await OrmFlags.filter().count()
        for record in self:
            record.peer_total = total
