"""
LIVE CARD in the REAL pipeline   (a post in the source channel -> rename bot -> upload -> the card in two chats)

What is real here:   worker.py (queue loop, _execute_task_pipeline, the card methods, the message handlers),
                     live.py, rename_flow.py, database.py settings.
What is faked:       Telegram (the chats and the bots), the final upload / posts / alerts (recorders, like in test_auto_path.py).

    1. the card shows what the rename bot REALLY reports (numbers, stage), in the Target Channel and in the bot chat
    2. nothing is invented: a bot that reports no numbers gives a card without numbers
    3. Settings -> Upload: Channel Card / Bot Card switches
    4. a card problem never stops an episode; a failed episode never leaves a card behind
    5. the leech bot's messages reach the card too (bot PM and public group)

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import os
import re
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402  (installs the pyrogram stand-in if needed, adds the project root to sys.path)
import test_live as tl  # noqa: E402  (its recording bot; used as tl.X so the tests are not collected twice)

import live  # noqa: E402
from config import Config  # noqa: E402
from database import db  # noqa: E402
from test_auto_path import TARGET_ID, AutoCase  # noqa: E402
from test_worker_flow import four  # noqa: E402

OWNER = 5555
BOTH = sorted([OWNER, TARGET_ID])      # the two chats a card is shown in, as sorted() lists them
MB = 1024 ** 2


class ProgressBot(ft.FourGbBot):
    """A 4gb-style bot that, like the bot in the screenshot, says what it is doing: one status post it keeps editing."""
    reports = ("Downloading...\n14 MB / 74 MB • 8.6 MB/s • ETA 6s",
               "Downloading...\n52 MB / 74 MB • 9.1 MB/s • ETA 2s",
               "Uploading...\n61.5%")

    async def _process(self):
        status = await self.chat.bot_send(text=self.reports[0])
        for text in self.reports[1:]:
            await asyncio.sleep(0.08)
            await self.chat.bot_edit(status.id, text=text)
        await asyncio.sleep(0.08)
        await super()._process()


class CardCase(AutoCase):
    """The queue loop with the REAL card methods and a recording bot as the controller bot."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        w = self.worker
        del w._start_live_card, w._close_live_card             # the real methods again (AutoCase put recorders on top)
        self.bot = tl.Bot()
        w.bot_app = self.bot
        w.card_gap, w.card_tick = 0.01, 0.05
        self._owner = mock.patch.object(Config, "OWNER_ID", OWNER)
        self._owner.start()
        db.data["settings"].update(progress_bar=True, live_card=True, log_mode="owner")
        db.data["settings"]["log_channel_id"] = None

        self.card_at_upload = []                                # what the card said while the file was being posted
        recorder = w.upload_to_target_channel

        async def upload(media_msg, target_chat_id, clean_filename, caption_vars, caption_override=None):
            current = live.current()
            self.card_at_upload.append(current.card.render() if current else None)
            return await recorder(media_msg, target_chat_id, clean_filename, caption_vars, caption_override)

        w.upload_to_target_channel = upload

    async def asyncTearDown(self):
        self._owner.stop()
        await super().asyncTearDown()

    def history(self, chat_id):
        """Every text the card had in one chat: the first post, then each edit."""
        first = [text for chat, _, text, _ in self.bot.sent if chat == chat_id]
        return first + [text for chat, _, text in self.bot.edits if chat == chat_id]

    def chats_with_a_card(self):
        return sorted({chat for chat, *_ in self.bot.sent})


