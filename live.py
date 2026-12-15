"""
LIVE CARD  -  the real progress card of one episode   (v8)

    ⬇️ Downloading

    Title: The Ramparts of Ice
    Season: 02
    Episode: 08
    Quality: 480P

    ▓▓▓░░░░░░░░░░░░ 20.0%

    Status: Downloading... 14 MB / 74 MB • 8.6 MB/s • ETA 6s

It is shown in the Target Channel (Settings -> Upload -> Channel Card) and in the bot chat / log channel
(Settings -> Upload -> Bot Card), edited live, and removed when the episode is finished.

WHERE THE NUMBERS COME FROM  -  nothing is invented
  The rename bots and the leech bots do the real downloading and uploading, and they report it in their own messages
  ("Downloading ... 40%", "14 MB of 74 MB", "8.6 MB/s", "ETA 0:06").  parse_progress() reads those messages.
  What a bot does not say is calculated from what it did say (percent x the real file size = size done, two readings =
  speed, speed + what is left = ETA) or it is left out.  With no numbers at all the card shows the stage and the time
  that has really passed - never a made-up percentage.
  The last step (copying the finished file into the channel) is done by Telegram itself in about a second and has no
  byte counter, so the card says "Posting to the channel...".

This file has no dependency on worker.py. worker.py creates the card, tells it the stage and hands it the bots' messages.
"""
import asyncio
import contextvars
import html
import re
import time
from collections import deque

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified

from rename_flow import is_progress_text

BAR_CELLS = 15
BAR_FULL, BAR_EMPTY = "▓", "░"

# stage -> (icon, title, what the status line says)
STAGES = {
    "queued": ("⏳", "Preparing", "Preparing"),
    "leech": ("🧲", "Leeching", "Leeching"),
    "rename": ("✏️", "Renaming", "Renaming"),
    "download": ("⬇️", "Downloading", "Downloading"),
    "upload": ("⬆️", "Uploading", "Uploading"),
    "post": ("⬆️", "Uploading", "Posting to the channel"),
}

CURRENT = contextvars.ContextVar("live_card", default=None)       # the card of the episode this task is working on
LAST = {"text": "", "info": None, "at": 0.0}                       # the last progress text a bot sent (shown in /diag)


# =============================================================================
# 1. READING THE BOTS' PROGRESS MESSAGES
# =============================================================================
_UNITS = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024 ** 2, "mib": 1024 ** 2, "gb": 1024 ** 3, "gib": 1024 ** 3,
          "tb": 1024 ** 4, "tib": 1024 ** 4}
_N = r"(\d+(?:[.,]\d+)?)"
_UNIT = r"tib|gib|mib|kib|tb|gb|mb|kb|b"
_U = rf"({_UNIT})\b"
_TAGS = re.compile(r"<[^>]+>")
_PERCENT = re.compile(_N + r"\s*%")
_PCT_LABEL = re.compile(r"\b(?:progress|percent(?:age)?|completed)\b\W{0,8}" + _N + r"\s*%", re.I)
_PCT_SKIP = re.compile(r"(?:cpu|ram|mem(?:ory)?|disk|swap|load|battery|free|used|uptime)\W{0,6}$", re.I)   # "CPU: 12%" is not progress
_PCT_OF = re.compile(_N + r"\s*%\s*(?:of|/)\s*" + _N + r"\s*" + _U, re.I)                                    # "40% of 1.2 GB"
_SPEED = re.compile(_N + r"\s*" + _U + r"\s*(?:/|per\s|p)\s*s(?:ec(?:ond)?s?)?\b", re.I)
_PAIR = re.compile(_N + rf"\s*(?:({_UNIT})\b)?\s*(?:/|\||\bof\b|\bout of\b)\s*" + _N + r"\s*" + _U, re.I)
_DONE = re.compile(r"\b(?:done|downloaded|uploaded|completed|processed|current)\b\W{0,8}" + _N + r"\s*" + _U, re.I)
_TOTAL = re.compile(r"\b(?:total|size)\b\W{0,8}" + _N + r"\s*" + _U, re.I)
_ETA = re.compile(r"\b(?:eta|time left|remaining|left)\b\W{0,8}"
                  r"(\d+(?::\d{2}){1,2}|(?:\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b\s*){1,4})", re.I)
