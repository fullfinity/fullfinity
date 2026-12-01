# SPDX-License-Identifier: Apache-2.0
# How an outbound email is dressed. One vocabulary, read by the producer (who decides) and by
# delivery (which applies it):
#   Personal      — a person writing to a person: a reply typed on a record, a helpdesk agent's
#                   answer. Sent the way a mail client sends it — the text and the author's
#                   signature, no banner, no card. Branded chrome on a one-line reply reads as a
#                   form letter, lands in Gmail's Promotions tab, and every reply quotes the whole
#                   frame back, card inside card.
#   Branded       — a document or system email: a quote, an invoice, an invitation, a reset
#                   link. The company's logo above the body and its address beneath it.
#   Custom Design — the body is a finished design of its own (a campaign) and is sent as is.
EMAIL_LAYOUTS = ["Personal", "Branded", "Custom Design"]