# =============================================================================
# 1. THE CARD SHOWS WHAT THE RENAME BOT REALLY REPORTS
# =============================================================================
class RealNumbers(CardCase):
    async def test_the_card_of_one_episode_from_start_to_end(self):
        chat = self.add_bot(lambda c: ProgressBot(c))
        await self.channel_gets(self.live_post(77, "480p", "08"))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(chat.errors, [])

        for where in (TARGET_ID, OWNER):
            texts = self.history(where)
            joined = "\n".join(texts)
            self.assertIn("<b>Title:</b> Solo Leveling", texts[0], where)
            self.assertIn("<b>Season:</b> 01", texts[0])
            self.assertIn("<b>Episode:</b> 08", texts[0])
            self.assertIn("<b>Quality:</b> 480P", texts[0])
            self.assertIn("Downloading... 14 MB / 74 MB • 8.6 MB/s • ETA 6s", joined, where)
            self.assertIn("<b>⬇️ Downloading</b>", joined)
            self.assertIn("Downloading... 52 MB / 74 MB • 9.1 MB/s • ETA 2s", joined)
            self.assertIn("61.5%", joined)
            self.assertIn("<b>⬆️ Uploading</b>", joined)
            self.assertIn("▓▓▓▓▓▓▓▓▓░░░░░░ 61.5%", joined)

        self.assertEqual(len(self.card_at_upload), 1)
        self.assertIn("<b>Status:</b> Posting to the channel...", self.card_at_upload[0],
                      "while the file is copied into the channel the card says so, with no invented numbers")
        self.assertNotIn("%", self.card_at_upload[0])
        self.assertEqual(sorted(chat_id for chat_id, _ in self.bot.deleted), BOTH, "the card is removed everywhere")
        self.assertEqual((self.worker._progress_handles, self.worker._progress_by_id), (set(), {}))
        self.assertIsNone(live.current(), "nothing is left in the context of the next episode")

    async def test_the_numbers_are_the_bots_numbers_nothing_else(self):
        self.add_bot(lambda c: ProgressBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        shown = set()
        for text in self.history(TARGET_ID):
            shown.update(re.findall(r"\d+(?:\.\d+)?%", text))
        self.assertEqual(shown, {"18.9%", "70.3%", "61.5%"},
                         "only what follows from the bot's own words: 14 of 74 MB = 18.9%, 52 of 74 MB = 70.3%, and its 61.5%")

    async def test_every_episode_gets_its_own_card_and_every_card_is_removed(self):
        self.add_bot(lambda c: ProgressBot(c), duplicate_events=True)
        posts = [self.live_post(70 + i, q) for i, q in enumerate(("360p", "480p", "720p"))]
        await self.channel_gets(*posts)
        await self.finished(3)
        self.assertEqual(self.kinds("error"), [])
        for where in (TARGET_ID, OWNER):
            first_texts = [text for chat, _, text, _ in self.bot.sent if chat == where]
            self.assertEqual([re.search(r"Quality:</b> (\w+)", t).group(1) for t in first_texts], ["360P", "480P", "720P"])
        self.assertEqual(len(self.bot.deleted), 6)
        self.assertEqual(self.worker._progress_handles, set())

    async def test_the_clock_runs_while_the_bot_is_silent(self):
        self.add_bot(lambda c: ft.SilentBot(c))
        Config.RENAME_TIMEOUT = 0.5
        await self.channel_gets(self.live_post(77))
        await self.finished()
        waiting = [t for t in self.history(TARGET_ID) if "waiting for the rename bot" in t]
        self.assertTrue(waiting, "the card says what it is waiting for")
        self.assertEqual(len(self.kinds("error")), 1)


# =============================================================================
# 2. NOTHING IS INVENTED
# =============================================================================
class NothingIsInvented(CardCase):
    async def test_a_bot_without_numbers_gives_a_card_without_numbers(self):
        self.add_bot(four())
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        texts = self.history(TARGET_ID)
        self.assertTrue(texts)
        for text in texts:
            self.assertNotIn("%", text)
            self.assertNotIn("▓", text)
            self.assertNotIn("MB", text)
            status = re.search(r"<b>Status:</b> (.*)", text).group(1)
            self.assertRegex(status, r"^(Preparing|Renaming|Posting to the channel)", text)

    async def test_the_old_fake_bar_is_gone(self):
        self.add_bot(four())
        await self.channel_gets(self.live_post(77))
        await self.finished()
        joined = "\n".join(self.history(TARGET_ID))
        for fake in ("12.4%", "24.5%", "42.8%", "96.8%", "📤"):
            self.assertNotIn(fake, joined)
        for name in ("_start_channel_progress", "_stop_and_delete_channel_progress", "_build_progress_bar_text",
                     "_animate_channel_progress"):
            self.assertFalse(hasattr(self.worker, name), name)

    async def test_the_size_comes_from_the_real_file(self):
        """The bot says only '40%': the size done is that share of the real file (700,000,000 bytes), not a guess."""
        class PercentBot(ft.FourGbBot):
            async def _process(self):
                status = await self.chat.bot_send(text="📥 Downloading 40%")
                await asyncio.sleep(0.08)
                await self.chat.bot_edit(status.id, text="📥 Downloading 80%")
                await asyncio.sleep(0.08)
                await super()._process()

        self.add_bot(lambda c: PercentBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        joined = "\n".join(self.history(TARGET_ID))
        self.assertIn(f"Downloading... {live.fmt_size(700_000_000 * 0.4)} / {live.fmt_size(700_000_000)}", joined)
        self.assertIn(f"Downloading... {live.fmt_size(700_000_000 * 0.8)} / {live.fmt_size(700_000_000)}", joined)


# =============================================================================
# 3. SETTINGS -> UPLOAD:  CHANNEL CARD / BOT CARD
# =============================================================================
class Switches(CardCase):
    async def run_one(self):
        self.add_bot(lambda c: ProgressBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual(len(self.uploads), 1, "the episode is uploaded whatever the card settings are")

    async def test_both_on(self):
        await self.run_one()
        self.assertEqual(self.chats_with_a_card(), BOTH)

    async def test_channel_card_off_only_the_bot_chat_has_it(self):
        db.data["settings"]["progress_bar"] = False
        await self.run_one()
        self.assertEqual(self.chats_with_a_card(), [OWNER])

    async def test_bot_card_off_only_the_channel_has_it(self):
        db.data["settings"]["live_card"] = False
        await self.run_one()
        self.assertEqual(self.chats_with_a_card(), [TARGET_ID])

    async def test_both_off_no_card_at_all(self):
        db.data["settings"].update(progress_bar=False, live_card=False)
        await self.run_one()
        self.assertEqual((self.bot.sent, self.bot.edits, self.bot.deleted), ([], [], []))

    async def test_the_bot_card_goes_where_the_alerts_go(self):
        db.data["settings"].update(log_mode="both", log_channel_id=-100777, progress_bar=False)
        await self.run_one()
        self.assertEqual(self.chats_with_a_card(), [-100777, OWNER])

    async def test_the_defaults_are_on(self):
        self.assertIs(db.get_progress_bar(), True)
        self.assertIs(db.get_live_card(), True)
        db.data["settings"].pop("live_card")
        self.assertIs(db.get_live_card(), True, "an old database has no such key")


# =============================================================================
# 4. A CARD PROBLEM NEVER STOPS AN EPISODE - AND A FAILED EPISODE LEAVES NO CARD
# =============================================================================
class Safety(CardCase):
    async def test_telegram_refuses_the_card_the_episode_is_still_uploaded(self):
        self.bot.fail["send_chats"] = [TARGET_ID, OWNER]
        self.add_bot(lambda c: ProgressBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual((len(self.uploads), self.kinds("error")), (1, []))
        self.assertEqual(self.card_at_upload, [None], "there was no card")

    async def test_every_edit_fails_the_episode_is_still_uploaded(self):
        self.bot.fail["edit"] = [RuntimeError("MESSAGE_ID_INVALID")] * 200
        self.bot.fail["delete"] = [RuntimeError("MESSAGE_ID_INVALID")] * 20
        self.add_bot(lambda c: ProgressBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual((len(self.uploads), self.kinds("error")), (1, []))

    async def test_no_controller_bot_at_all(self):
        self.worker.bot_app = None
        self.add_bot(lambda c: ProgressBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual((len(self.uploads), self.kinds("error")), (1, []))

    async def test_a_bot_that_refuses_the_file_the_card_is_removed(self):
        self.add_bot(lambda c: ft.ErrorBot(c))
        await self.channel_gets(self.live_post(77))
        await self.finished()
        (alert,) = self.kinds("error")
        self.assertIn("daily limit", alert)
        self.assertEqual(sorted(chat for chat, _ in self.bot.deleted), BOTH)
        self.assertEqual(self.worker._progress_handles, set())
        self.assertEqual(self.uploads, [])

    async def test_a_failed_upload_removes_the_card_too(self):
        self.add_bot(lambda c: ProgressBot(c))
        w = self.worker

        async def broken_upload(*args, **kwargs):
            return None

        w.upload_to_target_channel = broken_upload
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(self.worker.total_failed, 1)
        self.assertEqual(sorted(chat for chat, _ in self.bot.deleted), BOTH)

    async def test_an_upload_that_raises_removes_the_card(self):
        self.add_bot(lambda c: ProgressBot(c))
        w = self.worker

        async def exploding_upload(*args, **kwargs):
            raise RuntimeError("boom")

        w.upload_to_target_channel = exploding_upload
        await self.channel_gets(self.live_post(77))
        await self.finished()
        self.assertEqual(sorted(chat for chat, _ in self.bot.deleted), BOTH)
        self.assertEqual(self.worker._progress_handles, set())

    async def test_shutdown_removes_the_cards_that_are_still_on_screen(self):
        w = self.worker
        task = {"source_msg": SimpleNamespace(video=ft.media("x.mkv", 5 * MB), document=None),
                "anime_cfg": {"title": "Solo Leveling", "season": "S01"},
                "parsed": {"season": "S01", "episode": "03", "quality": "720p"}}
        handle = await w._start_live_card(task, TARGET_ID)
        self.assertIsNotNone(handle)
        self.assertEqual(len(w._progress_handles), 1)
        await w.cleanup_progress_messages()
        self.assertEqual(sorted(chat for chat, _ in self.bot.deleted), BOTH)
        self.assertEqual((w._progress_handles, w._progress_by_id), (set(), {}))

    async def test_the_card_knows_the_size_of_a_file_message(self):
        w = self.worker
        self.assertEqual(w._file_size(SimpleNamespace(video=ft.media("a.mkv", 123), document=None)), 123)
        self.assertEqual(w._file_size(SimpleNamespace(video=None, document=ft.media("a.mkv", 456))), 456)
        self.assertEqual(w._file_size(SimpleNamespace(video=None, document=None, text="magnet:?xt=urn:btih:1")), 0)
        self.assertEqual(w._file_size(None), 0)
        self.assertEqual(w._file_size(SimpleNamespace(video=SimpleNamespace(file_size="x"), document=None)), 0)


# =============================================================================
# 5. THE LEECH BOT'S MESSAGES REACH THE CARD (bot PM = B1, public group = B2)
# =============================================================================
class LeechMessages(CardCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        w = self.worker
        w.user_username = "my_userbot"
        w._ensure_leech_bot_started_in_pm = mock.AsyncMock()
        self.card = live.Card("Solo Leveling", "S01", "01", "360p", total=100 * MB)
        self.touched = []
        self.stub = SimpleNamespace(card=self.card, touch=lambda: self.touched.append(1))
        self.future = asyncio.get_running_loop().create_future()
        w.active_leech_waiter = {
            "group_id": -100777, "tracked_ids": {50}, "bot_ids": {900}, "pm_retry_needed": False,
            "started_at": time.time(), "card": self.stub, "future": self.future,
        }
        self.leech_bot = SimpleNamespace(id=900, is_bot=True, username="leechbot")

    async def asyncTearDown(self):
        self.worker.active_leech_waiter = None
        await super().asyncTearDown()

    async def test_progress_in_the_bot_chat(self):
        await self.worker._handle_incoming_message(ft.FakeMsg(61, 900, text="📥 Downloading 25%", from_user=self.leech_bot))
        self.assertEqual((self.card.stage, self.card.percent, self.card.done), ("download", 25.0, 25 * MB))
        self.assertTrue(self.touched)
        await self.worker._handle_incoming_message(ft.FakeMsg(62, 900, text="📤 Uploading 75%", from_user=self.leech_bot))
        self.assertEqual((self.card.stage, self.card.percent), ("upload", 75.0))
        self.assertFalse(self.future.done(), "a progress post is not the finished file")

    async def test_progress_in_the_public_group(self):
        msg = ft.FakeMsg(60, -100777, text="Downloading... 30 MB / 100 MB • 5.0 MB/s • ETA 14s", from_user=self.leech_bot, reply_to=50)
        await self.worker._handle_incoming_message(msg)
        self.assertEqual((self.card.stage, self.card.done, self.card.total, self.card.eta), ("download", 30 * MB, 100 * MB, 14))
        self.assertAlmostEqual(self.card.speed / MB, 5.0, places=3)

    async def test_a_group_message_that_is_not_for_us_is_ignored(self):
        msg = ft.FakeMsg(60, -100777, text="Downloading 90%", from_user=self.leech_bot, reply_to=12345)
        await self.worker._handle_incoming_message(msg)
        self.assertEqual((self.card.stage, self.card.percent), ("queued", None), "somebody else's download")

    async def test_the_leeched_file_is_still_taken_as_before(self):
        msg = ft.FakeMsg(63, 900, caption="done", video=ft.media("x.mkv", 100 * MB), from_user=self.leech_bot)
        await self.worker._handle_incoming_message(msg)
        self.assertTrue(self.future.done())
        self.assertIs(self.future.result(), msg)
        self.assertEqual(self.card.percent, None, "a file is no progress post")

    async def test_the_group_error_still_switches_the_group(self):
        msg = ft.FakeMsg(60, -100777, text="Error: link is invalid", from_user=self.leech_bot, reply_to=50)
        await self.worker._handle_incoming_message(msg)
        self.assertTrue(self.future.done())
        self.assertIsNone(self.future.result())

    async def test_a_waiter_without_a_card_still_works(self):
        self.worker.active_leech_waiter.pop("card")
        await self.worker._handle_incoming_message(ft.FakeMsg(61, 900, text="📥 Downloading 25%", from_user=self.leech_bot))
        self.assertEqual(self.card.percent, None)


if __name__ == "__main__":
    unittest.main()
