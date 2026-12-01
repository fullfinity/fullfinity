# SPDX-License-Identifier: Apache-2.0
import email.utils

from fullfinity.engine.base import *
from fullfinity.engine.logging import logger
from fullfinity.modules.core.ics import parse_ics


class MeetingCalendarReplyInbound(Model):
    """An attendee who answers an invitation inside Gmail, Outlook or Apple Calendar does not
    open our answer page: their calendar mails an iTIP REPLY (a text/calendar part with
    METHOD:REPLY and their PARTSTAT) to the invitation's ORGANIZER — which names the mailbox
    this install reads (`Meeting._build_ics`). It is taken in here, before threading and
    routing, and recorded as the attendee's answer.

    Claimed before the base's loop guard on purpose: the reply is machine-written mail, and
    Exchange marks it X-Auto-Response-Suppress, which the guard reads as an auto-responder.
    A REPLY that answers none of our meetings falls through to normal handling.
    """

    __inherit__ = "IncomingMailServer"

    async def _process_inbound_email(self, msg):
        calendars = _calendar_replies(msg)
        if calendars:
            sender = email.utils.parseaddr(msg.get("From") or "")[1]
            if _fails_dmarc(msg):
                # A forged From is the one way to answer for someone else; the receiving
                # mailbox has already judged it.
                logger.warning("Calendar reply claiming to be from %s failed DMARC; not recorded.", sender)
                return True
            Meeting = get_model("Meeting")
            recorded = 0
            for calendar in calendars:
                recorded += await Meeting.record_calendar_reply(calendar, sender)
            if recorded:
                return True
        return await super()._process_inbound_email(msg)


def _calendar_replies(msg):
    """Every METHOD:REPLY calendar the email carries — the text/calendar body part, and an
    attached .ics (Gmail sends both, with the same content; recording twice is harmless,
    the second finds the answer already given)."""
    found = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart":
            continue
        ctype = part.get_content_type()
        filename = (part.get_filename() or "").lower()
        if ctype not in ("text/calendar", "application/ics") and not filename.endswith(".ics"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        calendar = parse_ics(text)
        if calendar["method"] == "REPLY" and calendar["events"]:
            found.append(calendar)
    return found


def _fails_dmarc(msg):
    """True when the receiving mail server recorded a DMARC failure for this email
    (Authentication-Results, RFC 8601). Absent results are not a failure: not every mailbox
    stamps them."""
    for header in msg.get_all("Authentication-Results") or []:
        if "dmarc=fail" in " ".join(str(header).lower().split()):
            return True
    return False