_ETA_AFTER = re.compile(r"(\d+(?::\d{2}){1,2}|(?:\d+\s*(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b\s*){1,4})\s*(?:left|remaining)\b", re.I)
_PHASES = (("download", "download"), ("upload", "upload"), ("encod", "work"), ("convert", "work"),
           ("process", "work"), ("renam", "work"), ("extract", "work"))


def _number(text) -> float:
    return float(str(text).replace(",", "."))


def _bytes(value, unit) -> int:
    return int(_number(value) * _UNITS[str(unit).lower()])


def _clean(text) -> str:
    """Tags, markdown marks and odd spaces removed - what a person reads."""
    text = _TAGS.sub("", html.unescape(str(text or "")))
    text = text.replace(" ", " ").replace("`", "").replace("*", "").replace("_", " ")
    return text


def parse_duration(text):
    """'6s' | '1m 6s' | '1h 5m' | '0:06' | '01:05:09' | '2 minutes' -> seconds (None when it is not a time)."""
    s = str(text or "").strip().lower()
    clock = re.match(r"^(\d+):(\d{2})(?::(\d{2}))?\b", s)
    if clock:
        a, b, c = int(clock.group(1)), int(clock.group(2)), clock.group(3)
        return a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*(d|h|m|s)[a-z]*", s)
    if not parts:
        return None
    mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return int(sum(float(v) * mult[u] for v, u in parts))


def parse_progress(text):
    """
    One message of a rename / leech bot -> {"phase", "percent", "done", "total", "speed", "eta"}, or None when the message is
    not a progress post.  phase: "download" | "upload" | "work" (processing, renaming, encoding ...) | None.  Sizes and speed are
    in bytes, speed in bytes per second, eta in seconds; whatever the bot did not say is None.
    """
    plain = _clean(text)
    low = plain.lower()
    hits = sorted((low.find(word), phase) for word, phase in _PHASES if word in low)
    phase = hits[0][1] if hits else None

    percent = None
    labeled = _PCT_LABEL.search(plain)                                           # "Progress: 62.5%" is the one that counts
    others = [m for m in _PERCENT.finditer(plain) if not _PCT_SKIP.search(plain[max(0, m.start() - 14):m.start()])]
    for match in ([labeled] if labeled else []) + others:
        value = _number(match.group(1))
        if 0 <= value <= 100:
            percent = value
            break

    speed = None
    speed_match = _SPEED.search(plain)
    body = plain
    if speed_match:
        speed = _bytes(speed_match.group(1), speed_match.group(2))
        body = plain[:speed_match.start()] + " " + plain[speed_match.end():]      # "8.6 MB/s" is not a size

    done = total = None
    pair = _PAIR.search(body)
    if pair:
        unit_total = pair.group(4)
        unit_done = pair.group(2) or unit_total
        done, total = _bytes(pair.group(1), unit_done), _bytes(pair.group(3), unit_total)
    else:
        m_done, m_total = _DONE.search(body), _TOTAL.search(body)
        done = _bytes(m_done.group(1), m_done.group(2)) if m_done else None
        total = _bytes(m_total.group(1), m_total.group(2)) if m_total else None
        if total is None:
            of_size = _PCT_OF.search(body)                                         # "40% of 1.2 GB": the size done follows from it
            total = _bytes(of_size.group(2), of_size.group(3)) if of_size else None
    if done is not None and total is not None and done > total * 1.02:
        done = total = None                                                        # does not add up: trust neither

    eta = None
    eta_match = _ETA.search(plain) or _ETA_AFTER.search(plain)
    if eta_match:
        eta = parse_duration(eta_match.group(1))

    if phase is None and percent is None and done is None:
        return None
    return {"phase": phase, "percent": percent, "done": done, "total": total, "speed": speed, "eta": eta}


