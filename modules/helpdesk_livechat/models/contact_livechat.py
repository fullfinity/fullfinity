# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ContactLivechat(Model):
    """Marks a contact that exists only because an anonymous visitor typed an address into the
    chat widget.

    Nothing about that address is verified — anyone can type anyone's email. So an anonymous
    chat never attaches to an EXISTING contact (that would author the stranger's messages as
    the real customer, thread them into that customer's history, and mail the transcript to
    them); it gets a contact of its own, flagged here. A returning anonymous visitor reuses the
    flagged contact for their address, so repeat chats do not mint a duplicate each time — but
    a flagged contact is never matched by anything that trusts identity.
    """

    __inherit__ = "Contact"

    livechat_unverified = Boolean(
        default=False,
        description="Unverified Chat Visitor",
        hint="Created from the live chat widget by a visitor who was not signed in. The email "
             "address was typed, not verified.",
    )
