# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationMeetings(Model):
    __inherit__ = "Configuration"

    # Calendar integrations add their own provider here (Google Meet, Microsoft Teams) and
    # answer for it in Meeting._create_video_link.
    meeting_video_provider = Selection(
        choices=["Automatic", "Jitsi"],
        # Room for the providers other modules add.
        max_length=40,
        default="Automatic",
        company_scoped=True, groups=["meetings_manager"],
        description="Video Provider",
        hint="Who creates the link for a meeting marked as a video call. Automatic uses the "
        "organizer's connected Google or Microsoft calendar, and Jitsi when they have none. "
        "Choosing one provider means every organizer must have connected it.",
    )
    meeting_jitsi_server = Char(
        url=True,
        max_length=255,
        default="https://meet.jit.si",
        company_scoped=True, groups=["meetings_manager"],
        description="Jitsi Server",
        hint="The Jitsi server video rooms are opened on. The public meet.jit.si service may ask "
        "the first person to join to sign in; a server of your own does not.",
    )
