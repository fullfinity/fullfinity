# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Turn a provider's transaction pull into reconciled-ready bank statement lines.

`sync_bank_account` is the one place a feed becomes accounting: it asks the account's
provider for booked transactions, dedups them against `IntegrationMapper` (keyed by the
provider's transaction id, or by an id the provider says it used before — `previous_ids`
— which is then re-keyed), and appends each as a `BankStatementLine` on a rolling
per-month `BankStatement` for the mapped journal — the exact records the existing bank
reconciliation workbench already consumes. It advances the account's throttle gate on
every run (success or failure) so a failing or rate-limited provider is never hammered.

Statements chain: each opens where the previous one closed, the journal's first one opens
at the provider's balance less what the feed then booked, and after every run the bank's
own balance is held against the latest statement's running balance
(`BankFeedAccount.balance_difference`).

Underscore-prefixed so it stays out of model discovery — it's a plain helper.
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import round_float

# First pull with no history: reach back this far. Providers with a server cursor ignore
# `date_from` and return from the start of their cursor instead.
_FIRST_LOOKBACK_DAYS = 90
# Re-pull an overlapping trailing window each run to catch late-posting / pending→booked
# promotion (cursor-less providers); dedup makes the overlap harmless.
_OVERLAP_DAYS = 7


async def sync_bank_account(account) -> int:
    """Pull and append booked transactions for one mapped, enabled feed account.
    Returns the number of new statement lines created."""
    # Everything below acts for the account's own company: the statements and lines it
    # creates, the currency it falls back to, the rate a line later posts at. The scheduled
    # job already wraps one company at a time; the Integration's "Sync Now" does not.
    await account.fetch_related("company")
    with as_company(account.company.id if account.company else None):
        return await _sync_bank_account(account)


