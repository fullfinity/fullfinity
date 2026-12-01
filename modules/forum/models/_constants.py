# SPDX-License-Identifier: Apache-2.0
"""Vocabularies shared by more than one forum model — declared once, so they cannot drift."""

POST_STATUSES = ["Pending", "Published", "Rejected"]
HOLD_REASONS = ["New Member", "Every Post Reviewed", "Reported by Members"]
FLAG_REASONS = ["Spam", "Abusive or Offensive", "Off-Topic", "Something Else"]
FLAG_STATES = ["Open", "Upheld", "Dismissed"]
