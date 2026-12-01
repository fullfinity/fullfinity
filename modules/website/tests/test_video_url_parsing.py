# SPDX-License-Identifier: Apache-2.0
"""A pasted video link is understood, whatever form the merchant copied it in.

Every video-bearing section — the hero background, the video block, the video modal, and
anything a theme or the app store ships — asks the same question of the same parser, because
"which video is this" must not have two answers on one page. The vocabulary it replaced was a
`video_type` dropdown beside a `video_id` box: it asked the merchant to classify their own
link and then produce an id that appears nowhere on the page they copied it from.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k VideoUrl
"""

from fullfinity.engine.jinja_filters import parse_video_url, video_embed_src
from fullfinity.engine.testing import TestCase


class TestVideoUrlParsing(TestCase):
    def test_every_form_a_merchant_can_copy(self):
        """The share button, the address bar, the embed dialog and Shorts all give links."""
        cases = {
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ": ("youtube", "dQw4w9WgXcQ"),
            "https://youtube.com/watch?feature=share&v=dQw4w9WgXcQ": ("youtube", "dQw4w9WgXcQ"),
            "https://youtu.be/dQw4w9WgXcQ": ("youtube", "dQw4w9WgXcQ"),
            "https://youtu.be/dQw4w9WgXcQ?t=42": ("youtube", "dQw4w9WgXcQ"),
            "https://www.youtube.com/embed/dQw4w9WgXcQ": ("youtube", "dQw4w9WgXcQ"),
            "https://www.youtube.com/shorts/dQw4w9WgXcQ": ("youtube", "dQw4w9WgXcQ"),
            "https://vimeo.com/76979871": ("vimeo", "76979871"),
            "https://vimeo.com/channels/staffpicks/76979871": ("vimeo", "76979871"),
            "https://player.vimeo.com/video/76979871": ("vimeo", "76979871"),
        }
        for url, (kind, video_id) in cases.items():
            info = parse_video_url(url)
            self.assertEqual((info["kind"], info["id"]), (kind, video_id), f"failed on {url}")

    def test_anything_else_is_a_file(self):
        """A signed CDN link and a filestore path carry no extension — refusing them by
        extension would be wrong far more often than guessing right."""
        for url in (
            "https://cdn.example.com/hero.mp4",
            "/filestore/view/8a7c21ff-0b12-4c33-9a11-2f6de1c4bb90",
            "https://cdn.example.com/stream?token=abc123",
        ):
            self.assertEqual(parse_video_url(url)["kind"], "file", url)

    def test_nothing_in_nothing_out(self):
        for empty in (None, "", "   "):
            self.assertIsNone(parse_video_url(empty))

    def test_autoplay_forces_mute_on_every_platform(self):
        """Browsers block an autoplaying video with sound, and block it SILENTLY — the hero
        just shows a frozen frame. So the option that cannot work is never emitted."""
        youtube = video_embed_src("https://youtu.be/dQw4w9WgXcQ", autoplay=True, muted=False)
        self.assertIn("autoplay=1", youtube)
        self.assertIn("mute=1", youtube)

        vimeo = video_embed_src("https://vimeo.com/76979871", autoplay=True, muted=False)
        self.assertIn("autoplay=1", vimeo)
        self.assertIn("muted=1", vimeo)

    def test_youtube_loops_only_with_its_own_playlist(self):
        """`loop=1` alone does nothing on YouTube — a single video loops only as a playlist
        of itself, which is the kind of provider quirk this helper exists to absorb."""
        src = video_embed_src("https://youtu.be/dQw4w9WgXcQ", loop=True)
        self.assertIn("loop=1", src)
        self.assertIn("playlist=dQw4w9WgXcQ", src)

    def test_controls_off_is_honoured_in_each_dialect(self):
        self.assertIn("controls=0", video_embed_src("https://youtu.be/dQw4w9WgXcQ", controls=False))
        self.assertIn("controls=0", video_embed_src("https://vimeo.com/76979871", controls=False))

    def test_background_mode_suppresses_the_whole_player(self):
        """Scenery behind a headline is not "a player with the bar turned off".

        `controls=0` alone leaves the hover chrome, the keyboard bindings, the fullscreen
        button and the end-screen grid — a hero with a pasted YouTube link showed pause and
        next buttons over the copy.
        """
        src = video_embed_src("https://youtu.be/dQw4w9WgXcQ", background=True)
        # Playing and muted follow from the mode: a background that does not play is a still
        # frame, and one with sound is blocked outright.
        self.assertIn("autoplay=1", src)
        self.assertIn("mute=1", src)
        self.assertIn("controls=0", src)
        self.assertIn("disablekb=1", src)
        self.assertIn("fs=0", src)
        self.assertIn("iv_load_policy=3", src)
        # And NOT looped by parameter: YouTube loops one video only by calling it a
        # playlist, and a playlist embed draws previous/pause/next over the picture even
        # with the controls off. The loop moves to the player API (`enablejsapi=1` + the
        # WebsiteVideoLoop island) so the suppression can stand.
        self.assertNotIn("playlist=", src)
        self.assertNotIn("loop=1", src)
        self.assertIn("enablejsapi=1", src)

    def test_background_mode_uses_vimeos_own_parameter(self):
        """Vimeo ships one parameter meaning exactly this; spelling it out by hand is how
        the title and portrait kept appearing."""
        src = video_embed_src("https://vimeo.com/76979871", background=True)
        self.assertIn("background=1", src)
        self.assertIn("muted=1", src)
        self.assertIn("loop=1", src)
        self.assertNotIn("controls=1", src)

    def test_background_mode_is_not_the_default(self):
        """An ordinary embed keeps its controls and its fullscreen button."""
        src = video_embed_src("https://youtu.be/dQw4w9WgXcQ")
        self.assertIn("controls=1", src)
        self.assertNotIn("fs=0", src)
        self.assertNotIn("disablekb=1", src)

    def test_a_file_gets_no_iframe(self):
        """A `<video>` element plays a file; an iframe pointed at an mp4 renders a download."""
        self.assertEqual("", video_embed_src("https://cdn.example.com/hero.mp4"))
        self.assertEqual("", video_embed_src(""))

    def test_the_privacy_preserving_hosts_are_used(self):
        """A marketing page embeds a video; it does not thereby opt its visitors into being
        tracked by the video host, which in the EU is a consent question, not a preference."""
        self.assertIn("youtube-nocookie.com", video_embed_src("https://youtu.be/dQw4w9WgXcQ"))
        self.assertIn("dnt=1", video_embed_src("https://vimeo.com/76979871"))
        # And a YouTube embed never advertises competitors' videos at the end.
        self.assertIn("rel=0", video_embed_src("https://youtu.be/dQw4w9WgXcQ"))
