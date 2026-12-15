"""
EPISODE FINISH PACK + UPLOAD ORDER   (v7)

    1. finish.py helpers      date text, template check, quality order, the "wait or start" decision
    2. database settings      defaults, per-anime overrides, limits, old databases keep working
    3. the pack               text -> sticker -> promo, once per episode, every part ON/OFF, failures never stop the next part
    4. Upload Order           1080p, 720p, 360p, 480p posted by the source  ->  360p, 480p, 720p, 1080p uploaded (real queue loop)
    5. panels and buttons     every f: / i: / p: button of finish_panel.py, the promo post flow

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import asyncio
import contextlib
import copy
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram as ft  # noqa: E402  (installs the pyrogram stand-in if needed, adds the project root to sys.path)

from pyrogram.enums import ParseMode  # noqa: E402
from pyrogram.errors import FloodWait  # noqa: E402

import finish  # noqa: E402
import finish_panel  # noqa: E402,F401  (the panel plugs itself into pro_commands when the handlers are registered)
import pro_commands as pc  # noqa: E402
import ui  # noqa: E402
from config import Config  # noqa: E402
from database import DEFAULT_NEXT_TEMPLATE, db  # noqa: E402
from test_auto_path import SOURCE_ID, TARGET_ID, AutoCase, final_name, four  # noqa: E402
from worker import AutomationWorker, worker as live_worker  # noqa: E402

IST = timezone(timedelta(hours=5.5))
SAT_12_DEC = datetime(2026, 12, 12, 21, 0, tzinfo=IST)       # + 7 days = Saturday 19 December
DB_CHANNEL = -100888


def anime_row():
    return {"source_id": SOURCE_ID, "target_id": TARGET_ID, "season": "S01", "mode": "rename_only",
            "title": "Solo Leveling", "thumb_msg_id": None, "offset": 0, "qualities": []}


class DbCase(unittest.IsolatedAsyncioTestCase):
    """A private copy of the database (nothing is saved to disk) with one anime."""

    async def asyncSetUp(self):
        self._data = copy.deepcopy(db.data)
        self._save = mock.patch.object(db, "save_db", new=mock.AsyncMock())
        self._save.start()
        db.data["animes"] = {str(SOURCE_ID): anime_row()}
        db.data["ep_rounds"] = {}

    async def asyncTearDown(self):
        self._save.stop()
        db.data = self._data


# =============================================================================
# 1. HELPERS
# =============================================================================
class NextEpisodeText(unittest.TestCase):
    def text(self, template, days=7, now=SAT_12_DEC, **kw):
        return finish.render_next(template, days, now=now, **kw)

    def test_the_example_of_the_channel(self):
        now = datetime(2026, 12, 8, 10, 0, tzinfo=IST)
        self.assertEqual(self.text(DEFAULT_NEXT_TEMPLATE, now=now), "Next episode upload on 15 December")

    def test_month_year_and_leap_day_roll_over(self):
        self.assertEqual(self.text("{date}", now=datetime(2026, 12, 28, tzinfo=IST)), "4 January")
        self.assertEqual(self.text("{date}", now=datetime(2028, 2, 25, tzinfo=IST)), "3 March")      # 2028 is a leap year
        self.assertEqual(self.text("{date}", 1, now=datetime(2026, 12, 1, tzinfo=IST)), "2 December")  # no leading zero

    def test_all_variables(self):
        out = self.text("Ep {episode} done - ep {next_episode} on {weekday}, {date} ({days} days) - {title}",
                        7, title="Solo Leveling", episode="09")
        self.assertEqual(out, "Ep 09 done - ep 10 on Saturday, 19 December (7 days) - Solo Leveling")

    def test_next_episode_keeps_its_zero_padding(self):
        self.assertEqual(self.text("{next_episode}", episode="09"), "10")
        self.assertEqual(self.text("{next_episode}", episode="99"), "100")
        self.assertEqual(self.text("{next_episode}", episode="7"), "8")
        self.assertEqual(self.text("[{next_episode}]", episode=""), "[]")
        self.assertEqual(self.text("[{next_episode}]", episode="SP"), "[]")

    def test_unknown_variable_and_broken_template_are_never_fatal(self):
        self.assertEqual(self.text("Hello {nope} {date}"), "Hello {nope} 19 December")
        self.assertEqual(self.text("Broken {"), "Broken {")
        self.assertEqual(self.text(""), "Next episode upload on 19 December")        # empty = default text

    def test_only_plain_variables_are_allowed(self):
        self.assertEqual(finish.check_template("Next on {date}"), (True, ""))
        for bad in ("{a.b}", "{a[0]}", "{}", "{", "}"):
            self.assertFalse(finish.check_template(bad)[0], bad)
        self.assertEqual(self.text("{title.__class__}", title="x"), "{title.__class__}")   # sent as typed, never evaluated


class QualityOrder(unittest.TestCase):
    def tasks(self, *qualities, ep="01"):
        return [{"ep_key": f"{SOURCE_ID}_S01_E{ep}_{q}", "parsed": {"quality": q}} for q in qualities]

    def test_heights(self):
        self.assertEqual([finish.quality_height(q) for q in ("360p", "1080P", "4k", "2160p", "HD", "", None)],
                         [360, 1080, 2160, 2160, None, None, None])

    def test_sort_qualities_is_low_to_high_and_unknown_last(self):
        self.assertEqual(finish.sort_qualities(["1080p", "HD", "360p", "480p", "540p", "4k", "720p", "Unknown", "360p"]),
                         ["360p", "480p", "540p", "720p", "1080p", "4k", "HD"])

    def test_pick_next_for_both_directions(self):
        tasks = self.tasks("1080p", "720p", "HD", "360p", "480p")
        low = [finish.quality_of(finish.pick_next(tasks, "low_to_high"))]
        high = [finish.quality_of(finish.pick_next(tasks, "high_to_low"))]
        self.assertEqual((low, high), (["360p"], ["1080p"]))
        # an unlabelled file is picked last whatever the direction
        rest = self.tasks("HD", "720p")
        self.assertEqual(finish.quality_of(finish.pick_next(rest, "low_to_high")), "720p")
        self.assertEqual(finish.quality_of(finish.pick_next(rest, "high_to_low")), "720p")

    def test_equal_quality_keeps_the_posting_order(self):
        a, b = self.tasks("720p")[0], self.tasks("720p")[0]
        self.assertIs(finish.pick_next([a, b], "low_to_high"), a)

    def test_episode_keys(self):
        group = finish.episode_group(f"{SOURCE_ID}_S01_E05_1080p")
        self.assertEqual((group, finish.episode_of_group(group)), (f"{SOURCE_ID}_S01_E05", "05"))
        self.assertIsNone(finish.episode_group(f"{SOURCE_ID}_S01_E00_1080p"))
        self.assertIsNone(finish.episode_group(None))
        self.assertIsNone(finish.episode_group("nounderscore"))


class WaitOrStart(unittest.TestCase):
    ALL = {"360p", "480p", "720p", "1080p"}

    def tasks(self, *qualities, ep="01"):
        return [{"ep_key": f"{SOURCE_ID}_S01_E{ep}_{q}", "parsed": {"quality": q}} for q in qualities]

    def decide(self, tasks, done=(), expected=None, waited=3, max_wait=300):
        group = finish.episode_group(tasks[0]["ep_key"])
        return finish.hold_decision(group, tasks, done, self.ALL if expected is None else expected, waited, max_wait)

    def test_waits_while_a_quality_is_missing(self):
        start, why, missing = self.decide(self.tasks("1080p", "720p"))
        self.assertEqual((start, missing), (False, ["360p", "480p"]))
        self.assertIn("360p, 480p", why)

    def test_starts_when_everything_has_arrived(self):
        self.assertTrue(self.decide(self.tasks("1080p", "720p", "360p", "480p"))[0])

    def test_qualities_that_were_already_uploaded_count(self):
        self.assertTrue(self.decide(self.tasks("1080p", "720p"), done=["360p", "480p"])[0])

    def test_starts_when_the_next_episode_is_already_waiting(self):
        start, why, _ = self.decide(self.tasks("1080p") + self.tasks("1080p", ep="02"))
        self.assertTrue(start)
        self.assertIn("next episode", why)

    def test_starts_after_the_longest_wait(self):
        self.assertFalse(self.decide(self.tasks("1080p"), waited=299)[0])
        self.assertTrue(self.decide(self.tasks("1080p"), waited=300)[0])
        self.assertTrue(self.decide(self.tasks("1080p"), waited=0, max_wait=0)[0])           # "no wait"

    def test_without_a_complete_set_only_the_timer_ends_the_wait(self):
        self.assertFalse(self.decide(self.tasks("1080p", "720p"), expected=set(), waited=10)[0])
        self.assertTrue(self.decide(self.tasks("1080p", "720p"), expected=set(), waited=300)[0])


# =============================================================================
# 2. DATABASE SETTINGS
# =============================================================================
class FinishSettings(DbCase):
    def test_defaults_change_nothing_for_an_existing_bot(self):
        plan = db.get_finish()
        self.assertEqual((plan["next_on"], plan["sticker_on"], plan["promo_on"]), (False, True, False))
        self.assertEqual((plan["next_days"], plan["next_template"], plan["promo_msg_id"]), (7, DEFAULT_NEXT_TEMPLATE, None))
        self.assertEqual(db.get_order(), {"mode": "off", "wait": 300})

    def test_an_old_database_without_the_new_keys_gets_the_defaults(self):
        for key in [k for k in db.data["settings"] if k.startswith(("finish_", "order_"))]:
            del db.data["settings"][key]
        db._merge_loaded_data({"settings": {"sticker_v5": True, "cooldown": 9}})
        self.assertEqual(db.data["settings"]["cooldown"], 9)
        self.assertEqual(db.get_finish()["next_days"], 7)
        self.assertEqual(db.get_order()["mode"], "off")

    async def test_set_finish_limits_and_cleaning(self):
        await db.set_finish(next_days=0, next_template="  Hi {date}  ", promo_msg_id=0, promo_on=1, bogus="x")
        plan = db.get_finish()
        self.assertEqual((plan["next_days"], plan["next_template"], plan["promo_msg_id"], plan["promo_on"]), (1, "Hi {date}", None, True))
        await db.set_finish(next_days=999)
        self.assertEqual(db.get_finish()["next_days"], 60)
        await db.set_finish(next_days="abc", next_template="   ")
        self.assertEqual((db.get_finish()["next_days"], db.get_finish()["next_template"]), (60, DEFAULT_NEXT_TEMPLATE))
        self.assertNotIn("bogus", db.data["settings"])

    async def test_set_order_limits(self):
        await db.set_order(mode="low_to_high", wait=99999)
        self.assertEqual(db.get_order(), {"mode": "low_to_high", "wait": 3600})
        await db.set_order(mode="sideways", wait=-5)
        self.assertEqual(db.get_order(), {"mode": "low_to_high", "wait": 0})
        db.data["settings"]["order_wait"] = "junk"
        self.assertEqual(db.get_order()["wait"], 300)

    async def test_an_anime_can_switch_the_text_off_or_use_its_own(self):
        await db.set_finish(next_on=True, next_days=7)
        self.assertEqual(db.get_finish(SOURCE_ID)["next_scope"], "global")
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "off")
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((plan["next_on"], plan["next_scope"]), (False, "off"))
        self.assertTrue(db.get_finish()["next_on"], "the global setting itself is untouched")
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "on")
        await db.set_anime_field(SOURCE_ID, "finish_next_days", 3)
        await db.set_anime_field(SOURCE_ID, "finish_next_text", "Ep {next_episode} on {date}")
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((plan["next_on"], plan["next_days"], plan["next_template"], plan["next_scope"]),
                         (True, 3, "Ep {next_episode} on {date}", "anime"))

    async def test_own_rule_switches_the_text_on_even_when_the_global_one_is_off(self):
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "on")
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((db.get_finish()["next_on"], plan["next_on"], plan["next_days"], plan["next_template"]),
                         (False, True, 7, DEFAULT_NEXT_TEMPLATE))

    async def test_own_promo_needs_its_post(self):
        await db.set_finish(promo_on=True, promo_msg_id=77)
        await db.set_anime_field(SOURCE_ID, "finish_promo_mode", "own")
        self.assertEqual(db.get_finish(SOURCE_ID)["promo_msg_id"], 77, "own rule without an own post = the global post")
        await db.set_anime_field(SOURCE_ID, "finish_promo_msg_id", 88)
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((plan["promo_on"], plan["promo_msg_id"], plan["promo_scope"]), (True, 88, "anime"))
        await db.set_anime_field(SOURCE_ID, "finish_promo_mode", "off")
        self.assertEqual((db.get_finish(SOURCE_ID)["promo_on"], db.get_finish()["promo_on"]), (False, True))

    async def test_unknown_anime_fields_are_still_refused(self):
        self.assertFalse(await db.set_anime_field(SOURCE_ID, "not_a_field", 1))
        self.assertFalse(await db.set_anime_field(123, "finish_next_mode", "on"))


# =============================================================================
# 3. THE PACK  (real sticker engine -> real pack sender -> a bot that records what it is told to send)
# =============================================================================
class FakeBot:
    """The controller bot: records every call in order. fail["text"] = [exc, ...] makes the next calls of that kind raise."""

    def __init__(self):
        self.calls = []
        self.fail = {}

    def _call(self, kind, **kw):
        failing = self.fail.get(kind)
        if failing:
            exc = failing.pop(0)
            if exc is not None:
                raise exc
        self.calls.append((kind, kw))
        return SimpleNamespace(id=1000 + len(self.calls))

    async def send_message(self, **kw):
        return self._call("text", **kw)

    async def send_sticker(self, **kw):
        return self._call("sticker", **kw)

    async def copy_message(self, **kw):
        return self._call("copy", **kw)


class PackCase(DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._channel = Config.DB_CHANNEL_ID
        Config.DB_CHANNEL_ID = DB_CHANNEL
        self._now = mock.patch.object(finish, "local_now", return_value=SAT_12_DEC)
        self._now.start()
        db.data["settings"].update(
            sticker_mode="episode", sticker_expected=["360p", "480p", "720p", "1080p"], sticker_msg_id=5,
            sticker_file_id="STK", sticker_interval=0, sticker_grace=60)
        self.worker = AutomationWorker()
        self.worker.bot_app = FakeBot()
        self.bot = self.worker.bot_app

    async def asyncTearDown(self):
        for timer in list(self.worker._sticker_timers.values()):
            timer.cancel()
        self._now.stop()
        Config.DB_CHANNEL_ID = self._channel
        await super().asyncTearDown()

    # ---- helpers
    def group(self, ep="01"):
        return f"{SOURCE_ID}_S01_E{ep}"

    def task(self, quality, ep="01"):
        return {"ep_key": f"{self.group(ep)}_{quality}", "parsed": {"quality": quality, "episode": ep}, "anime_cfg": anime_row()}

    async def uploaded(self, *qualities, ep="01"):
        """The sticker engine is asked after every successful upload, exactly like _execute_task_pipeline does."""
        for q in qualities:
            await self.worker._check_and_send_sticker_divider(TARGET_ID, SOURCE_ID, self.task(q, ep))

    def sent(self):
        out = []
        for kind, kw in self.bot.calls:
            if kind == "text":
                out.append(("text", kw["text"]))
            elif kind == "sticker":
                out.append(("sticker", kw["sticker"]))
            else:
                out.append(("copy", kw["from_chat_id"], kw["message_id"]))
        return out

    @contextlib.contextmanager
    def instant_sleep(self):
        delays = []
        real_sleep = asyncio.sleep

        async def sleep(delay, *args, **kwargs):
            delays.append(delay)
            await real_sleep(0)

        with mock.patch("asyncio.sleep", new=sleep):
            yield delays


class PackIsSentAfterTheLastQuality(PackCase):
    NEXT = ("text", "Next episode upload on 19 December")

    async def test_default_settings_send_only_the_sticker_like_before(self):
        await self.uploaded("360p", "480p", "720p")
        self.assertEqual(self.sent(), [], "nothing before the episode is complete")
        await self.uploaded("1080p")
        self.assertEqual(self.sent(), [("sticker", "STK")])

    async def test_full_pack_is_text_then_sticker_then_promo(self):
        await db.set_finish(next_on=True, promo_on=True, promo_msg_id=77)
        await self.uploaded("360p", "480p", "720p")
        self.assertEqual(self.sent(), [])
        await self.uploaded("1080p")
        self.assertEqual(self.sent(), [self.NEXT, ("sticker", "STK"), ("copy", DB_CHANNEL, 77)])
        text_call = self.bot.calls[0][1]
        self.assertEqual((text_call["chat_id"], text_call["parse_mode"]), (TARGET_ID, ParseMode.DISABLED))   # plain text: _ * [ ] stay as typed
        self.assertEqual({kw["chat_id"] for _, kw in self.bot.calls}, {TARGET_ID}, "all three go to the anime's own channel")

    async def test_the_pack_is_sent_once_per_episode_and_again_for_the_next_one(self):
        await db.set_finish(next_on=True)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [self.NEXT, ("sticker", "STK")])
        self.assertTrue(db.ep_round_get(self.group())["sent"])
        await self.uploaded("360p", "480p", "720p", "1080p", ep="02")
        self.assertEqual([kind for kind, *_ in self.sent()], ["text", "sticker"] * 2)

    async def test_the_pack_follows_the_other_triggers_too(self):
        db.data["settings"].update(sticker_mode="quality", sticker_quality="1080p")
        await db.set_finish(next_on=True)
        await self.uploaded("360p", "720p")
        self.assertEqual(self.sent(), [])
        await self.uploaded("1080p")
        self.assertEqual(self.sent(), [self.NEXT, ("sticker", "STK")])

    async def test_trigger_off_sends_nothing(self):
        db.data["settings"]["sticker_mode"] = "off"
        await db.set_finish(next_on=True, promo_on=True, promo_msg_id=77)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [])

    async def test_text_and_promo_work_without_a_sticker(self):
        db.data["settings"].update(sticker_msg_id=None, sticker_file_id=None)
        await db.set_finish(next_on=True, promo_on=True, promo_msg_id=77)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [self.NEXT, ("copy", DB_CHANNEL, 77)])

    async def test_nothing_to_send_is_a_quiet_skip(self):
        db.data["settings"].update(sticker_msg_id=None, sticker_file_id=None)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [])
        self.assertIn("nothing to send", self.worker.sticker_log[-1]["why"])

    async def test_every_part_has_its_own_switch(self):
        await db.set_finish(next_on=True, sticker_on=False, promo_on=True, promo_msg_id=77)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [self.NEXT, ("copy", DB_CHANNEL, 77)])

    async def test_promo_on_without_a_saved_post_or_db_channel_is_skipped_quietly(self):
        await db.set_finish(promo_on=True, promo_msg_id=None)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [("sticker", "STK")])
        await db.set_finish(promo_msg_id=77)
        Config.DB_CHANNEL_ID = None
        await self.uploaded("360p", "480p", "720p", "1080p", ep="02")
        self.assertEqual(self.sent(), [("sticker", "STK")] * 2)

    async def test_the_waiting_timer_sends_the_pack_too(self):
        await db.set_finish(next_on=True)
        with self.instant_sleep() as delays:
            await self.uploaded("480p")                       # nothing else queued: wait `grace` seconds for another quality
            self.assertEqual(self.sent(), [])
            self.assertEqual(len(self.worker._sticker_timers), 1)
            await asyncio.gather(*self.worker._sticker_timers.values())
        self.assertIn(60, delays)
        self.assertEqual(self.sent(), [self.NEXT, ("sticker", "STK")])


class PackFailuresNeverLoseTheRest(PackCase):
    async def test_a_failing_text_does_not_stop_sticker_and_promo(self):
        await db.set_finish(next_on=True, promo_on=True, promo_msg_id=77)
        self.bot.fail["text"] = [RuntimeError("boom")]
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [("sticker", "STK"), ("copy", DB_CHANNEL, 77)])
        self.assertTrue(db.ep_round_get(self.group())["sent"])

    async def test_a_flood_wait_is_waited_out_once_and_retried(self):
        await db.set_finish(next_on=True)
        self.bot.fail["text"] = [FloodWait(3)]
        with self.instant_sleep() as delays:
            await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertIn(4, delays)
        self.assertEqual([kind for kind, *_ in self.sent()], ["text", "sticker"])

    async def test_a_second_flood_wait_gives_up_on_that_part_only(self):
        await db.set_finish(next_on=True)
        self.bot.fail["text"] = [FloodWait(3), FloodWait(3)]
        with self.instant_sleep():
            await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [("sticker", "STK")])

    async def test_a_huge_flood_wait_is_not_waited_for(self):
        await db.set_finish(next_on=True)
        self.bot.fail["text"] = [FloodWait(5000)]
        with self.instant_sleep() as delays:
            await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(delays, [])
        self.assertEqual(self.sent(), [("sticker", "STK")])

    async def test_when_every_part_fails_the_round_stays_open(self):
        await db.set_finish(next_on=True)
        self.bot.fail["text"] = [RuntimeError("a")]
        self.bot.fail["sticker"] = [RuntimeError("b")]
        self.bot.fail["copy"] = [RuntimeError("c")]
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [])
        self.assertFalse(db.ep_round_get(self.group())["sent"])


class PackPerAnime(PackCase):
    async def test_text_off_for_one_anime(self):
        await db.set_finish(next_on=True)
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "off")
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [("sticker", "STK")])

    async def test_own_text_and_days(self):
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "on")
        await db.set_anime_field(SOURCE_ID, "finish_next_days", 3)
        await db.set_anime_field(SOURCE_ID, "finish_next_text", "Ep {next_episode} on {weekday}, {date}")
        await self.uploaded("360p", "480p", "720p", "1080p", ep="01")
        self.assertEqual(self.sent()[0], ("text", "Ep 02 on Tuesday, 15 December"))

    async def test_own_promo_and_promo_off(self):
        await db.set_finish(promo_on=True, promo_msg_id=77)
        await db.set_anime_field(SOURCE_ID, "finish_promo_mode", "own")
        await db.set_anime_field(SOURCE_ID, "finish_promo_msg_id", 88)
        await self.uploaded("360p", "480p", "720p", "1080p")
        self.assertEqual(self.sent(), [("sticker", "STK"), ("copy", DB_CHANNEL, 88)])
        self.bot.calls.clear()
        await db.set_anime_field(SOURCE_ID, "finish_promo_mode", "off")
        await self.uploaded("360p", "480p", "720p", "1080p", ep="02")
        self.assertEqual(self.sent(), [("sticker", "STK")])


class TestButton(PackCase):
    async def test_sends_the_whole_pack_with_a_sample_episode(self):
        await db.set_finish(next_on=True, promo_on=True, promo_msg_id=77)
        db.data["animes"][str(SOURCE_ID)]["finish_next_text"] = "Ep {episode} - next {next_episode}"
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "on")
        result = await self.worker.send_finish_test(555, SOURCE_ID)
        self.assertEqual(result, "Pack sent ✅")
        self.assertEqual(self.sent(), [("text", "Ep 05 - next 06"), ("sticker", "STK"), ("copy", DB_CHANNEL, 77)])
        self.assertEqual({kw["chat_id"] for _, kw in self.bot.calls}, {555})

    async def test_says_so_when_nothing_is_switched_on(self):
        db.data["settings"].update(sticker_msg_id=None, sticker_file_id=None)
        self.assertIn("Nothing is switched on", await self.worker.send_finish_test(555))
        self.assertEqual(self.sent(), [])

    async def test_names_the_part_that_failed(self):
        await db.set_finish(next_on=True)
        self.bot.fail["text"] = [RuntimeError("x")]
        self.assertEqual(await self.worker.send_finish_test(555), "Pack sent ✅ - failed: text")


# =============================================================================
# 4. UPLOAD ORDER  (the real queue loop, the real rename flow, a recorder instead of the final upload)
# =============================================================================
ALL_FOUR = ("360p", "480p", "720p", "1080p")


class OrderCase(AutoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        db.data["settings"].update(order_mode="low_to_high", order_wait=30, sticker_expected=list(ALL_FOUR))
        self.worker.order_poll = 0.02
        self.add_bot(four(), duplicate_events=True)

    def posts(self, *qualities, first_id=70, ep="01"):
        return [self.live_post(first_id + i, q, ep) for i, q in enumerate(qualities)]

    def uploaded_names(self, *qualities, ep="01"):
        return [final_name(q, ep) for q in qualities]

    async def settle(self, seconds=0.3):
        await asyncio.sleep(seconds)


class SourcePostsHighestFirst(OrderCase):
    async def test_1080_720_360_480_is_uploaded_as_360_480_720_1080(self):
        await self.channel_gets(*self.posts("1080p", "720p", "360p", "480p"))
        await self.finished(4)
        self.assertEqual(self.kinds("error"), [])
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names(*ALL_FOUR))

    async def test_nothing_is_waited_for_when_the_complete_set_is_already_there(self):
        started = time.monotonic()
        await self.channel_gets(*self.posts("1080p", "720p", "360p", "480p"))
        await self.finished(4, timeout=10)
        self.assertLess(time.monotonic() - started, 8, "order_wait is 30s: the set was complete, so there was no waiting")

    async def test_order_off_keeps_the_order_the_source_posted(self):
        db.data["settings"]["order_mode"] = "off"
        await self.channel_gets(*self.posts("1080p", "720p", "360p", "480p"))
        await self.finished(4)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("1080p", "720p", "360p", "480p"))

    async def test_high_to_low(self):
        db.data["settings"]["order_mode"] = "high_to_low"
        await self.channel_gets(*self.posts("360p", "720p", "1080p", "480p"))
        await self.finished(4)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("1080p", "720p", "480p", "360p"))

    async def test_a_start_from_480p_when_360p_is_not_wanted(self):
        db.data["animes"][str(SOURCE_ID)]["qualities"] = ["480p", "720p", "1080p"]
        db.data["settings"]["sticker_expected"] = ["480p", "720p", "1080p"]
        results = await self.channel_gets(*self.posts("1080p", "720p", "360p", "480p"))
        self.assertEqual(results.count("added"), 3, "360p is not in the allowed qualities")
        await self.finished(3)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("480p", "720p", "1080p"))


class BotWaitsForTheOthers(OrderCase):
    async def test_holds_the_first_file_until_the_missing_qualities_arrive(self):
        await self.channel_gets(*self.posts("1080p", "720p"))
        await self.settle()
        self.assertEqual(self.uploads, [], "360p and 480p are still missing: nothing is uploaded yet")
        label = self.worker.active_tasks_by_anime.get(SOURCE_ID, "")
        self.assertIn("waiting for 360p, 480p", label)
        queue = self.worker.anime_queues[SOURCE_ID]
        self.assertEqual(queue.qsize(), 2, "the waiting files stay in the queue (visible in /qlist)")

        await self.channel_gets(*self.posts("360p", "480p", first_id=80))
        await self.finished(4, timeout=10)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names(*ALL_FOUR))
        self.assertNotIn(SOURCE_ID, self.worker.active_tasks_by_anime)

    async def test_gives_up_after_order_wait_and_uploads_what_it_has_low_to_high(self):
        db.data["settings"]["order_wait"] = 1
        started = time.monotonic()
        await self.channel_gets(*self.posts("1080p", "720p"))
        await self.finished(2, timeout=10)
        self.assertGreaterEqual(time.monotonic() - started, 0.9, "it waited for the other qualities first")
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("720p", "1080p"))

    async def test_a_late_quality_is_not_held_a_second_time(self):
        db.data["settings"]["order_wait"] = 1
        await self.channel_gets(*self.posts("1080p"))
        await self.finished(1, timeout=10)
        late = time.monotonic()
        await self.channel_gets(*self.posts("360p", first_id=90))
        await self.finished(2, timeout=10)
        self.assertLess(time.monotonic() - late, 0.8, "the waiting time of this episode was already used")

    async def test_the_next_episode_already_waiting_ends_the_wait(self):
        posts = self.posts("1080p", first_id=70, ep="01") + self.posts("1080p", first_id=80, ep="02")
        started = time.monotonic()
        await self.channel_gets(*posts)
        await self.finished(1, timeout=10)
        self.assertLess(time.monotonic() - started, 8, "episode 1 is not held: episode 2 is already in the queue behind it")
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("1080p", ep="01"))
        await self.settle()
        self.assertIn("waiting for", self.worker.active_tasks_by_anime.get(SOURCE_ID, ""), "episode 2 now waits for ITS other qualities")
        db.data["settings"]["order_wait"] = 0
        await self.finished(2, timeout=10)
        self.assertEqual(len(self.uploads), 2)

    async def test_without_a_complete_set_the_wait_still_ends(self):
        db.data["settings"].update(order_wait=1, sticker_expected=[])
        await self.channel_gets(*self.posts("1080p", "480p"))
        await self.finished(2, timeout=10)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("480p", "1080p"))

    async def test_clear_queue_while_waiting_does_not_break_the_loop(self):
        await self.channel_gets(*self.posts("1080p"))
        await self.settle()
        self.assertIn(SOURCE_ID, self.worker.active_tasks_by_anime)
        self.worker.clear_pending_queue()
        await self.settle(0.1)
        await self.channel_gets(*self.posts(*ALL_FOUR, first_id=100))
        await self.finished(4, timeout=10)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names(*ALL_FOUR))

    async def test_a_removed_file_is_not_waited_for_or_uploaded(self):
        await self.channel_gets(*self.posts("1080p", "720p"))
        await self.settle()
        self.worker.remove_pending(1)                            # /qremove 1  = the 1080p file
        db.data["settings"]["order_wait"] = 0
        await self.finished(1, timeout=10)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("720p"))

    async def test_switching_the_order_off_releases_the_waiting_file_at_once(self):
        await self.channel_gets(*self.posts("1080p"))
        await self.settle()
        self.assertEqual(self.uploads, [])
        db.data["settings"]["order_mode"] = "off"
        await self.finished(1, timeout=10)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("1080p"))

    async def test_unknown_episode_number_is_not_held(self):
        post = ft.FakeMsg(60, SOURCE_ID, video=ft.media("[SubGroup] Solo Leveling (1080p) [ABCD1234].mkv", 700_000_000))
        self.connect().register(post)
        started = time.monotonic()
        await self.channel_gets(post)
        await self.finished(1, timeout=10)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(len(self.uploads), 1)

    async def test_paused_queue_is_left_to_the_pause_logic(self):
        self.worker.paused = True
        await self.channel_gets(*self.posts("1080p", "360p"))
        await self.settle()
        self.assertEqual(self.uploads, [])
        self.worker.paused = False
        db.data["settings"]["order_wait"] = 0
        await self.finished(2, timeout=10)
        self.assertEqual([u.name for u in self.uploads], self.uploaded_names("360p", "1080p"))


# =============================================================================
# 5. PANELS AND BUTTONS  (finish_panel.py plugged into pro_commands.py)
# =============================================================================
class _Stop(Exception):
    """what message.stop_propagation() raises in pyrogram"""


class FakeApp:
    def __init__(self):
        self.handlers = []

    def __getattr__(self, name):
        if name.startswith("on_"):
            def factory(flt=None, group=0):
                def decorate(func):
                    self.handlers.append((name, group, func))
                    return func
                return decorate
            return factory
        raise AttributeError(name)


class FakeQuery:
    def __init__(self, data, mid=2, chat_id=555):
        self.data = data
        self.from_user = SimpleNamespace(id=Config.OWNER_ID or 1)
        self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=mid, photo=object())


class PanelCase(DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app = FakeApp()
        pc.register_pro_handlers(self.app, None, ft._Filter("owner"))
        self.render = self.patch(pc, "_render", mock.AsyncMock())
        self.begin = self.patch(pc, "_begin", mock.AsyncMock())
        self.finish_input = self.patch(pc, "_finish_input", mock.AsyncMock())
        self.reply = self.patch(ui, "reply", mock.AsyncMock())
        pc.PENDING.clear()
        self.key = str(SOURCE_ID)

    def patch(self, target, name, replacement):
        patcher = mock.patch.object(target, name, new=replacement)
        patcher.start()
        self.addCleanup(patcher.stop)
        return replacement

    async def tap(self, data):
        query = FakeQuery(data)
        return await pc.route(None, query, data), query

    def rendered(self):
        return [c.args[2] for c in self.render.await_args_list]


class EveryButtonWorks(PanelCase):
    PANELS = ("p:home", "p:finish", "p:order", "p:aflist", f"p:afin:{SOURCE_ID}", "p:sticker", f"p:anime:{SOURCE_ID}", "p:filters",
              "p:help:0", "p:help:3")

    async def test_every_panel_fits_and_every_callback_is_short_and_handled(self):
        self.patch(live_worker, "send_finish_test", mock.AsyncMock(return_value="ok"))
        for mode in ("own", ""):                              # the anime panel looks different with an own rule
            await db.set_anime_field(SOURCE_ID, "finish_next_mode", "on" if mode else "")
            await db.set_anime_field(SOURCE_ID, "finish_promo_mode", mode)
            for cb in self.PANELS:
                banner, text, markup = await pc.build_from_cb(cb)
                self.assertLessEqual(ui.vis_len("\n".join(text)), ui.CAPTION_LIMIT, f"{cb}: the text is longer than a photo caption")
                for row in markup.inline_keyboard:
                    for button in row:
                        data = getattr(button, "callback_data", None)
                        if not data:
                            continue
                        self.assertLessEqual(len(data.encode()), 64, f"{cb}: {data}")
                        self.render.reset_mock()
                        toast, _ = await self.tap(data)
                        self.assertIsNotNone(toast, f"{cb}: button {button.text!r} -> {data} is not handled by anything")

    async def test_the_new_panels_are_reachable_from_home_sticker_and_anime_panel(self):
        def callbacks(markup):
            return [b.callback_data for row in markup.inline_keyboard for b in row if getattr(b, "callback_data", None)]
        self.assertIn("p:finish", callbacks((await pc.build_from_cb("p:home"))[2]))
        self.assertIn("p:order", callbacks((await pc.build_from_cb("p:home"))[2]))
        self.assertIn("p:finish", callbacks((await pc.build_from_cb("p:sticker"))[2]))
        self.assertIn(f"p:afin:{SOURCE_ID}", callbacks((await pc.build_from_cb(f"p:anime:{SOURCE_ID}"))[2]))
        self.assertIn("p:order", callbacks((await pc.build_from_cb("p:finish"))[2]))

    async def test_360p_has_a_button_everywhere_qualities_are_chosen(self):
        def callbacks(markup):
            return [b.callback_data for row in markup.inline_keyboard for b in row if getattr(b, "callback_data", None)]
        self.assertIn(f"a:{SOURCE_ID}:q:360p", callbacks((await pc.build_from_cb(f"p:anime:{SOURCE_ID}"))[2]))
        self.assertIn("c:gq:360p", callbacks((await pc.build_from_cb("p:filters"))[2]))
        self.assertIn("c:gq:360p", callbacks((await pc.build_from_cb("p:order"))[2]))
        self.assertIn("v:exp:360p", callbacks((await pc.build_from_cb("p:sticker"))[2]))
        self.assertIn("v:exp:360p", callbacks((await pc.build_from_cb("p:order"))[2]))
        db.data["settings"]["sticker_mode"] = "quality"
        self.assertIn("v:q:360p", callbacks((await pc.build_from_cb("p:sticker"))[2]))

    async def test_the_panels_show_the_state(self):
        await db.set_finish(next_on=True, promo_on=True, promo_msg_id=77, next_days=9)
        await db.set_order(mode="low_to_high", wait=120)
        text = "\n".join((await pc.build_from_cb("p:finish"))[1])
        self.assertIn("saved ✅", text)
        self.assertIn("+<code>9</code>".replace("+", ""), text)
        order_text = "\n".join((await pc.build_from_cb("p:order"))[1])
        self.assertIn("LOW → HIGH", order_text)
        self.assertIn("2 min", order_text)


class FinishTaps(PanelCase):
    async def test_toggles(self):
        toast, query = await self.tap("f:tg:next")
        self.assertEqual((toast, db.get_finish()["next_on"]), ("📝 Next-episode text: ON", True))
        self.assertEqual(self.rendered(), ["p:finish"])
        toast, _ = await self.tap("f:tg:sticker")
        self.assertEqual((toast, db.get_finish()["sticker_on"]), ("✨ Sticker: OFF", False))
        toast, _ = await self.tap("f:tg:promo")
        self.assertTrue(db.get_finish()["promo_on"])
        self.assertIn("no promo post is saved yet", toast)
        await db.set_finish(promo_msg_id=77, promo_on=False)
        toast, _ = await self.tap("f:tg:promo")
        self.assertEqual(toast, "📣 Promo post: ON")
        self.assertIsNone((await self.tap("f:tg:bogus"))[0])

    async def test_days_stepper_stays_between_1_and_60(self):
        for _ in range(3):
            await self.tap("f:days:-1")
        self.assertEqual(db.get_finish()["next_days"], 4)
        for _ in range(100):
            await self.tap("f:days:1")
        self.assertEqual(db.get_finish()["next_days"], 60)
        for _ in range(100):
            await self.tap("f:days:-1")
        self.assertEqual(db.get_finish()["next_days"], 1)

    async def test_default_text_button(self):
        await db.set_finish(next_template="Something else {date}")
        toast, _ = await self.tap("f:rst:g")
        self.assertEqual(db.get_finish()["next_template"], DEFAULT_NEXT_TEMPLATE)

    async def test_test_button_sends_the_pack_to_the_chat_of_the_button(self):
        send = self.patch(live_worker, "send_finish_test", mock.AsyncMock(return_value="Pack sent ✅"))
        toast, _ = await self.tap("f:test")
        self.assertEqual((toast, send.await_args.args), ("Pack sent ✅", (555, None)))
        await self.tap(f"f:test:{SOURCE_ID}")
        self.assertEqual(send.await_args.args, (555, SOURCE_ID))


class PerAnimeTaps(PanelCase):
    async def test_text_rule_buttons(self):
        toast, _ = await self.tap(f"f:nm:{self.key}:off")
        self.assertEqual((toast, db.get_finish(SOURCE_ID)["next_scope"]), ("📝 Text: OFF for this anime", "off"))
        self.assertEqual(self.rendered()[-1], f"p:afin:{self.key}")
        await self.tap(f"f:nm:{self.key}:on")
        self.assertEqual(db.get_finish(SOURCE_ID)["next_scope"], "anime")
        await self.tap(f"f:nm:{self.key}:global")
        self.assertEqual(db.get_finish(SOURCE_ID)["next_scope"], "global")
        self.assertIsNone((await self.tap(f"f:nm:{self.key}:sideways"))[0])

    async def test_own_days_start_from_the_global_days(self):
        await db.set_finish(next_days=7)
        await self.tap(f"f:nd:{self.key}:1")
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((plan["next_days"], plan["next_scope"]), (8, "anime"))
        for _ in range(100):
            await self.tap(f"f:nd:{self.key}:-1")
        self.assertEqual(db.get_finish(SOURCE_ID)["next_days"], 1)
        self.assertEqual(db.get_finish()["next_days"], 7, "the global days are untouched")

    async def test_use_global_clears_the_own_text_and_days(self):
        await db.set_anime_field(SOURCE_ID, "finish_next_mode", "on")
        await db.set_anime_field(SOURCE_ID, "finish_next_days", 3)
        await db.set_anime_field(SOURCE_ID, "finish_next_text", "mine {date}")
        await self.tap(f"f:rst:{self.key}")
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((plan["next_days"], plan["next_template"]), (7, DEFAULT_NEXT_TEMPLATE))

    async def test_own_promo_without_a_post_asks_for_it_first(self):
        toast, query = await self.tap(f"f:pm:{self.key}:own")
        self.assertEqual(toast, "")
        self.assertEqual(self.begin.await_args.args[2:], ("promo",))
        self.assertEqual(self.begin.await_args.kwargs["key"], self.key)
        self.assertEqual(db.get_finish(SOURCE_ID)["promo_scope"], "global", "nothing changes until the post is saved")
        await db.set_anime_field(SOURCE_ID, "finish_promo_msg_id", 88)
        await self.tap(f"f:pm:{self.key}:own")
        self.assertEqual(db.get_finish(SOURCE_ID)["promo_scope"], "anime")
        await self.tap(f"f:pm:{self.key}:off")
        self.assertEqual(db.get_finish(SOURCE_ID)["promo_scope"], "off")
        await self.tap(f"f:pm:{self.key}:global")
        self.assertEqual(db.get_finish(SOURCE_ID)["promo_scope"], "global")

    async def test_an_anime_that_was_removed_goes_back_to_the_list(self):
        for data in ("f:nm:999:on", "f:nd:999:1", "f:pm:999:off", "f:rst:999"):
            self.render.reset_mock()
            toast, _ = await self.tap(data)
            self.assertEqual((toast, self.rendered()), ("❌ Anime not found", ["p:aflist"]), data)


class OrderTaps(PanelCase):
    async def test_mode_radio(self):
        toast, _ = await self.tap("f:om:low_to_high")
        self.assertEqual((toast, db.get_order()["mode"], self.rendered()), ("⏱ Upload order: LOW → HIGH", "low_to_high", ["p:order"]))
        await self.tap("f:om:high_to_low")
        self.assertEqual(db.get_order()["mode"], "high_to_low")
        await self.tap("f:om:off")
        self.assertEqual(db.get_order()["mode"], "off")
        self.assertIsNone((await self.tap("f:om:sideways"))[0])

    async def test_wait_stepper_stays_between_0_and_one_hour(self):
        await self.tap("f:ow:60")
        self.assertEqual(db.get_order()["wait"], 360)
        for _ in range(100):
            await self.tap("f:ow:-60")
        self.assertEqual(db.get_order()["wait"], 0)
        toast, _ = await self.tap("f:ow:60")
        self.assertEqual((db.get_order()["wait"], toast), (60, "⏳ Longest wait: 1 min"))
        for _ in range(100):
            await self.tap("f:ow:60")
        self.assertEqual(db.get_order()["wait"], 3600)

    async def test_the_quality_chips_of_the_order_panel_use_the_normal_filter_buttons(self):
        await self.tap("c:gq:360p")
        self.assertIn("360p", db.get_qualities())


class TextInputFlow(PanelCase):
    async def test_the_prompt_buttons_start_the_flow(self):
        toast, _ = await self.tap("i:ntext:g")
        self.assertEqual((toast, self.begin.await_args.args[2], self.begin.await_args.kwargs["key"]), ("", "ntext", "g"))
        toast, _ = await self.tap(f"i:promo:{self.key}")
        self.assertEqual((toast, self.begin.await_args.args[2], self.begin.await_args.kwargs["key"]), ("", "promo", self.key))
        self.render.reset_mock()
        self.assertEqual((await self.tap("i:ntext:999"))[0], "❌ Anime not found")
        self.assertEqual(self.rendered(), ["p:animes"])

    async def test_a_good_text_is_saved_switched_on_and_previewed(self):
        with mock.patch.object(finish, "local_now", return_value=SAT_12_DEC):
            ok, reply = await pc.apply_setting({"kind": "ntext", "key": "g"}, "  Next episode on {weekday}, {date}  ")
        self.assertTrue(ok)
        plan = db.get_finish()
        self.assertEqual((plan["next_template"], plan["next_on"]), ("Next episode on {weekday}, {date}", True))
        self.assertIn("Next episode on Saturday, 19 December", reply)

    async def test_a_bad_text_is_refused_and_nothing_changes(self):
        ok, reply = await pc.apply_setting({"kind": "ntext", "key": "g"}, "see {title.__class__}")
        self.assertFalse(ok)
        self.assertIn("Invalid text", reply)
        self.assertEqual((db.get_finish()["next_template"], db.get_finish()["next_on"]), (DEFAULT_NEXT_TEMPLATE, False))

    async def test_dash_means_the_default(self):
        await db.set_finish(next_template="custom {date}")
        ok, _ = await pc.apply_setting({"kind": "ntext", "key": "g"}, "-")
        self.assertEqual((ok, db.get_finish()["next_template"]), (True, DEFAULT_NEXT_TEMPLATE))

    async def test_a_text_for_one_anime(self):
        ok, reply = await pc.apply_setting({"kind": "ntext", "key": self.key}, "Ep {next_episode} soon")
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((ok, plan["next_template"], plan["next_scope"]), (True, "Ep {next_episode} soon", "anime"))
        self.assertEqual(db.get_finish()["next_template"], DEFAULT_NEXT_TEMPLATE, "the global text is untouched")
        ok, _ = await pc.apply_setting({"kind": "ntext", "key": self.key}, "-")
        self.assertEqual(db.get_finish(SOURCE_ID)["next_template"], DEFAULT_NEXT_TEMPLATE)
        ok, reply = await pc.apply_setting({"kind": "ntext", "key": "999"}, "x")
        self.assertEqual((ok, reply), (False, "❌ Anime not found."))


class PromoPostFlow(PanelCase):
    """After 'Set Promo Post' the next message of the owner (any kind) is copied into the DB channel and remembered."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._channel = Config.DB_CHANNEL_ID
        Config.DB_CHANNEL_ID = DB_CHANNEL
        self.addCleanup(setattr, Config, "DB_CHANNEL_ID", self._channel)
        self.handler = next(f for name, group, f in self.app.handlers if f.__name__ == "pending_promo_handler")
        self.group = next(g for name, g, f in self.app.handlers if f.__name__ == "pending_promo_handler")
        self.client = SimpleNamespace(copy_message=mock.AsyncMock(return_value=SimpleNamespace(id=4242)))
        self.uid = Config.OWNER_ID or 1

    def message(self, text=None, mid=10):
        def stop():
            raise _Stop()
        return SimpleNamespace(id=mid, chat=SimpleNamespace(id=self.uid), from_user=SimpleNamespace(id=self.uid), text=text,
                               caption=None if text else "✦ FlyTon Anime", photo=None if text else object(), stop_propagation=stop)

    def wait_for_promo(self, key="g", age=0):
        pc.PENDING[self.uid] = {"kind": "promo", "key": key, "field": None, "cmd": None, "back": "p:finish",
                                "ts": time.time() - age, "msg": None}

    async def send(self, message):
        """True = the handler stopped propagation (it took the message)."""
        try:
            await self.handler(self.client, message)
        except _Stop:
            return True
        return False

    async def test_it_runs_before_the_normal_message_handlers(self):
        self.assertLess(self.group, 0)

    async def test_a_photo_is_copied_to_the_db_channel_and_saved_as_the_global_promo(self):
        self.wait_for_promo()
        self.assertTrue(await self.send(self.message()))
        self.client.copy_message.assert_awaited_once_with(chat_id=DB_CHANNEL, from_chat_id=self.uid, message_id=10)
        plan = db.get_finish()
        self.assertEqual((plan["promo_msg_id"], plan["promo_on"]), (4242, True))
        self.assertNotIn(self.uid, pc.PENDING)
        self.assertEqual(self.finish_input.await_count, 1)
        self.assertIn("Promo post saved and ON", self.reply.await_args.args[1])

    async def test_a_post_for_one_anime(self):
        self.wait_for_promo(key=self.key)
        self.assertTrue(await self.send(self.message()))
        plan = db.get_finish(SOURCE_ID)
        self.assertEqual((plan["promo_msg_id"], plan["promo_scope"]), (4242, "anime"))
        self.assertIsNone(db.get_finish()["promo_msg_id"], "the global promo is untouched")

    async def test_a_text_only_post_is_fine_too(self):
        self.wait_for_promo()
        self.assertTrue(await self.send(self.message("Join our channel!")))
        self.assertEqual(db.get_finish()["promo_msg_id"], 4242)

    async def test_dash_removes_the_saved_post(self):
        await db.set_finish(promo_msg_id=77, promo_on=True)
        self.wait_for_promo()
        self.assertTrue(await self.send(self.message("-")))
        self.assertEqual((db.get_finish()["promo_msg_id"], db.get_finish()["promo_on"]), (None, False))
        self.client.copy_message.assert_not_awaited()
        await db.set_anime_field(SOURCE_ID, "finish_promo_msg_id", 88)
        await db.set_anime_field(SOURCE_ID, "finish_promo_mode", "own")
        self.wait_for_promo(key=self.key)
        self.assertTrue(await self.send(self.message("-")))
        self.assertEqual(db.get_finish(SOURCE_ID)["promo_scope"], "global")

    async def test_nothing_is_taken_when_no_promo_is_awaited(self):
        self.assertFalse(await self.send(self.message()))
        pc.PENDING[self.uid] = {"kind": "ntext", "key": "g", "ts": time.time(), "back": "p:finish", "msg": None}
        self.assertFalse(await self.send(self.message("Next on {date}")), "the text flow belongs to the normal text handler")
        self.assertIn(self.uid, pc.PENDING)
        self.client.copy_message.assert_not_awaited()

    async def test_commands_still_work_while_waiting(self):
        self.wait_for_promo()
        self.assertFalse(await self.send(self.message("/cancel")))
        self.assertIn(self.uid, pc.PENDING)

    async def test_without_a_db_channel_it_says_so_and_keeps_waiting(self):
        Config.DB_CHANNEL_ID = None
        self.wait_for_promo()
        self.assertTrue(await self.send(self.message()))
        self.assertIn("DB_CHANNEL_ID", self.reply.await_args.args[1])
        self.assertIn(self.uid, pc.PENDING)
        self.assertIsNone(db.get_finish()["promo_msg_id"])

    async def test_a_telegram_error_is_reported_and_it_keeps_waiting(self):
        self.client.copy_message.side_effect = RuntimeError("CHAT_ADMIN_REQUIRED")
        self.wait_for_promo()
        self.assertTrue(await self.send(self.message()))
        self.assertIn("CHAT_ADMIN_REQUIRED", self.reply.await_args.args[1])
        self.assertIn(self.uid, pc.PENDING)
        self.assertIsNone(db.get_finish()["promo_msg_id"])

    async def test_a_prompt_that_timed_out_is_dropped(self):
        self.wait_for_promo(age=pc.PENDING_TTL + 5)
        self.assertTrue(await self.send(self.message()))
        self.assertNotIn(self.uid, pc.PENDING)
        self.client.copy_message.assert_not_awaited()

    async def test_an_anime_that_was_removed_meanwhile(self):
        self.wait_for_promo(key="999")
        self.assertTrue(await self.send(self.message()))
        self.assertNotIn(self.uid, pc.PENDING)
        self.client.copy_message.assert_not_awaited()
