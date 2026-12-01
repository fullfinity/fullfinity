# SPDX-License-Identifier: Apache-2.0
"""iCalendar (RFC 5545) — the calendar file attached to an invitation, a booking or a
registration, which a calendar client imports.

The one builder for every module that emails a calendar file (meetings, appointments,
events), so escaping, line folding and UTC handling are right in one place. It knows nothing
about the ORM: callers hand it plain values, which keeps the text format testable on its own.

What makes a client treat a second email as an UPDATE of the first, not a second event:
the same ``UID`` and a higher ``SEQUENCE``. A single occurrence of a series is addressed by
the series' UID plus a ``RECURRENCE-ID`` naming the slot it was generated for.
"""

from datetime import datetime, timezone, timedelta


def _escape(text):
    """TEXT value escaping (RFC 5545 §3.3.11): backslash, semicolon, comma, newline."""
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _param(text):
    """A parameter value (CN=…): quoted, with the characters a quoted value cannot hold removed."""
    return '"' + (text or "").replace('"', "'").replace("\n", " ").replace("\r", " ") + '"'


def _fold(line):
    """Fold a content line to 75 octets (RFC 5545 §3.1) — continuation lines start with a space.

    Folded on UTF-8 byte length, never inside a multi-byte character."""
    out = []
    current = ""
    size = 0
    limit = 75
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            out.append(current)
            current = " "
            size = 1
            limit = 75
        current += char
        size += width
    out.append(current)
    return "\r\n".join(out)


def _utc(value):
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y%m%dT%H%M%SZ")


def _date_prop(name, value, all_day):
    if all_day:
        return f"{name};VALUE=DATE:{value.strftime('%Y%m%d')}"
    return f"{name}:{_utc(value)}"


def rrule_for(recurrence, interval, count, until):
    """The RRULE that describes the series the meeting generates, or None.

    Mirrors ``Meeting.action_generate_recurrences``: the master is occurrence one, ``count``
    includes it, and ``until`` is inclusive of its date."""
    freq = {"Daily": "DAILY", "Weekly": "WEEKLY", "Monthly": "MONTHLY"}.get(recurrence or "")
    if not freq or (not count and not until):
        return None
    parts = [f"FREQ={freq}", f"INTERVAL={max(1, interval or 1)}"]
    if count:
        parts.append(f"COUNT={count}")
    else:
        parts.append(f"UNTIL={until.strftime('%Y%m%d')}T235959Z")
    return ";".join(parts)


def build_ics(
    *,
    method,
    uid,
    sequence,
    start,
    end,
    all_day=False,
    summary="",
    description="",
    location="",
    url="",
    organizer=None,
    attendees=(),
    rrule=None,
    recurrence_id=None,
    stamp=None,
):
    """One VEVENT wrapped in a VCALENDAR.

    ``method`` is ``REQUEST`` (an invitation or an update of one, answerable by its
    attendees), ``PUBLISH`` (a booking or registration the reader just adds to their
    calendar) or ``CANCEL``.
    ``organizer`` is ``(name, email)`` or None; ``attendees`` is ``[(name, email, partstat)]``
    with an iCalendar PARTSTAT (NEEDS-ACTION / ACCEPTED / DECLINED / TENTATIVE).
    Times are naive UTC or aware datetimes. An all-day meeting is written as dates, its end
    the day after its last day (DTEND is exclusive).
    """
    stamp = stamp or datetime.now(timezone.utc)
    if all_day:
        end_day = (end or start).date()
        end_value = datetime.combine(max(end_day, start.date()) + timedelta(days=1), datetime.min.time())
    else:
        end_value = end or start
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Fullfinity//Calendar//EN",
        "CALSCALE:GREGORIAN",
        f"METHOD:{method}",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"SEQUENCE:{int(sequence or 0)}",
        f"DTSTAMP:{_utc(stamp)}",
        _date_prop("DTSTART", start, all_day),
        _date_prop("DTEND", end_value, all_day),
    ]
    if recurrence_id is not None:
        lines.append(_date_prop("RECURRENCE-ID", recurrence_id, all_day))
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines.append(f"SUMMARY:{_escape(summary)}")
    if description:
        lines.append(f"DESCRIPTION:{_escape(description)}")
    if location:
        lines.append(f"LOCATION:{_escape(location)}")
    if url:
        lines.append(f"URL:{url}")
    if organizer and organizer[1]:
        lines.append(f"ORGANIZER;CN={_param(organizer[0])}:mailto:{organizer[1]}")
    for name, email, partstat in attendees:
        if not email:
            continue
        lines.append(
            f"ATTENDEE;CN={_param(name)};ROLE=REQ-PARTICIPANT;PARTSTAT={partstat};RSVP=TRUE:mailto:{email}"
        )
    lines.append("STATUS:CANCELLED" if method == "CANCEL" else "STATUS:CONFIRMED")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


# ---------------------------------------------------------------------------- reading
#
# The other direction: a calendar file someone SENT us — in practice an attendee's answer
# (METHOD:REPLY) that Gmail, Outlook or Apple Calendar mails to the ORGANIZER address when
# they press Yes / No / Maybe inside their own calendar. Only what an answer needs is read:
# the event's UID, the occurrence it is about, its SEQUENCE and each ATTENDEE's PARTSTAT.