async def _sync_bank_account(account) -> int:
    await account.fetch_related(
        "connection", "connection__integration", "journal", "journal__currency", "currency",
        "company", "company__currency",
    )
    connection = account.connection
    integration = connection.integration if connection else None
    journal = account.journal
    if not integration or not journal:
        return 0

    # One sync per account at a time, held to the end of the transaction. The dedup below
    # reads which provider ids are already booked and then writes new ones; two runs that
    # overlap (the scheduler and a "Sync Now") both read "not booked yet" and both append
    # the same transaction. A lock released before commit would not stop that.
    env = env_ctx.get()
    await env.conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"bank_feed_sync:{account.id}")

    now = datetime.now(timezone.utc)
    interval = await integration.bank_feed_min_interval()

    # The account's amounts land on the journal's statements and post to its bank account,
    # so they must be in the journal's currency — a dollar feed on a euro bank journal would
    # book every dollar as a euro.
    company_currency = account.company.currency if account.company else None
    currency = account.currency or company_currency
    journal_currency = journal.currency or company_currency
    if currency and journal_currency and currency.id != journal_currency.id:
        await account.update(
            status="Error",
            next_sync_after=now + timedelta(seconds=interval),
            sync_error=t(
                "This account is in {currency} but {journal} is in {journal_currency}. Map it to "
                "a journal in {currency}.",
                currency=currency.name,
                journal=journal.display_name,
                journal_currency=journal_currency.name,
            ),
        )
        return 0
    currency_id = currency.id if currency else None

    # The window is counted in the account's company's days — the bank books in its local day.
    if account.last_synced:
        date_from = await company_date(account.last_synced, account.company_id) - timedelta(days=_OVERLAP_DAYS)
    else:
        date_from = await company_today(account.company_id) - timedelta(days=_FIRST_LOOKBACK_DAYS)

    try:
        result = await integration.fetch_bank_transactions(account, date_from=date_from)
    except Exception as exc:
        # Record on the account + connection and advance the gate so a broken/rate-
        # limited provider isn't retried every tick. Providers that detect a lapsed
        # consent set connection.status = "Reauth Required" themselves before raising.
        logger.warning("bank feed: fetch failed for account %s: %s", account.id, exc)
        await account.update(
            status="Error",
            next_sync_after=now + timedelta(seconds=interval),
            sync_error=str(exc)[:500],
        )
        if connection and connection.status == "Connected":
            await connection.update(error_message=str(exc)[:500])
        return 0

    Mapper = get_model("IntegrationMapper")
    BankStatement = get_model("BankStatement")
    BankStatementLine = get_model("BankStatementLine")

    first_feed = not await BankStatement.filter(
        Q(journal=journal) & Q(company=account.company)
    ).exists()

    created = 0
    created_total = 0.0
    touched = {}
    unusable = 0
    foreign = []
    to_review = []

    def _usable(txn):
        """The transaction's `(id, amount, date)` when it can be booked here, else None —
        counted as unusable, or as foreign when it is in another currency than the
        account's (left unbooked AND unmapped, so a later sync picks it up once the account
        is sorted out)."""
        nonlocal unusable
        ext = txn.get("external_id")
        amount = txn.get("amount")
        txn_date = txn.get("date")
        if not ext or amount is None or not txn_date:
            unusable += 1
            return None
        txn_currency = txn.get("currency")
        if txn_currency and currency and txn_currency.upper() != (currency.name or "").upper():
            foreign.append(str(ext))
            return None
        return str(ext), amount, txn_date

    # Every id this pull reports a transaction UNDER. A previous id (below) is only claimed
    # when no transaction in this pull currently answers to it — otherwise one transaction
    # could take over another's line.
    current_ids = {
        str(txn.get("external_id"))
        for txn in (result.get("transactions") or []) + (result.get("modified") or [])
        if txn.get("external_id")
    }

    # What this pull says about each transaction, by id — so a note about a line claimed
    # under a previous id can name the claiming transaction's own figures.
    reported = {}
    for txn in (result.get("transactions") or []) + (result.get("modified") or []):
        if txn.get("external_id") and txn.get("amount") is not None and txn.get("date"):
            reported[str(txn["external_id"])] = (txn["amount"], txn["date"])

    # Lines claimed under a previous id in this pull (mapper id → (line, claiming id)), and
    # the transactions that ALSO named that previous id (mapper id → [(id, amount, date)]).
    claims = {}
    sharers = {}
    # Claimed lines already settled whose figures differ from their claimant: left as
    # reconciled, and noted.
    stale_claims = set()

    async def _line_of(mapper):
        """The statement line a mapper books, on THIS account's journal — or None. A previous
        id is the bank's own reference, which another bank (another account on the same
        provider) can reuse; it never reaches a line on another journal."""
        line = await BankStatementLine.filter(id=int(mapper.local_id)).first()
        if line:
            await line.fetch_related("statement")
            if line.statement is None or line.statement.journal_id != journal.id:
                return None
        return line

    async def _find_mapper(ext, txn=None):
        """The mapper booking this transaction, by its id — or, failing that, by an id the
        provider says it was stored under before (`previous_ids`: a provider that changed
        which of the vendor's ids it keys on). A mapper found that way is re-keyed to the
        current id, so the next sync finds it directly and the old id is free again; the old
        id is kept on it (`previous_remote_id`).

        That old id was not always one transaction: keyed on a bank reference two movements
        shared, the earlier code stored the first and skipped the second as a duplicate. So
        the line is claimed by whichever transaction names the old id first, and any OTHER
        transaction naming it — in this pull, or in a later one after the claim — is booked
        as a new line and recorded as a sharer, for a note on the account: the claimed line
        may carry the other one's figures."""
        mapper = await Mapper.filter(
            integration=integration, model="BankStatementLine", remote_id=ext
        ).first()
        if mapper or not txn:
            return mapper
        for previous in txn.get("previous_ids") or []:
            previous = str(previous) if previous else None
            if not previous or previous == ext or previous in current_ids:
                continue
            mapper = await Mapper.filter(
                integration=integration, model="BankStatementLine", remote_id=previous
            ).first()
            if mapper:
                line = await _line_of(mapper)
                if line is None:
                    continue
                await mapper.update(remote_id=ext, previous_remote_id=previous)
                claims[mapper.id] = (line, ext)
                return mapper
            claimed = await Mapper.filter(
                integration=integration, model="BankStatementLine", previous_remote_id=previous
            ).all()
            for other in claimed:
                if other.remote_id != ext and await _line_of(other) is not None:
                    amount, txn_date = reported.get(ext, (txn.get("amount"), txn.get("date")))
                    sharers.setdefault(other.id, (other, []))[1].append((ext, amount, txn_date))
        return None

    async def _mapped_line(ext, txn=None):
        mapper = await _find_mapper(ext, txn)
        if not mapper:
            return None, None
        line = await BankStatementLine.filter(id=int(mapper.local_id)).first()
        if line:
            await line.fetch_related("statement")
        return mapper, line

    async def _follow(line, amount, txn_date, description):
        """Bring an unsettled line to the bank's figures, moving it to the statement of its
        new month when the date leaves the one it is on."""
        vals = {"amount": amount, "date": txn_date, "description": description}
        touched[line.statement.id] = line.statement
        if not (line.statement.date_from <= txn_date <= line.statement.date_to):
            statement = await _rolling_statement(journal, account.company, txn_date, currency_id, account)
            touched[statement.id] = statement
            vals["statement"] = statement.id
        await line.update(**vals)

    def _is_settled(line):
        """A line the accountant has already acted on: matched to a payment, posted to the
        ledger, or on a statement agreed with the bank. The feed never rewrites one."""
        return (
            line.status == "Matched"
            or bool(line.entry_id)
            or bool(line.payment_id)
            or (line.statement is not None and line.statement.state == "Reconciled")
        )

    async def _book(ext, amount, txn_date, txn):
        nonlocal created, created_total
        statement = await _rolling_statement(journal, account.company, txn_date, currency_id, account)
        touched[statement.id] = statement
        line = await BankStatementLine.create(
            statement=statement.id,
            date=txn_date,
            description=(txn.get("description") or "")[:255] or None,
            reference=(txn.get("reference") or ext)[:100],
            amount=amount,
            currency=currency_id,
        )
        await Mapper.create(
            integration=integration.id,
            model="BankStatementLine",
            local_id=str(line[0].id),
            remote_id=ext,
        )
        created += 1
        created_total += amount

    for txn in result.get("transactions") or []:
        if txn.get("pending"):
            continue  # only booked transactions become statement lines
        usable = _usable(txn)
        if not usable:
            continue
        ext, amount, txn_date = usable
        mapper = await _find_mapper(ext, txn)
        if mapper:
            claim = claims.get(mapper.id)
            # A line just claimed under a previous id was stored from whatever transaction
            # carried that id first — perhaps not this one. It follows this transaction
            # while nobody has acted on it; a settled one is left as reconciled and noted.
            if claim:
                line = claim[0]
                if abs(line.amount - amount) >= 1e-9 or line.date != txn_date:
                    if _is_settled(line):
                        stale_claims.add(mapper.id)
                    else:
                        await _follow(line, amount, txn_date, (txn.get("description") or "")[:255] or None)
            continue
        await _book(ext, amount, txn_date, txn)

    # The bank corrected a transaction it had already reported (a cursor provider says so
    # once, then moves on). The imported line follows while nobody has acted on it; a
    # settled one is left exactly as reconciled and recorded for someone to reverse
    # deliberately — rewriting it would change figures already agreed with the bank.
    for txn in result.get("modified") or []:
        if txn.get("pending"):
            continue
        usable = _usable(txn)
        if not usable:
            continue
        ext, amount, txn_date = usable
        mapper, line = await _mapped_line(ext, txn)
        if not mapper:
            await _book(ext, amount, txn_date, txn)  # never booked: it is new to us
            continue
        if not line:
            continue  # the line was deleted here on purpose; nothing to follow
        description = (txn.get("description") or "")[:255] or None
        unchanged = (
            abs(line.amount - amount) < 1e-9 and line.date == txn_date and line.description == description
        )
        if unchanged:
            continue
        if _is_settled(line):
            to_review.append(
                t(
                    "{date} {reference}: the bank changed this reconciled transaction to {amount} "
                    "on {new_date}.",
                    date=readable_date(line.date),
                    reference=line.reference or ext,
                    amount=f"{amount:.2f}",
                    new_date=readable_date(txn_date),
                )
            )
            continue
        await _follow(line, amount, txn_date, description)

    # A line claimed under a previous id that other transactions also named: the earlier
    # code booked one of them and dropped the rest as duplicates, so the line may have been
    # reconciled against the wrong one. Each extra transaction was booked as a new line;
    # the note says which is which. A settled claimed line whose figures differ from its
    # claimant is noted even with no other transaction in sight.
    for mapper_id, (mapper, others) in sharers.items():
        # Read afresh: the line may have just followed its claimant.
        line = await _line_of(mapper)
        if line is None:
            continue
        first_amount, first_date = reported.get(mapper.remote_id, (line.amount, line.date))
        stale_claims.discard(mapper_id)
        settled_apart = _is_settled(line) and (
            abs(line.amount - first_amount) >= 1e-9 or line.date != first_date
        )
        for _other_ext, other_amount, other_date in others:
            if settled_apart:
                to_review.append(
                    t(
                        "{date} {reference}: this reconciled line of {line_amount} was imported "
                        "as one transaction, but the bank reports two under its reference — "
                        "{first_amount} on {first_date}, now linked to this line, and "
                        "{second_amount} on {second_date}, imported as a new line. Reverse the "
                        "reconciliation if it was matched against the wrong one.",
                        date=readable_date(line.date),
                        reference=line.reference or mapper.remote_id,
                        line_amount=f"{line.amount:.2f}",
                        first_amount=f"{first_amount:.2f}",
                        first_date=readable_date(first_date),
                        second_amount=f"{other_amount:.2f}",
                        second_date=readable_date(other_date),
                    )
                )
            else:
                to_review.append(
                    t(
                        "{date} {reference}: the bank reports two transactions under the "
                        "reference this line was imported with — {first_amount} on "
                        "{first_date}, which this line follows, and {second_amount} on "
                        "{second_date}, imported as a new line. Check each is reconciled "
                        "against the right payment.",
                        date=readable_date(line.date),
                        reference=line.reference or mapper.remote_id,
                        first_amount=f"{first_amount:.2f}",
                        first_date=readable_date(first_date),
                        second_amount=f"{other_amount:.2f}",
                        second_date=readable_date(other_date),
                    )
                )
    for mapper_id in stale_claims:
        line, ext = claims[mapper_id]
        amount, txn_date = reported[ext]
        to_review.append(
            t(
                "{date} {reference}: the bank changed this reconciled transaction to {amount} "
                "on {new_date}.",
                date=readable_date(line.date),
                reference=line.reference or ext,
                amount=f"{amount:.2f}",
                new_date=readable_date(txn_date),
            )
        )

    # The bank withdrew a transaction (a reversal of its own error, a duplicate it pulled).
    for removed in result.get("removed") or []:
        ext = str(removed)
        mapper, line = await _mapped_line(ext)
        if not mapper:
            continue
        if line and _is_settled(line):
            to_review.append(
                t(
                    "{date} {reference}: the bank withdrew this reconciled transaction of {amount}.",
                    date=readable_date(line.date),
                    reference=line.reference or ext,
                    amount=f"{line.amount:.2f}",
                )
            )
            continue
        if line:
            touched[line.statement.id] = line.statement
            await line.delete()
        await mapper.delete()

    balance = result.get("balance")
    if touched:
        await _chain_opening_balances(
            journal,
            account.company,
            touched,
            seed=(balance - created_total) if (first_feed and balance is not None) else None,
        )

    problems = []
    if unusable:
        problems.append(
            t_plural(
                "{count} transaction came without an id, a date or an amount and was not imported.",
                "{count} transactions came without an id, a date or an amount and were not imported.",
                count=unusable,
            )
        )
    if foreign:
        problems.append(
            t_plural(
                "{count} transaction is not in {currency} and was not imported ({ids}).",
                "{count} transactions are not in {currency} and were not imported ({ids}).",
                count=len(foreign),
                currency=currency.name if currency else "",
                ids=summarize_list(foreign, limit=3, separator=", "),
            )
        )
        logger.warning("bank feed: account %s skipped foreign-currency transactions %s", account.id, foreign)

    # Kept until someone clears it: a provider reports a correction once, so a message that
    # the next sync overwrote would be the only trace of a reconciled line now wrong.
    review = account.changes_to_review
    if to_review:
        review = "\n".join(([review] if review else []) + to_review)

    vals = {
        "status": "Error" if (problems or review) else "Active",
        "sync_error": "\n".join(problems) or None,
        "changes_to_review": review,
        "last_synced": now,
        "next_sync_after": now + timedelta(seconds=interval),
    }
    if result.get("cursor") is not None:
        vals["sync_cursor"] = result["cursor"]
    if balance is not None:
        vals["balance"] = balance
        vals["balance_date"] = now
        if result.get("balance_currency") and not account.currency:
            Currency = get_model("Currency")
            cur = await Currency.filter(name=result["balance_currency"]).first()
            if cur:
                vals["currency"] = cur.id
        # Hold the bank's own balance against what the feed has booked: the latest
        # statement's running balance. Anything left over is a transaction missed, booked
        # twice or booked at the wrong amount — what a reconciliation exists to catch.
        latest = await BankStatement.filter(
            Q(journal=journal) & Q(company=account.company)
        ).order_by("date_to DESC", "id DESC").first()
        # Same currency, not converted: the account's currency was checked against the
        # journal's above, and its statements are in the journal's — compared only when the
        # statement says so too (a hand-made one could name another).
        if latest and latest.currency_id == currency_id:
            statement_balance = latest.computed_balance
            rounding = currency.rounding if currency else 0.01
            vals["balance_difference"] = round_float(balance - statement_balance, rounding=rounding)
    await account.update(**vals)
    if connection:
        await connection.update(last_synced=now)
    return created


