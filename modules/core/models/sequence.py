# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.models import elevate
from datetime import datetime


class Sequence(Model):
    _verbose_name = "Sequence"
    _track = True
    _name_field = "name"
    # The display name is the shape of the numbers this series produces (see
    # get_display_name), built from these — so any fetch that renders a Sequence has to
    # load them, however narrow its field list is.
    _display_name_fields = ("prefix", "suffix", "size", "reset_frequency")

    name = Char(max_length=255, description="Name", required=True)
    model = ManyToOne(
        "ModelRegistry",
        related_name="sequences",
        description="Model",
        on_delete="SET NULL",
        # A junction table carries no user-visible reference to number.
        filter="Q(is_through_table=False)",
        searchable=True,
    )
    prefix = Char(
        max_length=50,
        description="Prefix",
    )
    suffix = Char(
        max_length=50,
        description="Suffix",
    )
    next_number = Integer(
        description="Next Number",
        hint=(
            "Only used by generated names such as lot and serial numbers. Document "
            "numbers are derived from the documents that exist, so this has no effect "
            "on them."
        ),
        required=True,
        default=1,
    )
    size = Integer(
        description="Size of the Sequence",
        required=True,
        default=5,
    )
    reset_frequency = Selection(
        choices=["Never", "Daily", "Weekly", "Monthly", "Yearly"],
        description="Reset Frequency",
        default="Never",
        required=True,
    )

    async def create(cls, records):
        for rec in records:
            if not rec.get("name"):
                rec["name"] = rec.get("identifier", "Sequence")
        return await super().create(records)

    async def get_display_name(self) -> str:
        """The SHAPE of the numbers this series produces — `INV-2026-#####`.

        Not a preview of the next value. Document numbers are derived from the documents
        that exist, so a Sequence does not know what it will issue next without being
        told which model and which scope is asking — and the same series can be used by
        several. This used to render the stored counter, which for a derived series never
        moves: a company on its four-thousandth invoice saw its journal's numbering
        picker read `INV-2026-00001`, permanently.

        `#` per digit rather than zeros, so it cannot be mistaken for a real number.
        """
        for record in self:
            context = record._get_context(utc_now())
            formatted_prefix = record._format_pattern(record.prefix, context)
            formatted_suffix = record._format_pattern(record.suffix, context)

            record.display_name = f"{formatted_prefix}{'#' * (record.size or 1)}{formatted_suffix}"

    async def get_next(cls, identifier=None, date=None) -> str:
        """
        Generate and return the next sequence value based on identifier and date.
        """
        if identifier is None:
            raise UserError("An identifier is required to generate a sequence number.")

        with elevate():
            seq = await get_model("Sequence").filter(identifier=identifier).first()
            if not seq:
                raise UserError(t("Sequence with identifier {identifier} does not exist.", identifier=identifier))

            return await seq.generate_sequence(date)

    async def generate_sequence(self, date=None) -> str:
        """
        Generate and return the next sequence value, handling resets based on frequency.

        Handing out a number is a read-modify-write — read `next_number`, format it, store
        `next_number + 1` — and two requests that interleave inside it both read N, both
        format N, and both hand N to a different document. That is not a rare window: it is
        every pair of requests that overlap, and a storefront checkout overlaps with the
        cart refresh behind it as a matter of course, which is how one shop order and the
        empty cart that replaced it both became SO-2026-00022.

        So the sequence's own row is locked FIRST, before the counter is read, and the lock
        is held until the transaction commits. A concurrent generator blocks there and then
        reads the value the first one committed. The parent row is the lock point even for
        a per-period counter, because on the first document of a period the child row does
        not exist yet — two requests would both find nothing and both create it, and a lock
        can only be taken on a row that is already there.
        """
        date = self._coerce_date(date)
        context = self._get_context(date)
        date_key = self._get_date_key(date)

        # Re-read under the lock: `self` was loaded before it and may already be stale.
        locked = await get_model("Sequence").filter(id=self.id).select_for_update().first()
        if not locked:
            raise UserError(t("Sequence {name} no longer exists.", name=self.name))

        if date_key:  # If reset_frequency is set, track per period
            SequenceValue = get_model("SequenceValue")
            sequence_value = await SequenceValue.filter(sequence=self.id, date_key=date_key).first()
            if not sequence_value:
                sequence_value = (
                    await SequenceValue.create(sequence=self.id, date_key=date_key, next_number=1)
                )[0]

            sequence_number = str(sequence_value.next_number).zfill(locked.size)
            await sequence_value.update(next_number=sequence_value.next_number + 1)
        else:  # If reset_frequency is None, use global next_number
            sequence_number = str(locked.next_number).zfill(locked.size)
            await locked.update(next_number=locked.next_number + 1)

        formatted_prefix = self._format_pattern(locked.prefix, context)
        formatted_suffix = self._format_pattern(locked.suffix, context)

        return f"{formatted_prefix}{sequence_number}{formatted_suffix}"

    async def next_in_scope(
        self, model, field_name: str, scope: dict, date=None, issued: str = None
    ) -> str:
        """The next number for `field_name` on `model`, DERIVED from the documents.

        There is no counter to consult. The highest value already carrying this period's
        prefix, inside this scope, is what has been used; the next one is that plus one.

        A stored counter is a second opinion about the same fact, and it can be wrong —
        an import, a restore, or an API client writing its own numbers leaves it behind,
        and every document minted after that collides. Nothing here holds an opinion, so
        there is nothing to fall behind: a document arriving with SO-2026-00500 simply
        means the next one is 00501.

        The FORMAT is declared on this record (prefix, suffix, padding, reset frequency),
        never inferred from the previous value. Reading it back out of a string is
        ambiguous the moment there are no separators — in `INV08260001`, whether `0826`
        is the period or part of the counter cannot be known — and guessing wrong either
        restarts numbering or jumps it by millions.

        `scope` is the predicate the numbering runs within: `{"company": 3}` for a document
        numbered per company, `{"journal": 7}` per journal. It is also the lock: two
        documents numbering in different scopes never wait for each other, which is finer
        than serialising every document in the group on one row.
        """
        date = self._coerce_date(date)
        context = self._get_context(date)
        prefix = self._format_pattern(self.prefix, context)
        suffix = self._format_pattern(self.suffix, context)

        # Serialise the scope. Without it two concurrent posts both read the same highest
        # number and both compute the same next one, and the loser fails on the unique
        # constraint — correct, but a failure the user has to see. The lock is keyed on
        # the scope, so it is held only against documents that would actually clash.
        await self._lock_numbering_scope(scope, prefix, suffix)

        highest = await self._highest_numbered(model, field_name, scope, prefix, suffix)

        # `issued` is the last number this caller took from this same series but has not
        # written yet — a bulk create holds several rows in hand at once, and nothing it
        # is about to insert is visible to the query above.
        if issued:
            body = issued[len(prefix):] if prefix else issued
            if suffix and body.endswith(suffix):
                body = body[: -len(suffix)]
            if body.isdigit():
                highest = max(highest, int(body))

        return f"{prefix}{str(highest + 1).zfill(self.size)}{suffix}"

    async def _lock_numbering_scope(self, scope: dict, prefix: str = "", suffix: str = "") -> None:
        """Hold one RUN until this transaction settles.

        Keyed on the prefix and suffix as well as the scope, because those are what decide
        whether two records can collide — they are what `_highest_numbered` filters on.
        Scope alone is too coarse: an invoice and a bill in one company number from
        different series and would queue behind each other for no reason. Scope alone is
        also too FINE if it is finer than the unique constraint, which is why the scope
        is the constraint's own boundary and the series is expressed here instead.

        The MODEL is deliberately not part of the key. A run can span tables — a number
        copied into a second one, or two models pointed at one series — and a key naming
        the caller's model let two of them derive the same number at the same moment,
        which is the pair that collides.
        """
        env = env_ctx.get()
        key = self._run_key_for(scope, prefix, suffix)
        # A transaction-scoped advisory lock: it needs no row to exist (the first document
        # of a period has nothing to lock against) and Postgres releases it on commit or
        # rollback, so there is nothing to unlock and nothing to leak if the request fails.
        await env.conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", key)

    @staticmethod
    def _run_key_for(scope: dict, prefix: str, suffix: str) -> str:
        """The one key naming a run: what the numbering lock is taken on, and the order in
        which a transaction owing several numbers takes their locks."""
        return f"numbering:{prefix}:{suffix}:" + ":".join(
            f"{k}={v}" for k, v in sorted(scope.items())
        )

    def run_key(self, scope: dict, date=None) -> str:
        """The run a number for `scope` on `date` comes from (see `_run_key_for`)."""
        context = self._get_context(self._coerce_date(date))
        return self._run_key_for(scope, self._format_pattern(self.prefix, context),
                                 self._format_pattern(self.suffix, context))

    async def _highest_numbered(self, model, field_name, scope: dict, prefix, suffix) -> int:
        """The largest number already issued in this run for this period, or 0.

        Read across EVERY model numbering into this run, not just the caller's own table.
        A series is meant to live in one table, but a number COPIED into a second one is
        still there and still under that table's unique constraint — invoicing stamped a
        document's number onto its ledger entry for a long time — and so is any number an
        import or an API client wrote by hand. A model reading only its own rows sees a
        free number that is not free: a register session's closing summary took INV-00007
        in the sales journal, after which every invoice derived INV-00007 from the
        documents and died on the entry's constraint, with no counter to nudge past it.

        Read ELEVATED. "Which numbers has this run used" is a question about the
        documents, not about the ones this user is allowed to open — and record rules
        routinely narrow that. A salesperson sees only their own orders, so unelevated
        this reads their highest instead of the company's and hands back a number a
        colleague already holds: the unique constraint then rejects it and the user
        cannot create an order at all. Nothing here is returned to the caller except one
        integer, so the elevation exposes no row it would not otherwise see.
        """
        best = 0
        with elevate():
            for peer_model, peer_field in model._numbering_peers(field_name):
                query = peer_model.filter(**scope).include_archived()
                if prefix:
                    query = query.filter(**{f"{peer_field}__startswith": prefix})
                # Longest first: string ordering puts `SO-2026-9` above `SO-2026-00010`,
                # so the top row by name is not the highest NUMBER once padding is
                # exceeded.
                # The numbers only — never the records. Loading 200 documents hydrated each
                # one's calculated fields (an invoice's outstanding credits, its payment
                # history), over a second per post, all of it inside the scope lock above:
                # twenty people posting at once waited six seconds each, and it grew with
                # every document the company had issued.
                values = await (query.order_by(f"{peer_field} DESC").limit(200)
                                .values_list(peer_field, flat=True).all())
                for value in values:
                    if not value:
                        continue
                    body = value[len(prefix):] if prefix else value
                    if suffix and body.endswith(suffix):
                        body = body[: -len(suffix)]
                    if body.isdigit():
                        best = max(best, int(body))
        return best

    def _coerce_date(self, date=None):
        """Normalize the sequence date to a date/datetime so pattern formatting works.

        Callers pass whatever sits on the record's date field — which, on create from a
        JSON API payload or YAML demo/data, is an ISO *string* ("2026-01-01" or
        "2026-01-01T09:00:00"), not a date object. Coerce it once here so every consumer
        (_get_context, _get_date_key) can rely on strftime. Unparseable/blank → None,
        which both helpers already treat as "now".
        """
        if isinstance(date, str):
            try:
                return datetime.fromisoformat(date)
            except ValueError:
                return None
        return date

    def _get_context(self, date=None) -> dict:
        """
        Generate a context dictionary with the provided date/time values.
        If no date is provided, use the current date and time.
        """
        if date is None:
            date = utc_now()

        return {
            "year": date.strftime("%Y"),
            "y": date.strftime("%y"),
            "month": date.strftime("%m"),
            "day": date.strftime("%d"),
            "doy": date.strftime("%j"),
            "woy": date.strftime("%U"),
            "weekday": date.strftime("%w"),
            "h24": date.strftime("%H"),
            "h12": date.strftime("%I"),
            "min": date.strftime("%M"),
            "sec": date.strftime("%S"),
        }

    def _get_date_key(self, date=None) -> str:
        """
        Determine the date key based on the reset frequency.
        If reset_frequency is None, return None (no reset).
        """
        if self.reset_frequency is None or self.reset_frequency == "Never":
            return None  # No reset, use global sequence

        if date is None:
            date = utc_now()

        if self.reset_frequency == "Yearly":
            return date.strftime("%Y")
        elif self.reset_frequency == "Monthly":
            return date.strftime("%Y-%m")
        elif self.reset_frequency == "Weekly":
            return date.strftime("%Y-W%U")
        elif self.reset_frequency == "Daily":
            return date.strftime("%Y-%m-%d")
        return None

    def _format_pattern(self, pattern: str, context: dict) -> str:
        """
        Replace placeholders in the given pattern using the provided context.
        If no placeholders are found, return the pattern as a static string.
        """
        if not pattern:
            return ""
        try:
            return pattern % context  # Format only if placeholders exist
        except KeyError:
            return pattern  # Return as static string if no valid placeholders are found


class SequenceValue(Model):
    """
    Stores sequence values for different date periods.
    Only used if reset_frequency is set.
    """

    _verbose_name = "Sequence Value"
    _name_field = "sequence"

    sequence = ManyToOne(
        "Sequence",
        related_name="sequence_values",
        required=True,
        description="Sequence",
        on_delete="CASCADE",
    )
    date_key = Char(
        max_length=10,
        description="Date Key",
        required=True,
    )
    next_number = Integer(
        description="Next Number",
        required=True,
        default=1,
    )
