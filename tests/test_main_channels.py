"""
MAIN CHANNELS   (v7: the Main Channel post can go to several channels)

    1. main_post.py helpers       channel keys, the posts of an old (one-channel) record, the one-line result
    2. database                   the list, the old one-channel setting, per-anime picks, /add_anime keeps every per-anime option
    3. the engine                 one post per channel, edited inside the window, one channel failing never stops the others
    4. panels and buttons         Main Channels panel, add / remove, per-anime picks

Run:   python -m unittest discover -s tests -v        (or:  python -m pytest tests -q)
"""
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_telegram  # noqa: E402,F401  (installs the pyrogram stand-in if needed, adds the project root to sys.path)
import test_finish as tf  # noqa: E402  (its DbCase / PanelCase helpers; used as tf.X so the tests are not collected twice)

from pyrogram.errors import MessageNotModified  # noqa: E402

import main_post  # noqa: E402
from database import MAIN_CHANNEL_LIMIT, db  # noqa: E402
from worker import AutomationWorker  # noqa: E402

SOURCE_ID, TARGET_ID = tf.SOURCE_ID, tf.TARGET_ID
A, B, C = -100111, -100222, "@third_channel"


# =============================================================================
# 1. HELPERS
# =============================================================================
class ChannelKeys(unittest.TestCase):
    def test_the_same_channel_has_one_key(self):
        self.assertEqual(main_post.chan_key(-100123), "-100123")
        self.assertEqual(main_post.chan_key("-100123"), "-100123")
        self.assertEqual(main_post.chan_key("@FlyTon_Anime"), main_post.chan_key("flyton_anime"))
        self.assertEqual(main_post.chan_key("  @FlyTon_Anime "), "flyton_anime")

    def test_label_is_the_title_else_the_id(self):
        self.assertEqual(main_post.channel_label({"id": -1, "title": "FlyTon Anime"}), "FlyTon Anime")
        self.assertEqual(main_post.channel_label({"id": "@x", "title": ""}), "@x")


class RememberedPosts(unittest.TestCase):
    channels = [{"id": A, "title": ""}, {"id": B, "title": ""}]

    def test_nothing_remembered(self):
        self.assertEqual(main_post.posts_of(None, self.channels), {})
        self.assertEqual(main_post.posts_of({}, self.channels), {})

    def test_a_record_with_posts(self):
        record = {"posts": {str(A): {"msg": 5, "photo": True, "pic": "P"}, str(B): {"msg": 6}, "junk": "x", "7": {"msg": 0}}}
        self.assertEqual(main_post.posts_of(record, self.channels),
                         {str(A): {"msg": 5, "photo": True, "pic": "P"}, str(B): {"msg": 6, "photo": False, "pic": None}})

    def test_a_record_of_the_one_channel_version_belongs_to_the_first_channel(self):
        record = {"main_msg_id": 9, "has_photo": True, "pic_file_id": "OLD", "episodes": ["01"]}
        self.assertEqual(main_post.posts_of(record, self.channels), {str(A): {"msg": 9, "photo": True, "pic": "OLD"}})
        self.assertEqual(main_post.posts_of(record, []), {})


class ResultLine(unittest.TestCase):
    def r(self, outcome, name="Ch", photo=False, error=""):
        return {"channel": {"id": 1, "title": name}, "outcome": outcome, "photo": photo, "error": error}

    def test_one_channel_keeps_the_old_short_lines(self):
        t = main_post.status_text
        self.assertEqual(t([self.r("posted", photo=True)], "05", "720p"), "Posted with Pic ✅ (Ep 05)")
        self.assertEqual(t([self.r("posted")], "05", "720p"), "Posted (Ep 05) ✅")
        self.assertEqual(t([self.r("edited")], "05", "480p, 720p"), "Edited (Ep 05 | 480p, 720p) ✅")
        self.assertEqual(t([self.r("synced")], "05", "720p"), "Synced (Ep 05 | 720p) ✅")
        self.assertEqual(t([self.r("failed", error="CHAT_ADMIN_REQUIRED")], "05", "720p"), "Failed (CHAT_ADMIN_REQUIRED)")

    def test_no_channel_chosen(self):
        self.assertIn("no Main Channel", main_post.status_text([], "05", "720p"))

    def test_several_channels(self):
        t = main_post.status_text
        self.assertEqual(t([self.r("posted"), self.r("edited")], "05", "720p"), "2/2 channels ✅ (Ep 05)")
        line = t([self.r("posted", "One"), self.r("failed", "Two", error="CHAT_WRITE_FORBIDDEN")], "05", "720p")
        self.assertEqual(line, "1/2 channels ✅ (Ep 05) | Failed: Two (CHAT_WRITE_FORBIDDEN)")

    def test_a_long_list_of_failures_stays_short(self):
        results = [self.r("failed", f"C{i}", error="x" * 200) for i in range(5)]
        line = main_post.status_text(results, "05", "720p")
        self.assertTrue(line.startswith("0/5 channels ✅"))
        self.assertIn("+2 more", line)
        self.assertLess(len(line), 400)


