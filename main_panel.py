"""
MAIN CHANNELS  -  the panels, buttons and the "add a channel" flow   (v7)

  Main Post panel -> 📢 Main Channels   (/mainchannels)   every channel the episode post goes to: add, remove
  Anime panel     -> 📢 Channels                           one anime posts only in the channels you tick

The sending is in worker.py, the saved list is in database.py. This file only draws the panels and answers the buttons;
it plugs into pro_commands.py through install() so that file stays small:

      p:mch   p:amlist   p:amch:<anime>               panels
      m:rm:<channel>   m:at:<anime>:<channel>   m:all:<anime>      button taps
      i:mch:g                                          "send me the channel(s)" flow
"""
import re

import main_post
import pro_commands as pc
from database import MAIN_CHANNEL_LIMIT, db
from main_post import chan_key
from ui import bq, board, btn, esc, grid, home_row, onoff, short
from worker import worker

PROMPT = ("📢 Send the channel to add: its <b>@username</b>, link or ID.\n"
          "You can send <b>several at once</b>, one per line. The bot must be an <b>Admin</b> there.\n"
          "Example: <code>@FlyTon_Anime</code>")
_SPLIT = re.compile(r"[\s,;]+")


def _label(channel: dict) -> str:
    return main_post.channel_label(channel)


# =============================================================================
# PANELS  ->  (banner, text blocks, keyboard)
# =============================================================================
def p_mch():
    channels = db.get_main_channels()
    win = db.get_post_edit_window_seconds() / 3600.0
    lines = [f"<b>{i}.</b> {esc(short(_label(c), 24))} • <code>{esc(c['id'])}</code>" for i, c in enumerate(channels, 1)]
    text = [
        bq("📢 <b>MAIN CHANNELS</b>\nEvery episode post goes to <b>all</b> of these channels. Inside the edit window the post is "
           "<b>edited</b> in each channel - it is not repeated."),
        bq("\n".join(lines) if lines else "<i>No Main Channel yet.</i> Tap <b>➕ Add Channel</b> and send its @username or ID."),
        bq(f"🚀 <b>Auto-post:</b> {onoff(db.get_auto_post())} • ⏱ <b>Edit window:</b> <code>{win:g}h</code>\n"
           "A channel that fails never stops the others. One anime can post only in some of them: "
           "Anime panel → <b>📢 Channels</b>."),
    ]
    removes = [btn(f"🗑 {short(_label(c), 13)}", f"m:rm:{c['id']}", "red") for c in channels]
    markup = board(
        [btn("➕ Add Channel", "i:mch:g", "green", 1)],
        *grid(removes, 2),
        [btn("🎬 Per-Anime Channels", "p:amlist", "blue", 1)],
        home_row("p:post", "🔙 Main Post"),
    )
    return "post", text, markup


def p_amlist():
    return pc._pick_anime("post", "📢 <b>MAIN CHANNELS - PICK AN ANIME</b>",
                          "Choose in which Main Channels this anime is posted.", "p:amch", "p:mch")


def p_amch(key):
    info = pc._anime_or_none(key)
    if not info:
        return pc._missing("p:amlist", "post")
    channels = db.get_main_channels()
    mine = {chan_key(c["id"]) for c in db.get_anime_main_channels(int(key))}
    default = not isinstance(info.get("main_pick"), list)
    if not channels:
        text = [bq(f"📢 <b>{esc(short(info['title'], 34))}</b>"),
                bq("No Main Channel is set yet. Add one first: <b>Main Post → 📢 Main Channels</b>.")]
        return "post", text, board([btn("📢 Main Channels", "p:mch", "green", 1)], home_row(f"p:anime:{key}", "🔙 Anime"))
    state = "every channel" if default else (f"{len(mine)} of {len(channels)} channels" if mine else "no channel (no Main Channel post)")
    text = [
        bq(f"📢 <b>{esc(short(info['title'], 34))}</b>\nPosts in: <b>{state}</b>"),
        bq("Tap a channel to switch it on or off for this anime. When every channel is ticked the anime simply follows the "
           "list (a channel you add later is included)."),
    ]
    toggles = [btn(("✅ " if chan_key(c["id"]) in mine else "⬜ ") + short(_label(c), 12), f"m:at:{key}:{c['id']}",
                   "green" if chan_key(c["id"]) in mine else "none") for c in channels]
    markup = board(
        *grid(toggles, 2),
        [btn("🌐 All Channels", f"m:all:{key}", "blue", 1)],
        home_row(f"p:anime:{key}", "🔙 Anime"),
    )
    return "post", text, markup


