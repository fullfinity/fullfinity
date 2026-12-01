# marketing_messaging

Enterprise bridge: **SMS and WhatsApp steps in automations.**

There is no new engine here. The `SMS`/`WhatsApp` step types already exist on
`AutomationStep`, and an automation step sends by delegating to `Campaign.enqueue_one`,
which routes to the phone provider whenever the step's campaign is an SMS/WhatsApp-channel
campaign (see `campaign_messaging`). This module's job is to **compose** those two
capabilities into one installable, license-gated unit — installing it guarantees phone-channel
campaigns are available to reference from automation steps. WhatsApp remains template-only
(enforced by `campaign_messaging` at send time), so an automated WhatsApp step points at a
WhatsApp campaign that carries the approved template.

It also teaches the **On Reply** trigger about texts (`models/automation_messaging.py`): an
emailed reply threads under the send it answers, but an SMS/WhatsApp reply has no such header,
so a participant counts as having replied when a text came in from the number (or contact) the
send went to, after it went out.