# =============================================================================
# 2. DATABASE
# =============================================================================
class MainChannelList(tf.DbCase):
    async def test_a_fresh_database_has_no_main_channel(self):
        self.assertEqual((db.get_main_channels(), db.get_main_channel()), ([], None))

    async def test_add_remove_and_order(self):
        self.assertEqual(await db.add_main_channel(A, "One"), "added")
        self.assertEqual(await db.add_main_channel("-100222"), "added")
        self.assertEqual(await db.add_main_channel(C, "Three"), "added")
        self.assertEqual(db.get_main_channels(), [{"id": A, "title": "One"}, {"id": B, "title": ""}, {"id": C, "title": "Three"}])
        self.assertEqual(db.get_main_channel(), A, "the old one-channel screens show the first channel")
        self.assertTrue(await db.remove_main_channel(B))
        self.assertFalse(await db.remove_main_channel(B))
        self.assertEqual([c["id"] for c in db.get_main_channels()], [A, C])

    async def test_the_same_channel_is_not_added_twice_but_gets_its_name(self):
        await db.add_main_channel("@Third_Channel")
        self.assertEqual(await db.add_main_channel("third_channel", "Third"), "exists")
        self.assertEqual(await db.add_main_channel(C), "exists")
        self.assertEqual(db.get_main_channels(), [{"id": "@Third_Channel", "title": "Third"}])

    async def test_the_limit(self):
        for i in range(MAIN_CHANNEL_LIMIT):
            self.assertEqual(await db.add_main_channel(-1000 - i), "added")
        self.assertEqual(await db.add_main_channel(-5), "full")
        self.assertEqual(len(db.get_main_channels()), MAIN_CHANNEL_LIMIT)

    async def test_the_old_set_main_channel_command_makes_it_the_only_one(self):
        await db.add_main_channel(A)
        await db.add_main_channel(B)
        await db.set_main_channel("-100333")
        self.assertEqual(db.get_main_channels(), [{"id": -100333, "title": ""}])
        await db.set_main_channel("@name")
        self.assertEqual(db.get_main_channels(), [{"id": "@name", "title": ""}])

    async def test_a_database_saved_by_the_one_channel_version_still_works(self):
        db.data["settings"]["main_channel_id"] = -100999
        db.data["settings"].pop("main_channels", None)
        self.assertEqual(db.get_main_channels(), [{"id": -100999, "title": ""}])
        self.assertEqual(db.get_main_channel(), -100999)
        await db.add_main_channel(B)
        self.assertEqual([c["id"] for c in db.get_main_channels()], [-100999, B], "the old channel stays first")
        self.assertIsNone(db.data["settings"]["main_channel_id"], "the list replaced the old key")

    async def test_removing_the_last_channel_does_not_bring_the_old_one_back(self):
        db.data["settings"]["main_channel_id"] = -100999
        self.assertTrue(await db.remove_main_channel(-100999))
        self.assertEqual(db.get_main_channels(), [])

    async def test_broken_entries_are_ignored(self):
        db.data["settings"]["main_channels"] = [None, "x", {"id": ""}, {"id": A}, {"id": str(A)}, {"title": "no id"}]
        self.assertEqual(db.get_main_channels(), [{"id": A, "title": ""}])


