"""
EPISODE FINISH PACK + UPLOAD ORDER   (v7)

  Episode Finish pack   Sent ONCE into an anime's target channel when an episode is complete (the moment the sticker
                        engine decides "send"), always in this order:
                          1) the next-episode text   "Next episode upload on 15 December"
                          2) the divider sticker
                          3) the promo post          (photo + caption + links, copied from the DB channel)
                        Every part has its own ON / OFF switch (Control Center -> Episode Finish).

  Upload Order          The source may post 1080p first, then 720p, 360p, 480p ...  The bot gathers the files of ONE
                        episode for a short while and uploads them low -> high (360p, 480p, 720p, 1080p), so the pack
                        comes right after the highest quality.

This file holds the pure helpers (dates, text, ordering) and the sender.  The panels are in finish_panel.py, the small
hooks are in worker.py (queue loop + sticker engine).
"""
import asyncio
import re
import string
from datetime import datetime, timedelta, timezone

from pyrogram.errors import FloodWait

from config import Config
from database import DEFAULT_NEXT_TEMPLATE, _SafeDict, db

MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


# =============================================================================
# 1. EPISODE KEYS AND QUALITIES
# =============================================================================
def episode_group(ep_key):
    """'<source>_<season>_E<ep>_<quality>' -> '<source>_<season>_E<ep>' (None when the episode number is unknown)."""
    if not ep_key or "_" not in ep_key:
        return None
    group = ep_key.rsplit("_", 1)[0]
    return None if group.endswith("_E00") else group


def episode_of_group(group) -> str:
    """'<source>_<season>_E05' -> '05'."""
    return group.rsplit("_E", 1)[-1] if group and "_E" in group else ""


def quality_of(task: dict) -> str:
    """The quality of a queued task ('720p'); '' when it is not known."""
    ep_key = task.get("ep_key") or ""
    return str((task.get("parsed") or {}).get("quality") or (ep_key.rsplit("_", 1)[-1] if "_" in ep_key else ""))


def quality_height(quality):
    """'720p' -> 720, '4k' -> 2160, anything else (HD, Unknown) -> None."""
    q = str(quality or "").strip().lower()
    match = re.fullmatch(r"(\d{3,4})p", q)
    if match:
        return int(match.group(1))
    return {"4k": 2160, "uhd": 2160, "2k": 1440, "fhd": 1080}.get(q)


def sort_qualities(qualities) -> list:
    """Unique qualities, low -> high; names without a number (HD) go last, 'Unknown' is dropped."""
    unique = []
    for q in qualities:
        if q and str(q).lower() != "unknown" and q not in unique:
            unique.append(q)
    return sorted(unique, key=lambda q: (quality_height(q) is None, quality_height(q) or 0))


# =============================================================================
# 2. UPLOAD ORDER
# =============================================================================
def order_key(quality, mode: str) -> tuple:
    """Sort key of one file. Unknown qualities (HD / Unknown) always come last, whatever the direction."""
    height = quality_height(quality)
    if height is None:
        return (1, 0)
    return (0, -height if mode == "high_to_low" else height)


def pick_next(tasks: list, mode: str) -> dict:
    """The file to upload next among the waiting files of ONE episode (equal quality: the one posted first)."""
    return min(tasks, key=lambda t: order_key(quality_of(t), mode))


def hold_decision(group: str, tasks: list, done, expected: set, waited: float, max_wait: float):
    """
    One look at a waiting episode.  tasks = every file waiting in this anime's queue (queue order), done = qualities of
    this episode that are already uploaded, expected = qualities that make the episode complete ({} = unknown).
    Returns (start_now, why, missing).
    """
    mine = [t for t in tasks if episode_group(t.get("ep_key")) == group]
    have = {quality_of(t).lower() for t in mine} | {str(q).lower() for q in (done or ())}
    missing = sort_qualities(expected - have)
    if len(mine) < len(tasks):
        return True, "the next episode is already waiting", missing
    if expected and not missing:
        return True, "all qualities have arrived", missing
    if waited >= max_wait:
        return True, f"waited {int(max_wait)}s", missing
    return False, "waiting for " + (", ".join(missing) if missing else "more qualities"), missing


# =============================================================================
# 3. THE NEXT-EPISODE TEXT
# =============================================================================
def local_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=db.get_tz_offset())))


def check_template(template: str):
    """(ok, reason). Only plain {variables} are allowed: {date} {weekday} {title} {episode} {next_episode} {days}."""
    try:
        fields = [name for _, name, _, _ in string.Formatter().parse(str(template)) if name is not None]
    except ValueError as e:
        return False, f"broken braces ({e})"
    for name in fields:
        if not re.fullmatch(r"[a-z_]+", name):
            return False, f"'{{{name}}}' is not allowed - use plain names like {{date}}"
    return True, ""


