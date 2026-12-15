"""
LIVE CARD in the control panel   (Settings -> Upload: Ch. Card / Bot Card / Card Preview, and the /diag line)

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram  # noqa: E402,F401  (installs the pyrogram stand-in if needed, adds the project root to sys.path)
import test_finish as tf  # noqa: E402  (its PanelCase; used as tf.X so the tests are not collected twice)

import live  # noqa: E402
import pro_commands as pc  # noqa: E402
import ui  # noqa: E402
from database import db  # noqa: E402


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if getattr(b, "callback_data", None)]


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


class UploadPage(tf.PanelCase):
    async def test_the_page_has_both_switches_and_the_preview(self):
        banner, text, markup = await pc.build_from_cb("p:st_up")
        self.assertTrue({"t:progress", "t:livecard", "x:cardtest"} <= set(callbacks(markup)))
        shown = "\n".join(labels(markup))
        self.assertIn("Channel Card: ON", shown)
        self.assertIn("Bot Card: ON", shown)
        self.assertIn("Preview the Live Card", shown)
        self.assertIn("Live card:", "\n".join(text))
        self.assertNotIn("Progress bar", "\n".join(text), "the old fake bar is gone from the page")

    async def test_the_switches_show_their_state(self):
        db.data["settings"].update(progress_bar=False, live_card=True)
        shown = "\n".join(labels((await pc.build_from_cb("p:st_up"))[2]))
        self.assertIn("Channel Card: OFF", shown)
        self.assertIn("Bot Card: ON", shown)
        db.data["settings"].update(progress_bar=True, live_card=False)
        shown = "\n".join(labels((await pc.build_from_cb("p:st_up"))[2]))
        self.assertIn("Channel Card: ON", shown)
        self.assertIn("Bot Card: OFF", shown)

    async def test_the_page_fits_and_every_button_of_it_is_handled(self):
        banner, text, markup = await pc.build_from_cb("p:st_up")
        self.assertLessEqual(ui.vis_len("\n".join(text)), ui.CAPTION_LIMIT)
        for data in callbacks(markup):
            self.assertLessEqual(len(data.encode()), 64, data)
            toast, _ = await self.tap(data)
            self.assertIsNotNone(toast, f"{data} is not handled by anything")

    async def test_channel_card_switch(self):
        toast, _ = await self.tap("t:progress")
        self.assertEqual((toast, db.get_progress_bar()), ("📊 Channel card OFF", False))
        self.assertEqual(self.rendered(), ["p:st_up"], "the page is shown again")
        toast, _ = await self.tap("t:progress")
        self.assertEqual((toast, db.get_progress_bar()), ("📊 Channel card ON", True))

    async def test_bot_card_switch(self):
        toast, _ = await self.tap("t:livecard")
        self.assertEqual((toast, db.get_live_card()), ("📟 Bot card OFF", False))
        self.assertEqual(self.rendered(), ["p:st_up"])
        toast, _ = await self.tap("t:livecard")
        self.assertEqual((toast, db.get_live_card()), ("📟 Bot card ON", True))

    async def test_the_two_switches_do_not_touch_each_other(self):
        await self.tap("t:livecard")
        self.assertEqual((db.get_progress_bar(), db.get_live_card()), (True, False))
        await self.tap("t:progress")
        self.assertEqual((db.get_progress_bar(), db.get_live_card()), (False, False))

    async def test_the_preview_is_the_card_of_the_screenshot(self):
        toast, query = await self.tap("x:cardtest")
        self.assertEqual(toast, "📊 Card preview sent below")
        sent = str(self.reply.await_args.args[1])
        self.assertIn("<b>⬇️ Downloading</b>", sent)
        self.assertIn("<b>Title:</b> Your Anime Title", sent)
        self.assertIn("<b>Season:</b> 01", sent)
        self.assertIn("<b>Episode:</b> 05", sent)
        self.assertIn("<b>Quality:</b> 480P", sent)
        self.assertIn("▓▓▓░░░░░░░░░░░░ 20.0%", sent)
        self.assertIn("<b>Status:</b> Downloading... 14 MB / 74 MB • 8.6 MB/s • ETA 6s", sent)
        self.assertIn("Preview with sample numbers", sent, "a preview is always marked as a preview")
        self.assertIs(self.reply.await_args.args[0], query.message)


class DiagLine(unittest.TestCase):
    def setUp(self):
        self._last = dict(live.LAST)

    def tearDown(self):
        live.LAST.clear()
        live.LAST.update(self._last)

    def test_nothing_seen_yet(self):
        live.LAST.update(text="", info=None, at=0.0)
        self.assertIn("no progress post", live.last_seen())

    def test_what_the_last_bot_said_and_how_it_was_read(self):
        text = "Downloading...\n14 MB / 74 MB • 8.6 MB/s • ETA 6s"
        live.LAST.update(text=" ".join(text.split()), info=live.parse_progress(text), at=time.time() - 12)
        line = live.last_seen()
        for part in ("download", "14 MB / 74 MB", "8.6 MB/s", "ETA 6s", "0:12 ago", "Downloading... 14 MB / 74 MB"):
            self.assertIn(part, line)

    def test_a_post_without_numbers(self):
        live.LAST.update(text="⏳ Processing your file ...", info=live.parse_progress("⏳ Processing your file ..."), at=time.time())
        self.assertIn("read work (0:00 ago)", live.last_seen())

    def test_the_diag_report_has_the_card_line(self):
        live.LAST.update(text="📥 Downloading 40%", info=live.parse_progress("📥 Downloading 40%"), at=time.time())
        report = pc.diag_text()
        self.assertIn("Live card:", report)
        self.assertIn("40.0%", report)
        self.assertLessEqual(len(report), 4096, "a report must fit one Telegram message")


if __name__ == "__main__":
    unittest.main()