# =============================================================================
# 2. HOW NUMBERS LOOK
# =============================================================================
def fmt_size(n) -> str:
    """74 MB | 8.6 MB | 1.43 GB | 512 KB  (one decimal below 10, none from 10 on)."""
    n = float(n or 0)
    for unit, scale in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n >= scale:
            value = n / scale
            if unit == "GB":
                return f"{value:.2f} GB" if value < 10 else f"{value:.1f} GB"
            return f"{value:.1f} {unit}" if value < 10 else f"{value:.0f} {unit}"
    return f"{int(n)} B"


def fmt_eta(seconds) -> str:
    """6s | 1m 6s | 1h 5m"""
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s" if s % 60 else f"{s // 60}m"
    return f"{s // 3600}h {(s % 3600) // 60}m"


def fmt_elapsed(seconds) -> str:
    """0:42 | 12:05 | 1:02:09"""
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


def bar(percent, cells: int = BAR_CELLS) -> str:
    """▓▓▓░░░░░░░░░░░░  - cells are filled from the real percentage, rounded DOWN (a bar is never ahead of the truth)."""
    filled = int(max(0.0, min(100.0, float(percent))) * cells / 100.0 + 1e-9)
    return BAR_FULL * filled + BAR_EMPTY * (cells - filled)


def season_text(season) -> str:
    """S02 -> 02"""
    m = re.fullmatch(r"\s*[sS]?(\d+)\s*", str(season or ""))
    return f"{int(m.group(1)):02d}" if m else (str(season or "").strip() or "-")


# =============================================================================
# 3. THE CARD  (the numbers; no Telegram in here)
# =============================================================================
class Card:
    def __init__(self, title, season, episode, quality, total=None, clock=time.monotonic):
        self.title = str(title or "-")
        self.season = season_text(season)
        self.episode = str(episode or "-")
        q = str(quality or "").strip()
        self.quality = q.upper() if q and q.lower() != "unknown" else "-"
        self.total_hint = int(total) if total else None       # the real size of the file we hand to the bots
        self.clock = clock
        self.started = clock()
        self.stage = "queued"
        self.note = ""
        self._reset(self.started)

    def _reset(self, now):
        self.stage_started = now
        self.percent = self.done = self.total = self.speed = self.eta = None
        self._samples = deque(maxlen=12)

    # ---- stage
    def set_stage(self, stage, note=""):
        if stage not in STAGES:
            return
        if stage != self.stage:
            self.stage = stage
            self._reset(self.clock())
        self.note = note

    # ---- what a bot said
    def feed(self, text) -> bool:
        """Takes one bot message; True when the card changed. A message that is no progress post changes nothing."""
        info = parse_progress(text)
        if info is None:
            return False
        now = self.clock()
        phase = info["phase"]
        if phase in ("download", "upload") and phase != self.stage:
            self.stage = phase
            self._reset(now)
        elif phase == "work" and self.stage in ("download", "upload", "queued"):
            self.stage = "rename"
            self._reset(now)
        self.note = ""

        total = info["total"] or self.total_hint
        percent, done = info["percent"], info["done"]
        if percent is None and done is not None and total:
            percent = min(100.0, done * 100.0 / total)
        if done is None and percent is not None and total:
            done = int(total * percent / 100.0)
        if percent is None and done is None:
            return True                                       # only the stage was announced ("Processing ...")
        self.percent, self.done, self.total = percent, done, total or None

        speed, eta = info["speed"], info["eta"]
        if speed is None and done is not None:
            self._samples.append((now, done))
            while len(self._samples) > 1 and now - self._samples[0][0] > 15:
                self._samples.popleft()
            t0, d0 = self._samples[0]
            if now - t0 >= 1.5 and done > d0:
                speed = (done - d0) / (now - t0)
        elif speed is not None:
            self._samples.clear()
        self.speed = speed
        if eta is None and speed and total and done is not None and total > done:
            eta = (total - done) / speed
        self.eta = eta
        return True

    # ---- the text
    def status(self) -> str:
        verb = STAGES[self.stage][2]
        parts = []
        if self.done is not None and self.total:
            parts.append(f"{fmt_size(self.done)} / {fmt_size(self.total)}")
        elif self.done is not None:
            parts.append(fmt_size(self.done))
        if self.speed:
            parts.append(f"{fmt_size(self.speed)}/s")
        if self.eta is not None:
            parts.append(f"ETA {fmt_eta(self.eta)}")
        if not parts and (self.stage == "post" or self.percent is not None):
            return f"{verb}..."                                # the bar already shows the percentage
        if not parts:                                          # no number from anybody: say only what is true
            waited = fmt_elapsed(self.clock() - self.stage_started)
            return f"{verb}... {self.note or 'waiting for the bot'} • {waited}"
        return f"{verb}... " + " • ".join(parts)

    def render(self) -> str:
        icon, title, _ = STAGES[self.stage]
        lines = [f"<b>{icon} {title}</b>", "",
                 f"<b>Title:</b> {html.escape(self.title)}",
                 f"<b>Season:</b> {html.escape(self.season)}",
                 f"<b>Episode:</b> {html.escape(self.episode)}",
                 f"<b>Quality:</b> {html.escape(self.quality)}", ""]
        if self.percent is not None:
            lines += [f"{bar(self.percent)} {self.percent:.1f}%", ""]
        lines.append(f"<b>Status:</b> {html.escape(self.status())}")
        return "\n".join(lines)


# =============================================================================
# 4. THE MESSAGES  (Telegram: send once, edit when something changed, delete at the end)
# =============================================================================
class LiveCard:
    """
    One Card shown in one or more chats.  Edits never block the caller: touch() only marks the card as changed, a small
    background task edits (at most one edit per `gap` seconds), and every Telegram error is swallowed - a card problem
    must never stop an upload.  A chat that keeps failing is dropped; a FloodWait longer than 8 s skips that edit.
    """

    def __init__(self, bot, chats, card, gap: float = 3.5, tick: float = 5.0):
        self.bot, self.card, self.gap, self.tick = bot, card, gap, tick
        self.chats = list(dict.fromkeys(chats))
        self.messages = {}                    # chat id -> message id
        self.hid = None                       # id the worker uses to remove it on shutdown
        self._failures = {}
        self._dirty = False
        self._closed = False
        self._last = 0.0
        self._last_text = ""
        self._flusher = None
        self._ticker = None

    # ---- Telegram
    @staticmethod
    def _quiet(func) -> dict:
        """kwargs that switch the link preview off - under the name the installed library uses (see ui.nopreview)."""
        try:
            from ui import nopreview
            return nopreview(func)
        except Exception:
            return {}

    async def _send(self, chat_id):
        from fancy import plain               # the card must look exactly the same everywhere (no small caps in the bot chat)
        try:
            try:
                await self.bot.get_chat(chat_id)
            except Exception:
                pass
            with plain():
                msg = await self.bot.send_message(chat_id=chat_id, text=self._last_text, parse_mode=ParseMode.HTML,
                                                  **self._quiet(self.bot.send_message))
            self.messages[chat_id] = msg.id
        except Exception as e:
            print(f"[Live Card Info] Could not post the card in {chat_id}: {e}")

    async def _edit(self, chat_id, text):
        from fancy import plain
        message_id = self.messages.get(chat_id)
        if message_id is None:
            return
        try:
            with plain():
                await self.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode=ParseMode.HTML,
                                                 **self._quiet(self.bot.edit_message_text))
            self._failures[chat_id] = 0
        except MessageNotModified:
            pass
        except FloodWait as e:
            if e.value <= 8:
                await asyncio.sleep(e.value)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._failures[chat_id] = self._failures.get(chat_id, 0) + 1
            if self._failures[chat_id] >= 3:                       # deleted by hand, bot removed ... stop trying
                self.messages.pop(chat_id, None)
                print(f"[Live Card Info] Card in {chat_id} dropped: {e}")

    # ---- life
    async def start(self):
        self._last_text = self.card.render()
        await asyncio.gather(*(self._send(chat) for chat in self.chats))
        self._last = time.monotonic()
        if self.messages:
            self._ticker = asyncio.create_task(self._tick())
        return bool(self.messages)

    def touch(self):
        """Something changed: edit soon (never blocks)."""
        if self._closed or not self.messages:
            return
        self._dirty = True
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.create_task(self._flush())

    async def _flush(self):
        while self._dirty and not self._closed:
            wait = self.gap - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._dirty = False
            text = self.card.render()
            if text != self._last_text:
                self._last_text = text
                await asyncio.gather(*(self._edit(chat, text) for chat in list(self.messages)))
            self._last = time.monotonic()

    async def _tick(self):
        """The elapsed time moves on even when the bots say nothing."""
        while not self._closed:
            await asyncio.sleep(self.tick)
            self.touch()

    async def close(self):
        """Stops editing and deletes the card everywhere."""
        self._closed = True
        for task in (self._flusher, self._ticker):
            if task is not None and not task.done():
                task.cancel()
        for chat_id, message_id in list(self.messages.items()):
            try:
                await self.bot.delete_messages(chat_id, message_id)
            except Exception as e:
                print(f"[Live Card Delete Info] {chat_id}: {e}")
        self.messages.clear()