def render_next(template: str, days: int, title: str = "", episode: str = "", now: datetime = None) -> str:
    """'Next episode upload on {date}' -> 'Next episode upload on 15 December' (today in the bot's time zone + N days)."""
    now = now or local_now()
    when = now + timedelta(days=int(days))
    ep = str(episode or "").strip()
    values = _SafeDict(
        date=f"{when.day} {MONTHS[when.month - 1]}", weekday=WEEKDAYS[when.weekday()], title=title or "",
        episode=ep, next_episode=str(int(ep) + 1).zfill(len(ep)) if ep.isdigit() else "", days=int(days),
    )
    template = str(template or DEFAULT_NEXT_TEMPLATE)
    ok, _ = check_template(template)
    if not ok:
        return template.strip()[:4000]          # sent as typed rather than not at all
    return template.format_map(values).strip()[:4000]


# =============================================================================
# 4. THE PACK
# =============================================================================
def pack_has_content(plan: dict, sticker_cfg: dict) -> bool:
    """True when at least one part of the pack would be sent."""
    has_sticker = bool(sticker_cfg.get("msg_id") or sticker_cfg.get("file_id"))
    return bool(plan["next_on"] or (plan["sticker_on"] and has_sticker) or (plan["promo_on"] and plan["promo_msg_id"]))


def pack_line(source_id=None) -> str:
    """'text OFF • sticker ON • promo OFF' (Home, Diagnostics)."""
    plan = db.get_finish(source_id)
    return " • ".join(f"{name} {'ON' if plan[key] else 'OFF'}" for name, key in
                      (("text", "next_on"), ("sticker", "sticker_on"), ("promo", "promo_on")))


def order_line() -> str:
    return {"off": "order OFF", "low_to_high": "low→high", "high_to_low": "high→low"}[db.get_order()["mode"]]


async def _tg(label: str, chat_id: int, func, **kwargs):
    """One Telegram call. A FloodWait is waited out once; any other error is logged and gives None."""
    for attempt in range(2):
        try:
            return await func(chat_id=chat_id, **kwargs)
        except FloodWait as e:
            wait = int(getattr(e, "value", 0) or 0) + 1
            if attempt or wait > 90:
                print(f"[Finish Warning] {label}: Telegram asks to wait {wait}s in {chat_id} - skipped")
                return None
            await asyncio.sleep(wait)
        except Exception as e:
            print(f"[Finish Warning] {label} failed in {chat_id}: {e}")
            return None
    return None


async def send_next_text(worker, chat_id: int, text: str) -> bool:
    msg = await _tg("next-episode text", chat_id, worker.bot_app.send_message, text=text, **worker._plain_text_kwargs())
    return msg is not None


async def send_promo(worker, chat_id: int, msg_id: int) -> bool:
    """Copies the saved promo post from the DB channel into `chat_id` (photo, caption, links and buttons stay as they were)."""
    if not Config.DB_CHANNEL_ID:
        print("[Finish Warning] the promo post is copied from the DB channel - DB_CHANNEL_ID is not set")
        return False
    msg = await _tg("promo post", chat_id, worker.bot_app.copy_message,
                    from_chat_id=Config.DB_CHANNEL_ID, message_id=int(msg_id))
    return msg is not None


async def send_pack(worker, chat_id: int, source_id, sticker_cfg: dict, title: str = "", episode: str = "") -> dict:
    """
    Sends the parts of the pack that are ON, in this order: text -> sticker -> promo.  A part that fails never stops the
    next one.  Returns {"text", "sticker", "promo"}: True = sent, False = failed, None = OFF / nothing saved.
    """
    plan = db.get_finish(source_id)
    out = {"text": None, "sticker": None, "promo": None}
    if plan["next_on"]:
        out["text"] = await send_next_text(
            worker, chat_id, render_next(plan["next_template"], plan["next_days"], title=title, episode=episode))
    if plan["sticker_on"] and (sticker_cfg.get("msg_id") or sticker_cfg.get("file_id")):
        out["sticker"] = await worker._send_sticker_now(chat_id, sticker_cfg, None)
    if plan["promo_on"] and plan["promo_msg_id"]:
        out["promo"] = await send_promo(worker, chat_id, plan["promo_msg_id"])
    shown = ", ".join(f"{part}={'ok' if ok else 'FAILED'}" for part, ok in out.items() if ok is not None)
    print(f"[Finish Pack] {chat_id}: {shown or 'nothing to send'}")
    return out