async def _chain_opening_balances(journal, company, touched, seed=None):
    """Make each statement of this journal open where the one before it closed, from the
    earliest statement this sync wrote to onwards.

    A rolling statement used to open at zero, so its running balance was the month's net
    movement rather than the bank's balance; and a line booked late into last month left
    this month's opening stale. Reconciled statements carry figures already agreed with the
    bank and are left as they are — what follows one opens from its balance as reconciled.

    `seed` is the opening of the journal's very first statement, on the run that creates
    it: the provider's balance less everything that run booked."""
    BankStatement = get_model("BankStatement")
    earliest = min(statement.date_from for statement in touched.values())
    statements = await BankStatement.filter(
        Q(journal=journal) & Q(company=company)
    ).order_by("date_from ASC", "id ASC").all()
    previous = None
    for statement in statements:
        if statement.date_from >= earliest and statement.state != "Reconciled":
            if previous is not None:
                opening = previous.computed_balance
            elif seed is not None:
                opening = seed
            else:
                opening = statement.opening_balance
            if abs(opening - statement.opening_balance) > 1e-9:
                await statement.update(opening_balance=opening)
                statement = await BankStatement.filter(id=statement.id).first()
        previous = statement


async def _rolling_statement(journal, company, day, currency_id, account):
    """Get or create the open bank statement that a transaction dated `day` belongs to —
    one rolling statement per journal per calendar month. Feed lines accrue onto it until
    the accountant reconciles it, mirroring how a monthly bank statement reads. A
    Reconciled statement is closed: a line booked into its month afterwards starts a new
    one rather than changing figures the accountant already agreed with the bank."""
    BankStatement = get_model("BankStatement")
    first = day.replace(day=1)
    nextm = first.replace(year=first.year + 1, month=1) if first.month == 12 else first.replace(month=first.month + 1)
    last = nextm - timedelta(days=1)

    statement = await BankStatement.filter(
        Q(journal=journal)
        & Q(company=company)
        & Q(date_from=first)
        & Q(state__in=["Draft", "Processing"])
    ).first()
    if statement:
        return statement

    label = account.name or (journal.name if journal else "Bank")
    created = await BankStatement.create(
        # A default reference the user may rename — `2026-11`, not `Nov 2026`: one form for
        # every reader, and English month names were frozen into it. The statement's own
        # date_from/date_to carry the real dates, shown per reader.
        name=f"{label} — {first:%Y-%m}",
        journal=journal.id,
        company=company.id if company else None,
        date_from=first,
        date_to=last,
        currency=currency_id,
        opening_balance=0.0,
        state="Draft",
    )
    return created[0]