# =============================================================================
# 5. THE WORKER'S SHORTCUTS  (all safe: a card problem never reaches the upload)
# =============================================================================
def current():
    return CURRENT.get()


def stage(name, note=""):
    """The pipeline reached a new step: 'leech' | 'rename' | 'post'."""
    live = CURRENT.get()
    if live is not None:
        try:
            live.card.set_stage(name, note)
            live.touch()
        except Exception as e:
            print(f"[Live Card Info] stage: {e}")


def note(text):
    live = CURRENT.get()
    if live is not None:
        try:
            live.card.note = text
            live.touch()
        except Exception as e:
            print(f"[Live Card Info] note: {e}")


def size_hint(size):
    """The real size of the file that is now handed to a bot (a bot's percentage x this = the size done)."""
    live = CURRENT.get()
    if live is not None and size:
        try:
            live.card.total_hint = int(size)
        except Exception as e:
            print(f"[Live Card Info] size: {e}")


def sample_text() -> str:
    """The 'Card Preview' button: the card of the screenshot with SAMPLE numbers, clearly marked as a preview."""
    card = Card("Your Anime Title", "S01", "05", "480p", total=74 * 1024 ** 2)
    card.feed("Downloading...\n20.0%\n14 MB / 74 MB • 8.6 MB/s • ETA 6s")
    return card.render() + "\n\n<i>🧪 Preview with sample numbers. A real card shows only what the rename / leech bot reports.</i>"