# =============================================================================
# BUTTON TAPS   m:<op>[:args]   ->  toast text ('' = silent, None = not mine)
# =============================================================================
async def route(client, query, parts):
    op = parts[0]
    if op == "rm":
        ref = ":".join(parts[1:])
        channel = next((c for c in db.get_main_channels() if chan_key(c["id"]) == chan_key(ref)), None)
        if channel is None:
            await pc._render(client, query, "p:mch")
            return "❌ That channel is not in the list any more"
        hint = pc._confirm(pc._uid(query), f"mchrm:{chan_key(ref)}")
        if hint:
            return hint
        await db.remove_main_channel(channel["id"])
        await pc._render(client, query, "p:mch")
        return f"🗑 {short(_label(channel), 24)} removed"
    if op in ("at", "all"):
        key = parts[1] if len(parts) > 1 else ""
        if not pc._anime_or_none(key):
            await pc._render(client, query, "p:amlist")
            return "❌ Anime not found"
        if op == "all":
            await db.set_anime_main_pick(int(key), None)
            toast = "🌐 This anime posts in every channel"
        else:
            ref = ":".join(parts[2:])
            channel = next((c for c in db.get_main_channels() if chan_key(c["id"]) == chan_key(ref)), None)
            if channel is None:
                await pc._render(client, query, f"p:amch:{key}")
                return "❌ That channel is not in the list any more"
            chosen = [c["id"] for c in db.get_anime_main_channels(int(key))]
            was_on = any(chan_key(c) == chan_key(channel["id"]) for c in chosen)
            chosen = [c for c in chosen if chan_key(c) != chan_key(channel["id"])] if was_on else chosen + [channel["id"]]
            await db.set_anime_main_pick(int(key), chosen)
            toast = f"{'⬜' if was_on else '✅'} {short(_label(channel), 22)}: {'OFF' if was_on else 'ON'} for this anime"
        await pc._render(client, query, f"p:amch:{key}")
        return toast
    return None


# =============================================================================
# "ADD A CHANNEL"  (the text the owner sends after tapping ➕ Add Channel)
# =============================================================================
async def _resolve(token: str):
    """@name, t.me/name, t.me/c/<id>/<post> or -100... -> (chat id, title). Raises when the bot cannot see the channel."""
    clean = token.strip()
    match = re.search(r"t\.me/c/(\d+)", clean)
    if match:
        clean = "-100" + match.group(1)
    elif "t.me/" in clean and "+" not in clean and "joinchat" not in clean:
        slug = clean.split("t.me/")[-1].split("/")[0].split("?")[0]
        if slug:
            clean = "@" + slug
    chat = await worker.bot_app.get_chat(int(clean) if clean.lstrip("-").isdigit() else clean)
    return chat.id, str(getattr(chat, "title", "") or "")


async def _not_admin(chat_id) -> bool:
    """True only when Telegram says the bot is in the channel but cannot post there (never blocks on an error)."""
    try:
        member = await worker.bot_app.get_chat_member(chat_id, "me")
    except Exception:
        return False
    status = str(getattr(member, "status", "")).upper()
    return "ADMIN" not in status and "OWNER" not in status and "CREATOR" not in status


async def apply(p, raw):
    """The value of the 'mch' prompt: one or more channels. Returns (ok, html message)."""
    tokens = [t for t in _SPLIT.split(raw or "") if t]
    if not tokens:
        return False, "⚠️ Send at least one channel: <code>@FlyTon_Anime</code>"
    first = not db.get_main_channels()
    lines, saved = [], 0
    for token in tokens[:MAIN_CHANNEL_LIMIT]:
        try:
            chat_id, title = await _resolve(token)
        except Exception as e:
            lines.append(f"❌ <code>{esc(short(token, 30))}</code> - {esc(short(e, 70))}")
            continue
        result = await db.add_main_channel(chat_id, title)
        name = esc(short(title or token, 28))
        if result == "full":
            lines.append(f"⚠️ <b>{name}</b> - the list is full ({MAIN_CHANNEL_LIMIT} channels)")
            break
        saved += 1
        warn = " - ⚠️ the bot is <b>not an admin</b> there" if await _not_admin(chat_id) else ""
        lines.append(f"{'➕' if result == 'added' else '♻️'} <b>{name}</b> - {'added' if result == 'added' else 'already in the list'}{warn}")
    if not saved:
        return False, ("❌ <b>No channel was added.</b>\n" + "\n".join(lines) +
                       "\nMake sure the bot is an <b>Admin</b> in the channel, then send it again.")
    if first and not db.get_auto_post():
        await db.set_auto_post(True)
        lines.append("🚀 Auto-post switched <b>ON</b>")
    return True, f"✅ <b>Main Channels ({len(db.get_main_channels())})</b>\n" + "\n".join(lines)


def install(bot_app, owner_filter):
    """Plugs the panels, the m: buttons and the input flow into pro_commands (called once from register_pro_handlers)."""
    pc.PANELS.update(mch=p_mch, amlist=p_amlist, amch=p_amch)
    pc.PANEL_BANNER.update(mch="post", amlist="post", amch="post")
    pc.PROMPTS["mch"] = PROMPT
    pc.ROUTES["m"] = route
    pc.APPLIERS["mch"] = apply