def _unfold(text):
    """Content lines with RFC 5545 §3.1 folding undone (a line starting with a space or a
    tab continues the previous one). Tolerates bare LF line ends, as some clients send."""
    lines = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _split_line(line):
    """(NAME, {PARAM: value}, value) for one content line. A quoted parameter value may hold
    ':' and ';' (CN="Doe; Jane"), so the separators are found outside quotes only."""
    head, value, quoted = None, "", False
    for i, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            head, value = line[:i], line[i + 1:]
            break
    if head is None:
        return None, {}, ""
    parts, current, quoted = [], "", False
    for char in head:
        if char == '"':
            quoted = not quoted
            current += char
        elif char == ";" and not quoted:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    params = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        params[key.strip().upper()] = val.strip().strip('"')
    return parts[0].strip().upper(), params, value


def _mailto(value):
    """The address of a cal-address value ("mailto:Ann@Example.com" → "ann@example.com")."""
    value = (value or "").strip()
    if value.lower().startswith("mailto:"):
        value = value[7:]
    return value.strip().lower() or None


def _offset(text):
    """A UTC offset ("+0530", "-0800", "+053000") as a timedelta, or None."""
    text = (text or "").strip()
    if len(text) < 5 or text[0] not in "+-" or not text[1:5].isdigit():
        return None
    seconds = int(text[1:3]) * 3600 + int(text[3:5]) * 60
    if len(text) >= 7 and text[5:7].isdigit():
        seconds += int(text[5:7])
    return timedelta(seconds=seconds if text[0] == "+" else -seconds)


def _instants(value, params, zone_offsets):
    """The moment a DATE-TIME value names, as candidate naive-UTC datetimes — or, for a
    VALUE=DATE, the date itself in a one-item list.

    A UTC value ("…Z") is exact. A TZID is resolved through the IANA database when it is an
    IANA name; otherwise (Outlook writes Windows names, "Pacific Standard Time") through the
    VTIMEZONE the file carries, which gives the zone's standard and daylight offsets — both
    are returned, and a caller matches whichever names a real occurrence (two instants an
    hour apart can never both be occurrences of one series). A floating time is read as UTC.
    """
    value = (value or "").strip()
    if params.get("VALUE") == "DATE" or (len(value) == 8 and value.isdigit()):
        try:
            return [datetime.strptime(value[:8], "%Y%m%d").date()]
        except ValueError:
            return []
    try:
        local = datetime.strptime(value.rstrip("Zz")[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return []
    if value.upper().endswith("Z"):
        return [local]
    tzid = params.get("TZID")
    if tzid:
        try:
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(tzid)
        except Exception:
            zone = None
        if zone is not None:
            return [local.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)]
        offsets = zone_offsets.get(tzid) or []
        if offsets:
            return [local - off for off in offsets]
    return [local]


def parse_ics(text):
    """Read a calendar file into what an answer to an invitation needs::

        {"method": "REPLY",
         "events": [{"uid": "…", "sequence": 0,
                     "recurrence_ids": [datetime | date, …],   # empty: the whole event
                     "organizer": "org@…",
                     "attendees": [("ann@…", "ACCEPTED"), …]}]}

    Addresses are lowercased, PARTSTAT uppercased; times are naive UTC (see ``_instants``).
    Anything unreadable is skipped rather than raised — this reads mail from strangers.
    """
    method = None
    events = []
    zone_offsets = {}
    stack = []
    current = None
    pending_rids = []  # RECURRENCE-ID lines seen before the event's VTIMEZONE was complete
    tzid = None
    for line in _unfold(text):
        name, params, value = _split_line(line)
        if not name:
            continue
        if name == "BEGIN":
            component = value.strip().upper()
            stack.append(component)
            if component == "VEVENT":
                current = {"uid": None, "sequence": 0, "recurrence_ids": [], "organizer": None, "attendees": []}
            elif component == "VTIMEZONE":
                tzid = None
            continue
        if name == "END":
            component = value.strip().upper()
            if stack and stack[-1] == component:
                stack.pop()
            if component == "VEVENT" and current is not None:
                events.append(current)
                current = None
            continue
        inside = stack[-1] if stack else None
        if inside == "VCALENDAR" and name == "METHOD":
            method = value.strip().upper()
        elif inside == "VTIMEZONE" and name == "TZID":
            tzid = value.strip()
        elif inside in ("STANDARD", "DAYLIGHT") and name == "TZOFFSETTO" and tzid:
            off = _offset(value)
            if off is not None and off not in zone_offsets.setdefault(tzid, []):
                zone_offsets[tzid].append(off)
        elif inside == "VEVENT" and current is not None:
            if name == "UID":
                current["uid"] = value.strip()
            elif name == "SEQUENCE":
                try:
                    current["sequence"] = int(value.strip())
                except ValueError:
                    pass
            elif name == "RECURRENCE-ID":
                pending_rids.append((current, value, params))
            elif name == "ORGANIZER":
                current["organizer"] = _mailto(value)
            elif name == "ATTENDEE":
                address = _mailto(value)
                if address:
                    current["attendees"].append((address, (params.get("PARTSTAT") or "NEEDS-ACTION").upper()))
    # Resolved at the end: Outlook places its VTIMEZONE before the event, but nothing in the
    # format requires that.
    for event, value, params in pending_rids:
        event["recurrence_ids"] = _instants(value, params, zone_offsets)
    return {"method": method, "events": events}