class PerAnimePick(tf.DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for c in (A, B, C):
            await db.add_main_channel(c)

    def ids(self):
        return [c["id"] for c in db.get_anime_main_channels(SOURCE_ID)]

    async def test_default_is_every_channel(self):
        self.assertEqual(self.ids(), [A, B, C])

    async def test_pick_some_none_or_all(self):
        self.assertTrue(await db.set_anime_main_pick(SOURCE_ID, [B]))
        self.assertEqual(self.ids(), [B])
        await db.set_anime_main_pick(SOURCE_ID, [])
        self.assertEqual(self.ids(), [], "an empty pick = this anime posts nowhere")
        await db.set_anime_main_pick(SOURCE_ID, [C, A])
        self.assertEqual(self.ids(), [A, C], "the order of the list wins")
        await db.set_anime_main_pick(SOURCE_ID, [A, B, C])
        self.assertIsNone(db.get_anime(SOURCE_ID).get("main_pick"), "everything ticked = back to the default")
        await db.set_anime_main_pick(SOURCE_ID, [A])
        await db.set_anime_main_pick(SOURCE_ID, None)
        self.assertEqual(self.ids(), [A, B, C])

    async def test_unknown_channels_in_a_pick_are_dropped(self):
        await db.set_anime_main_pick(SOURCE_ID, [B, -1, "@nobody"])
        self.assertEqual(db.get_anime(SOURCE_ID)["main_pick"], [B])

    async def test_a_removed_channel_disappears_from_the_pick_too(self):
        await db.set_anime_main_pick(SOURCE_ID, [A, B])
        await db.remove_main_channel(B)
        self.assertEqual(self.ids(), [A])

    async def test_a_channel_added_later_joins_the_default_but_not_a_chosen_list(self):
        await db.set_anime_main_pick(SOURCE_ID, [A])
        await db.add_main_channel(-100444)
        self.assertEqual(self.ids(), [A])
        await db.set_anime_main_pick(SOURCE_ID, None)
        self.assertEqual(self.ids(), [A, B, C, -100444])

    async def test_unknown_anime(self):
        self.assertFalse(await db.set_anime_main_pick(999, [A]))
        self.assertEqual([c["id"] for c in db.get_anime_main_channels(999)], [A, B, C])


class AddAnimeAgain(tf.DbCase):
    async def test_every_per_anime_option_survives_a_second_add_anime(self):
        await db.add_main_channel(A)
        await db.add_main_channel(B)
        await db.set_anime_main_pick(SOURCE_ID, [B])
        for field, value in (("finish_next_mode", "on"), ("finish_next_days", 3), ("finish_next_text", "Soon {date}"),
                             ("finish_promo_mode", "own"), ("finish_promo_msg_id", 88), ("offset", 4), ("status", "Airing")):
            self.assertTrue(await db.set_anime_field(SOURCE_ID, field, value))
        await db.add_anime(SOURCE_ID, TARGET_ID, "s02", "leech_rename", "Solo Leveling 2")
        info = db.get_anime(SOURCE_ID)
        self.assertEqual((info["title"], info["season"], info["mode"]), ("Solo Leveling 2", "S02", "leech_rename"))
        self.assertEqual(info["main_pick"], [B])
        self.assertEqual((info["finish_next_mode"], info["finish_next_days"], info["finish_next_text"]), ("on", 3, "Soon {date}"))
        self.assertEqual((info["finish_promo_mode"], info["finish_promo_msg_id"]), ("own", 88))
        self.assertEqual((info["offset"], info["status"]), (4, "Airing"))

    async def test_a_brand_new_anime_has_no_leftovers(self):
        await db.add_anime(-100777, -100778, "S01", "rename_only", "New")
        info = db.get_anime(-100777)
        for field in ("main_pick", "finish_next_mode", "finish_promo_msg_id"):
            self.assertNotIn(field, info)


class OldCleanUp(tf.DbCase):
    async def test_dead_keys_do_not_come_back_from_an_old_database(self):
        db._merge_loaded_data({"sticker_done": ["x_S01_E01"], "settings": {"sticker_auto_v4": True, "tag": "T", "sticker_v5": True}})
        self.assertNotIn("sticker_auto_v4", db.data["settings"])
        self.assertNotIn("sticker_done", db.data)
        self.assertEqual(db.data["settings"]["tag"], "T")


# =============================================================================
# 3. THE ENGINE  (worker._sync_main_channel_post with a recording bot)
# =============================================================================
class MainBot:
    """Records every call as (kind, chat_id, kwargs). fail[(kind, chat_id)] = [exception | None, ...] makes the next calls of that kind raise."""

    def __init__(self):
        self.calls = []
        self.fail = {}
        self._next = {}

    def _do(self, kind, chat_id, **kw):
        failing = self.fail.get((kind, chat_id))
        if failing:
            exc = failing.pop(0)
            if exc is not None:
                raise exc
        self.calls.append((kind, chat_id, kw))
        if kind in ("photo", "text"):                      # only a new message gets a new id
            self._next[chat_id] = self._next.get(chat_id, 100) + 1
        return SimpleNamespace(id=self._next.get(chat_id, 100), photo=SimpleNamespace(file_id="SENT-PIC") if kind == "photo" else None)

    def break_channel(self, chat_id, error):
        """Both the picture and the text fallback are refused (a photo that fails alone falls back to a text post)."""
        self.fail[("photo", chat_id)] = [RuntimeError(error)]
        self.fail[("text", chat_id)] = [RuntimeError(error)]

    async def get_chat(self, chat_id):
        return SimpleNamespace(id=chat_id, username=None)

    async def send_photo(self, chat_id, **kw):
        return self._do("photo", chat_id, **kw)

    async def send_message(self, chat_id, **kw):
        return self._do("text", chat_id, **kw)

    async def edit_message_caption(self, chat_id, message_id, **kw):
        return self._do("edit_caption", chat_id, message_id=message_id, **kw)

    async def edit_message_text(self, chat_id, message_id, **kw):
        return self._do("edit_text", chat_id, message_id=message_id, **kw)

    async def edit_message_media(self, chat_id, message_id, **kw):
        return self._do("edit_media", chat_id, message_id=message_id, **kw)

    async def delete_messages(self, chat_id, ids):
        return self._do("delete", chat_id, ids=ids)


class EngineCase(tf.DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        db.data["main_posts"] = {}
        db.data["settings"]["auto_post_enabled"] = True
        self.worker = AutomationWorker()
        self.bot = self.worker.bot_app = MainBot()
        patcher = mock.patch.object(self.worker, "_fetch_anilist_genres", new=mock.AsyncMock(return_value="Action"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.info = db.get_anime(SOURCE_ID)

    def set_picture(self, file_id="PIC-1"):
        db.data["animes"][str(SOURCE_ID)]["post_pic_file_id"] = file_id

    async def upload(self, episode="01", quality="720p", msg_id=77):
        cfg = db.get_anime(SOURCE_ID)
        return await self.worker._sync_main_channel_post(
            anime_cfg=cfg, parsed={"season": "S01", "episode": episode, "quality": quality}, uploaded_msg=SimpleNamespace(id=msg_id))

    def kinds(self, chat_id):
        return [k for k, c, _ in self.bot.calls if c == chat_id]

    def calls_to(self, chat_id, kind=None):
        return [(k, kw) for k, c, kw in self.bot.calls if c == chat_id and (kind is None or k == kind)]

    def record(self):
        return db.data["main_posts"][f"anime_{SOURCE_ID}"]


class Disabled(EngineCase):
    async def test_no_main_channel_at_all(self):
        self.assertIn("Disabled", await self.upload())
        self.assertEqual(self.bot.calls, [])

    async def test_auto_post_off(self):
        await db.add_main_channel(A)
        db.data["settings"]["auto_post_enabled"] = False
        self.assertIn("Disabled", await self.upload())
        self.assertEqual(self.bot.calls, [])

    async def test_an_anime_that_picked_no_channel_posts_nowhere(self):
        await db.add_main_channel(A)
        await db.add_main_channel(B)
        await db.set_anime_main_pick(SOURCE_ID, [])
        self.assertIn("no Main Channel", await self.upload())
        self.assertEqual(self.bot.calls, [])
        self.assertNotIn(f"anime_{SOURCE_ID}", db.data["main_posts"])


class OneChannelAsBefore(EngineCase):
    """The way it always worked: one channel, one post, edited inside the window."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        db.data["settings"]["main_channel_id"] = A          # a database saved by the one-channel version
        db.data["settings"]["main_channels"] = []

    async def test_first_upload_posts_text_when_there_is_no_picture(self):
        self.assertEqual(await self.upload(), "Posted (Ep 01) ✅")
        self.assertEqual(self.kinds(A), ["text"])
        self.assertEqual(self.record()["posts"][str(A)], {"msg": 101, "photo": False, "pic": None})

    async def test_first_upload_posts_the_picture(self):
        self.set_picture()
        self.assertEqual(await self.upload(), "Posted with Pic ✅ (Ep 01)")
        self.assertEqual(self.kinds(A), ["photo"])
        self.assertEqual(self.calls_to(A, "photo")[0][1]["photo"], "PIC-1")
        self.assertIn("Solo Leveling", self.calls_to(A, "photo")[0][1]["caption"])
        self.assertEqual(self.record()["posts"][str(A)], {"msg": 101, "photo": True, "pic": "PIC-1"})

    async def test_the_next_quality_edits_the_same_post(self):
        self.set_picture()
        await self.upload(quality="480p")
        self.assertEqual(await self.upload(quality="720p"), "Edited (Ep 01 | 480p, 720p) ✅")
        self.assertEqual(self.kinds(A), ["photo", "edit_caption"])
        edit = self.calls_to(A, "edit_caption")[0][1]
        self.assertEqual(edit["message_id"], 101)
        self.assertIn("480p, 720p", edit["caption"])
        self.assertEqual(self.record()["qualities"], ["480p", "720p"])

    async def test_a_new_episode_inside_the_window_joins_the_same_post(self):
        await self.upload(episode="03")
        await self.upload(episode="04")
        self.assertIn("03 &amp; 04", self.calls_to(A, "edit_text")[0][1]["text"])

    async def test_after_the_window_a_fresh_post_is_made(self):
        await self.upload()
        self.record()["created_at"] = time.time() - 13 * 3600
        self.assertEqual(await self.upload(episode="02"), "Posted (Ep 02) ✅")
        self.assertEqual(self.kinds(A), ["text", "text"])
        self.assertEqual(self.record()["posts"][str(A)]["msg"], 102)

    async def test_a_post_of_the_old_version_is_still_edited(self):
        """The record of the one-channel version has main_msg_id at the top and no "posts"."""
        db.data["main_posts"][f"anime_{SOURCE_ID}"] = {
            "main_msg_id": 55, "target_msg_id": 70, "episodes": ["01"], "qualities": ["480p"], "has_photo": False,
            "pic_file_id": None, "created_at": time.time() - 3600, "updated_at": time.time() - 3600}
        self.assertEqual(await self.upload(quality="720p"), "Edited (Ep 01 | 480p, 720p) ✅")
        self.assertEqual(self.kinds(A), ["edit_text"])
        self.assertEqual(self.calls_to(A, "edit_text")[0][1]["message_id"], 55)
        self.assertEqual(self.record()["posts"][str(A)]["msg"], 55, "the record is converted to the new format")
        self.assertNotIn("main_msg_id", self.record())

    async def test_a_failure_is_reported_like_before(self):
        self.bot.break_channel(A, "CHAT_WRITE_FORBIDDEN")
        self.assertEqual(await self.upload(), "Failed (CHAT_WRITE_FORBIDDEN)")
        self.assertNotIn(f"anime_{SOURCE_ID}", db.data["main_posts"], "nothing is remembered when nothing was posted")

    async def test_a_deleted_post_is_replaced(self):
        await self.upload()
        self.bot.fail[("edit_text", A)] = [RuntimeError("MESSAGE_ID_INVALID")]
        self.assertEqual(await self.upload(quality="1080p"), "Posted (Ep 01) ✅")
        self.assertEqual(self.record()["posts"][str(A)]["msg"], 102)

    async def test_an_unchanged_post_is_just_synced(self):
        await self.upload()
        self.bot.fail[("edit_text", A)] = [MessageNotModified()]
        self.assertEqual(await self.upload(), "Synced (Ep 01 | 720p) ✅")
        self.assertEqual(self.record()["posts"][str(A)]["msg"], 101)

    async def test_a_new_picture_replaces_the_picture_of_the_post(self):
        self.set_picture("PIC-1")
        await self.upload()
        self.set_picture("PIC-2")
        await self.upload(quality="1080p")
        self.assertEqual(self.kinds(A), ["photo", "edit_media"])
        self.assertEqual(self.record()["posts"][str(A)]["pic"], "PIC-2")

    async def test_a_picture_added_later_turns_the_text_post_into_a_picture_post(self):
        await self.upload()
        self.set_picture()
        await self.upload(quality="1080p")
        self.assertEqual(self.kinds(A), ["text", "delete", "photo"])
        self.assertEqual(self.record()["posts"][str(A)], {"msg": 102, "photo": True, "pic": "PIC-1"})


class SeveralChannels(EngineCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await db.add_main_channel(A, "One")
        await db.add_main_channel(B, "Two")
        self.set_picture()

    async def test_every_channel_gets_its_own_post(self):
        self.assertEqual(await self.upload(), "2/2 channels ✅ (Ep 01)")
        self.assertEqual((self.kinds(A), self.kinds(B)), (["photo"], ["photo"]))
        posts = self.record()["posts"]
        self.assertEqual({k: v["msg"] for k, v in posts.items()}, {str(A): 101, str(B): 101})
        self.assertEqual(self.calls_to(A, "photo")[0][1]["caption"], self.calls_to(B, "photo")[0][1]["caption"])

    async def test_the_next_quality_edits_each_channels_own_post(self):
        await self.bot.send_message(B, text="makes the ids of the two channels differ")
        await self.upload(quality="480p")
        await self.upload(quality="720p")
        self.assertEqual(self.calls_to(A, "edit_caption")[0][1]["message_id"], 101)
        self.assertEqual(self.calls_to(B, "edit_caption")[0][1]["message_id"], 102)
        self.assertEqual(self.record()["qualities"], ["480p", "720p"])

    async def test_one_channel_failing_never_stops_the_others(self):
        self.bot.break_channel(A, "CHAT_ADMIN_REQUIRED")
        line = await self.upload()
        self.assertEqual(line, "1/2 channels ✅ (Ep 01) | Failed: One (CHAT_ADMIN_REQUIRED)")
        self.assertEqual((self.kinds(A), self.kinds(B)), ([], ["photo"]))
        self.assertEqual(list(self.record()["posts"]), [str(B)])

    async def test_the_failed_channel_gets_a_fresh_post_next_time_while_the_other_is_edited(self):
        self.bot.break_channel(A, "CHAT_ADMIN_REQUIRED")
        await self.upload(quality="480p")
        self.assertEqual(await self.upload(quality="720p"), "2/2 channels ✅ (Ep 01)")
        self.assertEqual(self.kinds(A), ["photo"])
        self.assertEqual(self.kinds(B), ["photo", "edit_caption"])
        self.assertEqual(sorted(self.record()["posts"]), sorted([str(A), str(B)]))

    async def test_every_channel_failing(self):
        for chat in (A, B):
            self.bot.break_channel(chat, "boom")
        self.assertEqual(await self.upload(), "0/2 channels ✅ (Ep 01) | Failed: One (boom), Two (boom)")
        self.assertNotIn(f"anime_{SOURCE_ID}", db.data["main_posts"])

    async def test_a_channel_added_inside_the_window_gets_a_fresh_post_the_others_are_edited(self):
        await self.upload(quality="480p")
        await db.add_main_channel(C, "Three")
        self.assertEqual(await self.upload(quality="720p"), "3/3 channels ✅ (Ep 01)")
        self.assertEqual(self.kinds(A), ["photo", "edit_caption"])
        self.assertEqual(self.kinds(C), ["photo"])
        self.assertIn("480p, 720p", self.calls_to(C, "photo")[0][1]["caption"])

    async def test_a_removed_channel_is_left_alone(self):
        await self.upload(quality="480p")
        await db.remove_main_channel(B)
        self.assertEqual(await self.upload(quality="720p"), "Edited (Ep 01 | 480p, 720p) ✅")
        self.assertEqual(self.kinds(B), ["photo"], "no call to it after it was removed")
        self.assertIn(str(B), self.record()["posts"], "its post is remembered in case it is added again inside the window")

    async def test_an_anime_that_picked_one_channel_posts_only_there(self):
        await db.set_anime_main_pick(SOURCE_ID, [B])
        self.assertEqual(await self.upload(), "Posted with Pic ✅ (Ep 01)")
        self.assertEqual((self.kinds(A), self.kinds(B)), ([], ["photo"]))

    async def test_two_animes_with_their_own_channels_do_not_mix(self):
        other = tf.anime_row() | {"source_id": -100556, "target_id": -100998, "title": "Other Show"}
        db.data["animes"]["-100556"] = other
        await db.set_anime_main_pick(SOURCE_ID, [A])
        await db.set_anime_main_pick(-100556, [B])
        await self.upload()
        await self.worker._sync_main_channel_post(
            anime_cfg=db.get_anime(-100556), parsed={"season": "S01", "episode": "07", "quality": "720p"}, uploaded_msg=SimpleNamespace(id=5))
        self.assertIn("Solo Leveling", self.calls_to(A, "photo")[0][1]["caption"])
        self.assertEqual((self.kinds(A), self.kinds(B)), (["photo"], ["text"]))       # only Solo Leveling has a picture
        self.assertIn("Other Show", self.calls_to(B)[0][1]["text"])
        self.assertEqual(self.record()["posts"].keys(), {str(A)})
        self.assertEqual(db.data["main_posts"]["anime_-100556"]["posts"].keys(), {str(B)})

    async def test_picking_other_channels_later_posts_there_and_leaves_the_rest(self):
        await self.upload(quality="480p")
        await db.set_anime_main_pick(SOURCE_ID, [B])
        await self.upload(quality="720p")
        self.assertEqual(self.kinds(A), ["photo"])
        self.assertEqual(self.kinds(B), ["photo", "edit_caption"])

    async def test_a_channel_that_is_a_username_works_too(self):
        await db.add_main_channel(C, "Three")
        await self.upload(quality="480p")
        self.assertEqual(self.kinds(C), ["photo"])
        await self.upload(quality="720p")
        self.assertEqual(self.kinds(C), ["photo", "edit_caption"])

    async def test_after_the_window_every_channel_gets_a_fresh_post(self):
        await self.upload()
        self.record()["created_at"] = time.time() - 13 * 3600
        self.assertEqual(await self.upload(episode="02"), "2/2 channels ✅ (Ep 02)")
        self.assertEqual((self.kinds(A), self.kinds(B)), (["photo", "photo"], ["photo", "photo"]))

    async def test_reset_makes_every_channel_start_fresh(self):
        await self.upload()
        await db.clear_active_anime_main_post(SOURCE_ID)
        await self.upload(episode="02")
        self.assertEqual((self.kinds(A), self.kinds(B)), (["photo", "photo"], ["photo", "photo"]))

    async def test_one_channel_without_changes_does_not_hide_the_other_ones_edit(self):
        await self.upload(quality="480p")
        self.bot.fail[("edit_caption", A)] = [MessageNotModified()]
        self.assertEqual(await self.upload(quality="720p"), "2/2 channels ✅ (Ep 01)")
        self.assertEqual(self.record()["posts"][str(A)]["msg"], 101)
        self.assertEqual(self.record()["qualities"], ["480p", "720p"])

    async def test_a_new_post_for_one_channel_keeps_the_other_channels_post(self):
        await self.upload(quality="480p")
        self.bot.fail[("edit_caption", A)] = [RuntimeError("MESSAGE_ID_INVALID")]
        await self.upload(quality="720p")
        self.assertEqual(self.kinds(A), ["photo", "photo"], "a post that cannot be edited is replaced")
        self.assertEqual(self.record()["posts"][str(A)]["msg"], 102)
        self.assertEqual(self.record()["posts"][str(B)]["msg"], 101)


# =============================================================================
# 4. PANELS AND BUTTONS  (main_panel.py plugged into pro_commands.py)
# =============================================================================
import main_panel  # noqa: E402
import pro_commands as pc  # noqa: E402
import ui  # noqa: E402


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if getattr(b, "callback_data", None)]


class Chats:
    """The controller bot as far as the Add Channel flow needs it: get_chat / get_chat_member."""

    def __init__(self, known, admin=True):
        self.known = known                       # "@name" (lower case) or id -> (chat id, title)
        self.admin = admin
        self.asked = []

    async def get_chat(self, ref):
        self.asked.append(ref)
        found = self.known.get(ref.lower() if isinstance(ref, str) else ref)
        if found is None:
            raise RuntimeError("CHANNEL_INVALID: no such channel")
        return SimpleNamespace(id=found[0], title=found[1])

    async def get_chat_member(self, chat_id, who):
        return SimpleNamespace(status="ChatMemberStatus.ADMINISTRATOR" if self.admin else "ChatMemberStatus.MEMBER")


class MainPanelCase(tf.PanelCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot_chats = Chats({"@flyton_anime": (-1001, "FlyTon Anime"), "@backup_ch": (-1002, "Backup"), -1003: (-1003, "By Id"),
                                "@third_channel": (-1004, "Third")})
        self.patch(main_panel.worker, "bot_app", self.bot_chats)

    async def fill(self, *ids):
        for i, cid in enumerate(ids):
            await db.add_main_channel(cid, f"Channel {i + 1}")


class EveryMainButtonWorks(MainPanelCase):
    async def test_every_panel_fits_and_every_callback_is_short_and_handled(self):
        for channels in ((), (A,), (A, B, C)):
            db.data["settings"]["main_channels"] = []
            await self.fill(*channels)
            for pick in (None, [], [B]):
                await db.set_anime_main_pick(SOURCE_ID, pick)
                for cb in ("p:post", "p:home", "p:mch", "p:amlist", f"p:amch:{SOURCE_ID}", f"p:anime:{SOURCE_ID}", "p:help:2", "p:help:3"):
                    banner, text, markup = await pc.build_from_cb(cb)
                    self.assertLessEqual(ui.vis_len("\n".join(text)), ui.CAPTION_LIMIT, f"{cb}: longer than a photo caption")
                    for data in callbacks(markup):
                        self.assertLessEqual(len(data.encode()), 64, f"{cb}: {data}")
                        self.render.reset_mock()
                        toast, _ = await self.tap(data)
                        self.assertIsNotNone(toast, f"{cb}: {data} is not handled by anything")

    async def test_the_old_buttons_of_messages_sent_before_still_open_their_page(self):
        for old, new in (("help_thumb", "p:help:4"), ("help_leech", "p:help:5"), ("help_filter", "p:help:6"), ("help_settings", "p:help:7")):
            banner, text, _ = await pc.build_from_cb(new)
            self.assertEqual(pc._legacy(old), new)
        titles = [t for t, _ in pc.HELP_PAGES]
        self.assertIn("Thumb", titles[3])
        self.assertIn("Leech", titles[4])
        self.assertIn("Filters", titles[5])
        self.assertIn("Settings", titles[6])

    async def test_plug_in_buttons_are_known_without_a_list_of_heads(self):
        for data in ("f:tg:next", "m:rm:-1", "m:all:1"):
            self.assertEqual(pc._legacy(data), data)
        self.assertIsNone(pc._legacy("zz:unknown"))


class WhereTheyAreShown(MainPanelCase):
    async def test_home_post_and_anime_panels_show_the_channels(self):
        await self.fill(A, B, C)
        post = "\n".join((await pc.build_from_cb("p:post"))[1])
        self.assertIn("3 channels", post)
        self.assertIn("p:mch", callbacks((await pc.build_from_cb("p:post"))[2]))
        self.assertIn("3 channels", "\n".join((await pc.build_from_cb("p:home"))[1]))
        anime = await pc.build_from_cb(f"p:anime:{SOURCE_ID}")
        self.assertIn("all 3", "\n".join(anime[1]))
        self.assertIn(f"p:amch:{SOURCE_ID}", callbacks(anime[2]))
        await db.set_anime_main_pick(SOURCE_ID, [B])
        self.assertIn("1 of 3", "\n".join((await pc.build_from_cb(f"p:anime:{SOURCE_ID}"))[1]))
        await db.set_anime_main_pick(SOURCE_ID, [])
        self.assertIn("none", "\n".join((await pc.build_from_cb(f"p:anime:{SOURCE_ID}"))[1]))

    async def test_no_channel_yet(self):
        self.assertIn("not set", "\n".join((await pc.build_from_cb("p:post"))[1]))
        self.assertIn("not set", "\n".join((await pc.build_from_cb(f"p:anime:{SOURCE_ID}"))[1]))
        banner, text, markup = await pc.build_from_cb("p:mch")
        self.assertIn("No Main Channel yet", "\n".join(text))
        self.assertIn("i:mch:g", callbacks(markup))
        self.assertEqual([c for c in callbacks(markup) if c.startswith("m:rm:")], [])
        banner, text, markup = await pc.build_from_cb(f"p:amch:{SOURCE_ID}")
        self.assertIn("Add one first", "\n".join(text))

    async def test_the_list_panel_has_a_remove_button_per_channel(self):
        await self.fill(A, B, C)
        banner, text, markup = await pc.build_from_cb("p:mch")
        self.assertEqual([c for c in callbacks(markup) if c.startswith("m:rm:")], [f"m:rm:{A}", f"m:rm:{B}", f"m:rm:{C}"])
        body = "\n".join(text)
        for name in ("Channel 1", "Channel 2", "Channel 3"):
            self.assertIn(name, body)

    async def test_the_one_channel_version_database_shows_its_channel(self):
        db.data["settings"]["main_channel_id"] = -100999
        db.data["settings"]["main_channels"] = []
        self.assertIn("1 channel", "\n".join((await pc.build_from_cb("p:post"))[1]))
        self.assertIn("-100999", "\n".join((await pc.build_from_cb("p:mch"))[1]))

    async def test_the_command_opens_the_panel(self):
        commands = [f for name, group, f in self.app.handlers if name == "on_message"]
        self.assertTrue(commands)           # registered together with /finish and /order (checked by the panel loop above)


class RemoveButton(MainPanelCase):
    async def test_two_taps_remove_one_channel(self):
        await self.fill(A, B)
        toast, _ = await self.tap(f"m:rm:{A}")
        self.assertIn("again", toast)
        self.assertEqual(len(db.get_main_channels()), 2, "the first tap only asks")
        toast, _ = await self.tap(f"m:rm:{A}")
        self.assertIn("removed", toast)
        self.assertEqual([c["id"] for c in db.get_main_channels()], [B])
        self.assertEqual(self.rendered()[-1], "p:mch")

    async def test_username_channels_can_be_removed_too(self):
        await db.add_main_channel(C, "Third")
        await self.tap(f"m:rm:{C}")
        toast, _ = await self.tap(f"m:rm:{C}")
        self.assertEqual(db.get_main_channels(), [])

    async def test_a_channel_that_is_gone_goes_back_to_the_list(self):
        toast, _ = await self.tap("m:rm:-123")
        self.assertIn("not in the list", toast)
        self.assertEqual(self.rendered(), ["p:mch"])


class PerAnimeButtons(MainPanelCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.fill(A, B, C)
        self.key = str(SOURCE_ID)

    def ids(self):
        return [c["id"] for c in db.get_anime_main_channels(SOURCE_ID)]

    async def test_switching_channels_off_and_on(self):
        toast, _ = await self.tap(f"m:at:{self.key}:{B}")
        self.assertEqual(self.ids(), [A, C])
        self.assertIn("OFF", toast)
        self.assertEqual(self.rendered()[-1], f"p:amch:{self.key}")
        toast, _ = await self.tap(f"m:at:{self.key}:{C}")
        self.assertEqual(self.ids(), [A])
        toast, _ = await self.tap(f"m:at:{self.key}:{C}")
        self.assertEqual(self.ids(), [A, C])
        self.assertIn("ON", toast)
        await self.tap(f"m:at:{self.key}:{B}")
        self.assertEqual(self.ids(), [A, B, C])
        self.assertIsNone(db.get_anime(SOURCE_ID).get("main_pick"), "all ticked = follows the list again")

    async def test_every_channel_off_means_no_post(self):
        for cid in (A, B, C):
            await self.tap(f"m:at:{self.key}:{cid}")
        self.assertEqual(self.ids(), [])
        self.assertEqual(db.get_anime(SOURCE_ID)["main_pick"], [])
        self.assertIn("no channel", "\n".join((await pc.build_from_cb(f"p:amch:{self.key}"))[1]))

    async def test_all_channels_button(self):
        await db.set_anime_main_pick(SOURCE_ID, [A])
        toast, _ = await self.tap(f"m:all:{self.key}")
        self.assertEqual(self.ids(), [A, B, C])
        self.assertIn("every channel", toast)

    async def test_the_panel_marks_the_chosen_channels(self):
        await db.set_anime_main_pick(SOURCE_ID, [B])
        banner, text, markup = await pc.build_from_cb(f"p:amch:{self.key}")
        labels = {b.callback_data: b.text for row in markup.inline_keyboard for b in row if getattr(b, "callback_data", None)}
        self.assertIn("✅", labels[f"m:at:{self.key}:{B}"])
        self.assertIn("⬜", labels[f"m:at:{self.key}:{A}"])
        self.assertIn("1 of 3", "\n".join(text))

    async def test_a_username_channel_can_be_switched(self):
        await db.remove_main_channel(B)
        await db.add_main_channel(C, "Third")
        await self.tap(f"m:at:{self.key}:{C}")
        self.assertEqual(self.ids(), [A])

    async def test_unknown_anime_or_channel(self):
        toast, _ = await self.tap(f"m:at:999:{A}")
        self.assertEqual((toast, self.rendered()[-1]), ("❌ Anime not found", "p:amlist"))
        toast, _ = await self.tap("m:all:999")
        self.assertEqual(toast, "❌ Anime not found")
        toast, _ = await self.tap(f"m:at:{self.key}:-5")
        self.assertIn("not in the list", toast)
        self.assertIsNone((await self.tap("m:zzz"))[0])


class AddChannels(MainPanelCase):
    async def add(self, raw):
        return await pc.apply_setting({"kind": "mch", "key": "g"}, raw)

    async def test_the_button_asks_for_the_channel(self):
        toast, _ = await self.tap("i:mch:g")
        self.assertEqual((toast, self.begin.await_args.args[2]), ("", "mch"))
        self.assertIn("Example", pc._prompt_for({"kind": "mch", "key": "g"}))

    async def test_a_username(self):
        ok, reply = await self.add("@FlyTon_Anime")
        self.assertTrue(ok)
        self.assertEqual(db.get_main_channels(), [{"id": -1001, "title": "FlyTon Anime"}])
        self.assertIn("FlyTon Anime", reply)
        self.assertIn("added", reply)
        self.assertIn("(1)", reply)

    async def test_the_first_channel_switches_auto_post_on(self):
        db.data["settings"]["auto_post_enabled"] = False
        ok, reply = await self.add("@FlyTon_Anime")
        self.assertTrue(db.get_auto_post())
        self.assertIn("switched", reply)
        db.data["settings"]["auto_post_enabled"] = False
        await self.add("@backup_ch")
        self.assertFalse(db.get_auto_post(), "a second channel does not undo an OFF you chose")

    async def test_several_at_once_in_any_separator(self):
        ok, reply = await self.add("@FlyTon_Anime\n@Backup_Ch, https://t.me/third_channel  -1003")
        self.assertTrue(ok)
        self.assertEqual([c["id"] for c in db.get_main_channels()], [-1001, -1002, -1004, -1003])
        self.assertIn("(4)", reply)

    async def test_links(self):
        await self.add("https://t.me/FlyTon_Anime/55")
        self.assertEqual(self.bot_chats.asked, ["@FlyTon_Anime"])
        self.bot_chats.known[-1005673] = (-1005673, "Private")
        await self.add("https://t.me/c/5673/12")
        self.assertEqual(self.bot_chats.asked[-1], -1005673)
        self.assertEqual(db.get_main_channels()[-1]["id"], -1005673)

    async def test_the_same_channel_twice(self):
        await self.add("@FlyTon_Anime")
        ok, reply = await self.add("@flyton_anime -1001")
        self.assertTrue(ok)
        self.assertEqual(len(db.get_main_channels()), 1)
        self.assertIn("already in the list", reply)

    async def test_one_bad_channel_does_not_stop_the_good_ones(self):
        ok, reply = await self.add("@nobody_here @backup_ch")
        self.assertTrue(ok)
        self.assertEqual([c["id"] for c in db.get_main_channels()], [-1002])
        self.assertIn("❌", reply)
        self.assertIn("CHANNEL_INVALID", reply)

    async def test_only_bad_channels(self):
        ok, reply = await self.add("@nobody_here")
        self.assertFalse(ok)
        self.assertEqual(db.get_main_channels(), [])
        self.assertIn("Admin", reply)

    async def test_nothing_sent(self):
        ok, reply = await self.add("  ,  \n ")
        self.assertFalse(ok)
        self.assertIn("at least one", reply)

    async def test_a_bot_that_is_not_an_admin_gets_a_warning(self):
        self.bot_chats.admin = False
        ok, reply = await self.add("@backup_ch")
        self.assertTrue(ok)
        self.assertIn("not an admin", reply)
        self.assertEqual(len(db.get_main_channels()), 1, "it is still added - the owner may fix the rights later")

    async def test_the_list_is_limited(self):
        for i in range(MAIN_CHANNEL_LIMIT):
            await db.add_main_channel(-5000 - i)
        ok, reply = await self.add("@backup_ch")
        self.assertFalse(ok)
        self.assertIn("full", reply)
        self.assertEqual(len(db.get_main_channels()), MAIN_CHANNEL_LIMIT)

    async def test_an_old_one_channel_database_keeps_its_channel_when_one_is_added(self):
        db.data["settings"]["main_channel_id"] = -100999
        db.data["settings"]["main_channels"] = []
        await self.add("@backup_ch")
        self.assertEqual([c["id"] for c in db.get_main_channels()], [-100999, -1002])


if __name__ == "__main__":
    unittest.main()
