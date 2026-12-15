"""
LIVE CARD   (v8: a real progress card while an episode is leeched / renamed / uploaded)

    1. reading the bots' messages     parse_progress, durations, sizes - many styles of progress post
    2. how numbers look               sizes, ETA, bar (never ahead of the truth)
    3. the card                       stages, numbers from the bot or calculated from real data, nothing invented
    4. the messages                   send once, edit only when it changed, never block, FloodWait, dropped chats, delete at the end
    5. the pipeline                   the real queue loop with a rename bot that reports progress (see test_live_pipeline.py)

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram  # noqa: E402,F401  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

from pyrogram.errors import FloodWait, MessageNotModified  # noqa: E402

import live  # noqa: E402

MB = 1024 ** 2


# =============================================================================
# 1. READING THE BOTS' MESSAGES
# =============================================================================
class ReadingProgressPosts(unittest.TestCase):
    def parse(self, text):
        return live.parse_progress(text)

    def test_the_style_of_the_screenshot(self):
        info = self.parse("Downloading...\n14 MB / 74 MB • 8.6 MB/s • ETA 6s")
        self.assertEqual(info["phase"], "download")
        self.assertEqual((info["done"], info["total"]), (14 * MB, 74 * MB))
        self.assertAlmostEqual(info["speed"] / MB, 8.6, places=2)
        self.assertEqual(info["eta"], 6)
        self.assertIsNone(info["percent"])

    def test_only_a_percentage(self):
        info = self.parse("📥 Downloading 40%")
        self.assertEqual((info["phase"], info["percent"], info["done"], info["speed"]), ("download", 40.0, None, None))

    def test_a_status_without_numbers(self):
        for text, phase in (("⏳ Processing your file ...", "work"), ("Downloading... Join @chan for updates", "download"),
                            ("Uploading...", "upload"), ("Encoding", "work"), ("Renaming your file", "work")):
            info = self.parse(text)
            self.assertEqual(info["phase"], phase, text)
            self.assertEqual((info["percent"], info["done"], info["total"], info["speed"], info["eta"]), (None,) * 5, text)

    def test_a_bar_with_labels(self):
        info = self.parse("Uploading...\n[██████░░░░] 61.5%\nSize: 61 MiB of 100 MiB\nSpeed: 3.2 MiB/s\nETA: 0:12")
        self.assertEqual((info["phase"], info["percent"], info["done"], info["total"], info["eta"]), ("upload", 61.5, 61 * MB, 100 * MB, 12))
        self.assertAlmostEqual(info["speed"] / MB, 3.2, places=2)

    def test_one_label_per_line(self):
        info = self.parse("◌ Progress 📊 : 2.55%\n ◌ Done ✅ : 15.0 MiB\n ◌ Total 📁 : 74.0 MiB\n ◌ Speed 🚀 : 8.6 MiB/s\n ◌ ETA ⏳ : 1m 6s")
        self.assertEqual((info["percent"], info["done"], info["total"], info["eta"]), (2.55, 15 * MB, 74 * MB, 66))

    def test_html_and_markdown_marks_do_not_matter(self):
        info = self.parse("<b>Downloading</b> `1.2 GB` of `1.5 GB` at 20 MB/s, 00:00:16 left")
        self.assertEqual((info["phase"], info["eta"]), ("download", 16))
        self.assertAlmostEqual(info["done"] / 1024 ** 3, 1.2, places=2)
        self.assertEqual(self.parse("**Uploading** 33% - 2 min 5 sec left")["eta"], 125)

    def test_units_missing_on_the_first_number(self):
        info = self.parse("Downloading 14 / 74 MB")
        self.assertEqual((info["done"], info["total"]), (14 * MB, 74 * MB))

    def test_speed_is_never_taken_for_a_size(self):
        info = self.parse("Downloading 8.6 MB/s")
        self.assertEqual((info["done"], info["total"]), (None, None))
        self.assertAlmostEqual(info["speed"] / MB, 8.6, places=2)

    def test_what_is_not_progress(self):
        for text in ("File ready: abc.mkv (74 MB)", "Send the new filename", "Choose the output format", "", None, "hello"):
            self.assertIsNone(self.parse(text), text)

    def test_numbers_that_do_not_add_up_are_not_trusted(self):
        info = self.parse("Downloading 90 MB / 74 MB 50%")
        self.assertEqual((info["done"], info["total"], info["percent"]), (None, None, 50.0))
        self.assertEqual(self.parse("Downloading 250%")["percent"], None)

    def test_the_first_word_wins(self):
        self.assertEqual(self.parse("Downloading ... we are also uploading soon")["phase"], "download")
        self.assertEqual(self.parse("Uploading ... after downloading")["phase"], "upload")

    def test_durations(self):
        for text, seconds in (("6s", 6), ("1m 6s", 66), ("1h 5m", 3900), ("0:06", 6), ("01:05:09", 3909), ("2 minutes", 120),
                              ("1 hour 2 min 3 sec", 3723), ("45", None), ("soon", None), ("", None)):
            self.assertEqual(live.parse_duration(text), seconds, text)

    def test_cpu_and_ram_figures_are_not_progress(self):
        info = self.parse("CPU: 12% | RAM: 40%\nDownloading 55%")
        self.assertEqual((info["phase"], info["percent"]), ("download", 55.0))
        self.assertIsNone(self.parse("Downloading... RAM 40% disk 80% free")["percent"])

    def test_a_labelled_percentage_wins(self):
        self.assertEqual(self.parse("Battery 30% ... Progress: 62.5%")["percent"], 62.5)
        self.assertEqual(self.parse("Uploading\n 12% busy\nPercentage: 33%")["percent"], 33.0)

    def test_a_percentage_of_a_size(self):
        info = self.parse("Downloading 40% of 1.2 GB at 5 MB/s ETA 3m")
        self.assertEqual((info["percent"], info["done"], info["eta"]), (40.0, None, 180))
        self.assertAlmostEqual(info["total"] / 1024 ** 3, 1.2, places=3)
        self.assertAlmostEqual(info["speed"] / MB, 5.0, places=3)
        card = make_card(total=None)
        card.feed("Downloading 40% of 1.2 GB")
        self.assertEqual(card.done, int(card.total * 0.4), "the size done follows from the percentage and the size the bot named")

    def test_eta_is_not_confused_by_other_numbers(self):
        self.assertEqual(self.parse("Downloading ETA: 12 MB left")["eta"], None)
        self.assertEqual(self.parse("Downloading 30% ETA 2m 10s Elapsed 1m")["eta"], 130)


# =============================================================================
# 2. HOW NUMBERS LOOK
# =============================================================================
class Formats(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(live.fmt_size(14 * MB), "14 MB")
        self.assertEqual(live.fmt_size(74 * MB), "74 MB")
        self.assertEqual(live.fmt_size(8.6 * MB), "8.6 MB")
        self.assertEqual(live.fmt_size(512), "512 B")
        self.assertEqual(live.fmt_size(300 * 1024), "300 KB")
        self.assertEqual(live.fmt_size(1.43 * 1024 ** 3), "1.43 GB")
        self.assertEqual(live.fmt_size(12.34 * 1024 ** 3), "12.3 GB")
        self.assertEqual(live.fmt_size(0), "0 B")

    def test_eta(self):
        self.assertEqual([live.fmt_eta(x) for x in (0, 6, 59.6, 60, 66, 3600, 3900)], ["0s", "6s", "1m", "1m", "1m 6s", "1h 0m", "1h 5m"])

    def test_elapsed(self):
        self.assertEqual([live.fmt_elapsed(x) for x in (0, 42, 125, 3709)], ["0:00", "0:42", "2:05", "1:01:49"])

    def test_the_bar_is_never_ahead_of_the_truth(self):
        self.assertEqual(live.bar(0), "░" * 15)
        self.assertEqual(live.bar(20), "▓▓▓" + "░" * 12)             # the screenshot: 20.0%
        self.assertEqual(live.bar(99.9), "▓" * 14 + "░")
        self.assertEqual(live.bar(100), "▓" * 15)
        self.assertEqual(live.bar(-5), "░" * 15)
        self.assertEqual(live.bar(250), "▓" * 15)
        self.assertEqual(len(live.bar(37.3)), 15)

    def test_season(self):
        self.assertEqual([live.season_text(x) for x in ("S02", "s2", "2", "S10", "", None, "Special")], ["02", "02", "02", "10", "-", "-", "Special"])


# =============================================================================
# 3. THE CARD
# =============================================================================
class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += seconds


def make_card(total=74 * MB, clock=None):
    return live.Card("The Ramparts of Ice", "S02", "08", "480p", total=total, clock=clock or FakeClock())


class TheCard(unittest.TestCase):
    def test_the_card_of_the_screenshot(self):
        card = make_card(total=None)
        card.set_stage("download")
        card.feed("Downloading...\n20.0%\n14 MB / 74 MB • 8.6 MB/s • ETA 6s")
        self.assertEqual(card.render(), "\n".join([
            "<b>⬇️ Downloading</b>", "",
            "<b>Title:</b> The Ramparts of Ice", "<b>Season:</b> 02", "<b>Episode:</b> 08", "<b>Quality:</b> 480P", "",
            "▓▓▓░░░░░░░░░░░░ 20.0%", "",
            "<b>Status:</b> Downloading... 14 MB / 74 MB • 8.6 MB/s • ETA 6s"]))

    def test_no_numbers_no_bar_and_the_time_that_really_passed(self):
        clock = FakeClock()
        card = make_card(clock=clock)
        card.set_stage("rename", "waiting for the rename bot")
        clock.tick(42)
        text = card.render()
        self.assertNotIn("%", text)
        self.assertNotIn("▓", text)
        self.assertIn("<b>✏️ Renaming</b>", text)
        self.assertIn("<b>Status:</b> Renaming... waiting for the rename bot • 0:42", text)
        clock.tick(60)
        self.assertIn("• 1:42", card.render())

    def test_a_stage_message_without_numbers_changes_only_the_stage(self):
        card = make_card()
        card.set_stage("rename")
        self.assertTrue(card.feed("Downloading... Join @chan for updates"))
        self.assertEqual((card.stage, card.percent, card.done), ("download", None, None))
        self.assertTrue(card.feed("⏳ Processing your file ..."))
        self.assertEqual(card.stage, "rename")
        self.assertTrue(card.feed("Uploading..."))
        self.assertEqual(card.stage, "upload")

    def test_a_percentage_and_the_real_file_size_give_the_size_done(self):
        card = make_card(total=100 * MB)
        card.set_stage("rename")
        card.feed("📥 Downloading 40%")
        self.assertEqual((card.percent, card.done, card.total), (40.0, 40 * MB, 100 * MB))
        self.assertIn("Downloading... 40 MB / 100 MB", card.render())
        self.assertNotIn("MB/s", card.render(), "no speed before there are two readings")

    def test_a_percentage_without_any_size_shows_just_the_bar(self):
        card = make_card(total=None)
        card.feed("Downloading 40%")
        text = card.render()
        self.assertIn("▓▓▓▓▓▓░░░░░░░░░ 40.0%", text)
        self.assertIn("<b>Status:</b> Downloading...", text)
        self.assertNotIn("•", text.split("Status:")[1])

    def test_sizes_without_a_percentage_give_the_percentage(self):
        card = make_card(total=None)
        card.feed("Uploading 30 MB of 120 MB")
        self.assertEqual((card.stage, card.percent, card.done, card.total), ("upload", 25.0, 30 * MB, 120 * MB))

    def test_the_speed_and_eta_come_from_two_real_readings(self):
        clock = FakeClock()
        card = make_card(total=100 * MB, clock=clock)
        card.feed("Downloading 10%")
        clock.tick(2)
        card.feed("Downloading 20%")                       # 10 MB in 2 s
        self.assertAlmostEqual(card.speed / MB, 5.0, places=3)
        self.assertEqual(round(card.eta), 16)                # 80 MB left at 5 MB/s
        self.assertIn("Downloading... 20 MB / 100 MB • 5.0 MB/s • ETA 16s", card.render())

    def test_a_reading_too_soon_does_not_make_up_a_speed(self):
        clock = FakeClock()
        card = make_card(total=100 * MB, clock=clock)
        card.feed("Downloading 10%")
        clock.tick(0.3)
        card.feed("Downloading 11%")
        self.assertIsNone(card.speed)

    def test_what_the_bot_says_wins_over_what_we_calculate(self):
        clock = FakeClock()
        card = make_card(total=100 * MB, clock=clock)
        card.feed("Downloading 10%")
        clock.tick(2)
        card.feed("Downloading 20% 3 MB/s ETA 30s")
        self.assertAlmostEqual(card.speed / MB, 3.0, places=3)
        self.assertEqual(card.eta, 30)

    def test_the_numbers_start_again_with_every_stage(self):
        card = make_card()
        card.feed("Downloading 100%")
        self.assertEqual(card.percent, 100.0)
        card.feed("Uploading...")
        self.assertEqual((card.stage, card.percent, card.done, card.speed, card.eta), ("upload", None, None, None, None))
        card.feed("Uploading 5%")
        self.assertEqual(card.percent, 5.0)

    def test_setting_the_same_stage_again_keeps_the_numbers(self):
        card = make_card()
        card.feed("Downloading 50%")
        card.set_stage("download", "still working")
        self.assertEqual(card.percent, 50.0)

    def test_leeching_stays_leeching_while_the_bot_only_says_processing(self):
        card = make_card()
        card.set_stage("leech")
        card.feed("Processing ...")
        self.assertEqual(card.stage, "leech")
        card.feed("Downloading 10%")
        self.assertEqual(card.stage, "download")

    def test_the_last_step_has_no_made_up_numbers(self):
        card = make_card()
        card.feed("Uploading 100%")
        card.set_stage("post")
        text = card.render()
        self.assertIn("<b>⬆️ Uploading</b>", text)
        self.assertIn("<b>Status:</b> Posting to the channel...", text)
        self.assertNotIn("%", text)

    def test_a_message_that_is_no_progress_changes_nothing(self):
        card = make_card()
        card.feed("Downloading 10%")
        before = card.render()
        self.assertFalse(card.feed("Send the new filename"))
        self.assertEqual(card.render(), before)

    def test_unknown_stage_names_are_ignored(self):
        card = make_card()
        card.set_stage("teleporting")
        self.assertEqual(card.stage, "queued")

    def test_texts_are_escaped_and_odd_values_have_a_dash(self):
        card = live.Card("Tom <&> Jerry", "", None, "Unknown")
        text = card.render()
        self.assertIn("Tom &lt;&amp;&gt; Jerry", text)
        self.assertIn("<b>Season:</b> -", text)
        self.assertIn("<b>Episode:</b> -", text)
        self.assertIn("<b>Quality:</b> -", text)


# =============================================================================
# 4. THE MESSAGES
# =============================================================================
class Bot:
    """Records every call; fail["edit"] = [exception | None, ...] makes the next edits raise."""

    def __init__(self):
        self.sent, self.edits, self.deleted, self.chats_asked = [], [], [], []
        self.fail = {}
        self._id = 500

    def _maybe_fail(self, kind):
        queue = self.fail.get(kind)
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc

    async def get_chat(self, chat_id):
        self.chats_asked.append(chat_id)

    async def send_message(self, chat_id, text, parse_mode=None, disable_web_page_preview=None):
        if chat_id in self.fail.get("send_chats", ()):
            raise RuntimeError("CHAT_WRITE_FORBIDDEN")
        self._id += 1
        self.sent.append((chat_id, self._id, text, parse_mode))
        return SimpleNamespace(id=self._id)

    async def edit_message_text(self, chat_id, message_id, text, parse_mode=None, disable_web_page_preview=None):
        self._maybe_fail("edit")
        self.edits.append((chat_id, message_id, text))

    async def delete_messages(self, chat_id, message_id):
        self._maybe_fail("delete")
        self.deleted.append((chat_id, message_id))


async def settle(delay=0.06):
    await asyncio.sleep(delay)


class TheMessages(unittest.IsolatedAsyncioTestCase):
    def make(self, chats=(-1, -2), gap=0.01, tick=0.02):
        self.bot = Bot()
        self.card = make_card()
        self.live = live.LiveCard(self.bot, chats, self.card, gap=gap, tick=tick)
        return self.live

    async def test_start_posts_the_card_once_in_every_chat(self):
        card = self.make((-1, -2, -1))
        self.assertTrue(await card.start())
        await card.close()
        self.assertEqual([c for c, *_ in self.bot.sent], [-1, -2], "no chat twice")
        self.assertTrue(all(t == self.card.render() or "Preparing" in t for _, _, t, _ in self.bot.sent))
        self.assertEqual(sorted(self.bot.chats_asked), [-2, -1], "the chat is looked up first (peer cache)")

    async def test_the_card_is_sent_as_html(self):
        card = self.make()
        await card.start()
        await card.close()
        self.assertEqual({str(mode) for *_, mode in self.bot.sent}, {str(live.ParseMode.HTML)})

    async def test_a_chat_that_refuses_is_left_out_the_others_work(self):
        card = self.make((-1, -2))
        self.bot.fail["send_chats"] = [-1]
        self.assertTrue(await card.start())
        self.assertEqual(list(card.messages), [-2])
        await card.close()
        self.assertEqual([c for c, _ in self.bot.deleted], [-2])

    async def test_no_chat_at_all(self):
        card = self.make((-1,))
        self.bot.fail["send_chats"] = [-1]
        self.assertFalse(await card.start())
        card.touch()                                          # harmless
        await card.close()

    async def test_a_change_is_edited_into_every_chat(self):
        card = self.make()
        await card.start()
        self.card.feed("Downloading 40%")
        card.touch()
        await settle()
        await card.close()
        self.assertEqual(sorted(c for c, *_ in self.bot.edits), [-2, -1])
        self.assertTrue(all("40.0%" in t for *_, t in self.bot.edits))

    async def test_an_unchanged_card_is_not_edited_again(self):
        card = self.make(tick=10)
        await card.start()
        for _ in range(5):
            card.touch()
            await settle(0.03)
        await card.close()
        self.assertEqual(self.bot.edits, [], "nothing changed, so Telegram is never asked")

    async def test_many_changes_in_a_row_make_few_edits(self):
        card = self.make(chats=(-1,), gap=0.05, tick=10)
        await card.start()
        for pct in range(1, 40):
            self.card.feed(f"Downloading {pct}%")
            card.touch()
            await asyncio.sleep(0.002)
        await settle(0.2)
        await card.close()
        self.assertLess(len(self.bot.edits), 8, "one edit per gap, not one per message")
        self.assertIn("39.0%", self.bot.edits[-1][2], "the last edit shows the latest truth")

    async def test_the_clock_moves_on_when_the_bots_say_nothing(self):
        clock = FakeClock()
        self.bot = Bot()
        self.card = make_card(clock=clock)
        self.card.set_stage("rename")
        card = live.LiveCard(self.bot, (-1,), self.card, gap=0.005, tick=0.02)
        await card.start()
        clock.tick(30)
        await settle(0.08)
        await card.close()
        self.assertTrue(self.bot.edits)
        self.assertIn("0:30", self.bot.edits[-1][2])

    async def test_touch_never_blocks_the_caller(self):
        card = self.make(gap=0.2)
        await card.start()
        self.card.feed("Downloading 40%")
        started = asyncio.get_running_loop().time()
        card.touch()
        self.assertLess(asyncio.get_running_loop().time() - started, 0.05)
        await card.close()

    async def test_not_modified_and_errors_do_not_break_anything(self):
        card = self.make(chats=(-1,))
        await card.start()
        self.bot.fail["edit"] = [MessageNotModified(), RuntimeError("boom")]
        for pct in (10, 20, 30):
            self.card.feed(f"Downloading {pct}%")
            card.touch()
            await settle(0.04)
        await card.close()
        self.assertEqual(len(self.bot.edits), 1, "the third change got through")

    async def test_a_chat_that_keeps_failing_is_dropped(self):
        card = self.make(chats=(-1, -2))
        await card.start()
        self.bot.fail["edit"] = [RuntimeError("MESSAGE_ID_INVALID")] * 3
        for pct in (10, 20, 30, 40, 50):
            self.card.feed(f"Downloading {pct}%")
            card.touch()
            await settle(0.04)
        await card.close()
        self.assertLessEqual(len(card.messages), 1 + 1)

    async def test_a_short_flood_wait_is_waited_a_long_one_skipped(self):
        card = self.make(chats=(-1,))
        await card.start()
        self.bot.fail["edit"] = [FloodWait(value=0), FloodWait(value=300)]
        self.card.feed("Downloading 10%")
        card.touch()
        await settle(0.05)
        self.card.feed("Downloading 20%")
        card.touch()
        await settle(0.05)
        self.card.feed("Downloading 30%")
        card.touch()
        await settle(0.05)
        await card.close()
        self.assertTrue(self.bot.edits and "30.0%" in self.bot.edits[-1][2])

    async def test_close_deletes_the_card_everywhere_and_stops_editing(self):
        card = self.make()
        await card.start()
        await card.close()
        self.assertEqual(sorted(c for c, _ in self.bot.deleted), [-2, -1])
        self.card.feed("Downloading 90%")
        card.touch()
        await settle()
        self.assertEqual(self.bot.edits, [])
        await card.close()                                   # twice is fine

    async def test_a_card_that_cannot_be_deleted_does_not_raise(self):
        card = self.make()
        await card.start()
        self.bot.fail["delete"] = [RuntimeError("MESSAGE_ID_INVALID"), RuntimeError("MESSAGE_ID_INVALID")]
        await card.close()
        self.assertEqual(card.messages, {})


class LibraryVersions(unittest.IsolatedAsyncioTestCase):
    """The link-preview switch has another name in every version of the library: the card must work with all of them."""

    async def run_card(self, bot):
        self.card = make_card()
        lc = live.LiveCard(bot, (-1,), self.card, gap=0.01, tick=10)
        self.assertTrue(await lc.start())
        self.card.feed("Downloading 40%")
        lc.touch()
        await settle(0.05)
        await lc.close()

    async def test_the_new_name(self):
        seen = []

        class NewBot(Bot):
            async def send_message(self, chat_id, text, parse_mode=None, link_preview_options=None):
                seen.append(("send", link_preview_options))
                return await Bot.send_message(self, chat_id, text, parse_mode)

            async def edit_message_text(self, chat_id, message_id, text, parse_mode=None, link_preview_options=None):
                seen.append(("edit", link_preview_options))
                return await Bot.edit_message_text(self, chat_id, message_id, text, parse_mode)

        bot = NewBot()
        await self.run_card(bot)
        self.assertEqual([kind for kind, _ in seen], ["send", "edit"])
        self.assertTrue(bot.edits and "40.0%" in bot.edits[-1][2])
        self.assertEqual(bot.deleted, [(-1, 501)])

    async def test_a_library_that_knows_neither_name(self):
        class OldBot(Bot):
            async def send_message(self, chat_id, text, parse_mode=None):
                return await Bot.send_message(self, chat_id, text, parse_mode)

            async def edit_message_text(self, chat_id, message_id, text, parse_mode=None):
                return await Bot.edit_message_text(self, chat_id, message_id, text, parse_mode)

        bot = OldBot()
        await self.run_card(bot)
        self.assertTrue(bot.edits and "40.0%" in bot.edits[-1][2])

    async def test_the_name_used_by_the_bot_of_the_tests(self):
        bot = Bot()
        await self.run_card(bot)
        self.assertTrue(bot.edits and "40.0%" in bot.edits[-1][2])


class TheWorkersShortcuts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot()
        self.card = make_card()
        self.live = live.LiveCard(self.bot, (-1,), self.card, gap=0.01, tick=10)
        await self.live.start()
        self.token = live.CURRENT.set(self.live)
        live.LAST.update(text="", info=None, at=0.0)

    async def asyncTearDown(self):
        live.CURRENT.reset(self.token)
        await self.live.close()

    def msg(self, text, **kw):
        return SimpleNamespace(text=text, caption=None, video=None, document=None, reply_markup=None, **kw)

    async def test_stage_and_note_reach_the_card(self):
        live.stage("leech", "asking the leech bot")
        self.assertEqual((self.card.stage, self.card.note), ("leech", "asking the leech bot"))
        live.note("waiting for the rename bot")
        self.assertEqual(self.card.note, "waiting for the rename bot")
        self.assertIs(live.current(), self.live)

    async def test_without_a_card_everything_is_a_no_op(self):
        live.CURRENT.set(None)
        live.stage("leech")
        live.note("x")
        live.feed_message(None, self.msg("Downloading 10%"))
        self.assertEqual(live.LAST["info"]["percent"], 10.0, "the last text is still remembered for /diag")

    async def test_a_progress_post_feeds_the_card(self):
        live.feed_message(self.live, self.msg("📥 Downloading 40%"))
        self.assertEqual((self.card.stage, self.card.percent), ("download", 40.0))
        self.assertEqual(live.LAST["text"], "📥 Downloading 40%")

    async def test_files_questions_and_button_cards_are_not_progress(self):
        live.feed_message(self.live, SimpleNamespace(text="Uploading 50%", caption=None, video=object(), document=None, reply_markup=None))
        live.feed_message(self.live, self.msg("Send the new filename for the upload"))
        buttons = SimpleNamespace(text="Upload as:", caption=None, video=None, document=None, reply_markup=object())
        live.feed_message(self.live, buttons)
        self.assertEqual((self.card.stage, self.card.percent), ("queued", None))

    async def test_a_progress_post_with_a_button_still_counts_when_it_has_a_percentage(self):
        msg = SimpleNamespace(text="Uploading 50%", caption=None, video=None, document=None, reply_markup=object())
        live.feed_message(self.live, msg)
        self.assertEqual(self.card.percent, 50.0)

    async def test_an_explicit_text_can_be_given(self):
        live.feed_message(self.live, self.msg("ignored"), "Downloading 60%")
        self.assertEqual(self.card.percent, 60.0)

    async def test_nothing_in_here_ever_raises(self):
        live.feed_message(self.live, None)
        live.feed_message(self.live, object())
        live.feed_message(object(), self.msg("Downloading 10%"))


if __name__ == "__main__":
    unittest.main()