def last_seen() -> str:
    """For /diag: the last progress post a bot sent and how it was read ('nothing yet' when no bot has sent one)."""
    if not LAST["info"]:
        return "no progress post of a rename / leech bot seen yet"
    info = LAST["info"]
    parts = [info["phase"] or "status"]
    if info["percent"] is not None:
        parts.append(f"{info['percent']:.1f}%")
    if info["done"] is not None:
        parts.append(f"{fmt_size(info['done'])}" + (f" / {fmt_size(info['total'])}" if info["total"] else ""))
    if info["speed"]:
        parts.append(f"{fmt_size(info['speed'])}/s")
    if info["eta"] is not None:
        parts.append(f"ETA {fmt_eta(info['eta'])}")
    ago = fmt_elapsed(time.time() - LAST["at"])
    return f"read {' • '.join(parts)} ({ago} ago) from: {LAST['text'][:70]}"


def feed_message(live, message, text=None):
    """A message of a rename / leech bot: its progress numbers go to the card (cards with buttons and files are not progress)."""
    try:
        body = text if text is not None else (getattr(message, "text", None) or getattr(message, "caption", None) or "")
        if getattr(message, "video", None) or getattr(message, "document", None):
            return
        info = parse_progress(body)
        if info is None or not (is_progress_text(body) or info["percent"] is not None):
            return                                                # "Send the new name for upload" is a question, not progress
        if getattr(message, "reply_markup", None) and info["percent"] is None:
            return                                                # a button card ("Upload as: Document / Video"), not progress
        LAST.update(text=" ".join(str(body).split())[:200], info=info, at=time.time())
        if live is not None and live.card.feed(body):
            live.touch()
    except Exception as e:
        print(f"[Live Card Info] feed: {e}")
