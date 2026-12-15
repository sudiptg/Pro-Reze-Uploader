"""
EPISODE FINISH + UPLOAD ORDER  -  the panels, buttons and input flows   (v7)

  Control Center -> 🏁 Episode Finish   (/finish)   what is posted when an episode is complete: text -> sticker -> promo
  Control Center -> ⏱ Upload Order      (/order)    360p -> 480p -> 720p -> 1080p instead of the order the source posted
  Anime panel    -> 🏁 Finish Pack                  the same, for ONE anime channel

The logic lives in finish.py (pure helpers + sender) and worker.py (queue loop + sticker engine).  This file only draws
the panels and answers the buttons; it plugs into pro_commands.py through install() so that file stays small:

      p:finish  p:aflist  p:afin:<anime>  p:order        panels
      f:<op>[:args]                                      button taps (toggle, steppers, choices, test)
      i:ntext:<g|anime>   i:promo:<g|anime>              "send me the value" flows
"""
import time

from pyrogram import filters

import finish
import pro_commands as pc
import ui
from config import Config
from database import DEFAULT_NEXT_TEMPLATE, db
from ui import bq, board, btn, esc, home_row, onoff, radio_btn, short, toggle_btn
from worker import worker

PROMPTS = {
    "ntext": ("📝 Send the <b>next-episode text</b>.\n"
              "Variables: <code>{date}</code> (15 December) <code>{weekday}</code> <code>{title}</code> "
              "<code>{episode}</code> <code>{next_episode}</code>\n"
              "Example: <code>Next episode upload on {date}</code>\nSend <code>-</code> for the default."),
    "promo": ("📣 Send the <b>promo post</b> now - a photo with its caption and links, exactly as it should appear in your "
              "channels (or forward it here).\nSend <code>-</code> to remove the saved promo post."),
}
ORDER_SHORT = {"off": "OFF", "low_to_high": "LOW → HIGH", "high_to_low": "HIGH → LOW"}
ORDER_TEXT = {
    "off": "OFF - the order the source posted them",
    "low_to_high": "LOW → HIGH (360p, 480p, 720p, 1080p)",
    "high_to_low": "HIGH → LOW (1080p first)",
}


def _wait_text(seconds: int) -> str:
    return "no wait" if seconds <= 0 else (f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds}s")


def _sticker_set(st: dict) -> bool:
    return bool(st.get("msg_id") or st.get("file_id"))


# =============================================================================
# PANELS  ->  (banner, text blocks, keyboard)
# =============================================================================
def p_finish():
    plan = db.get_finish()
    st = db.get_sticker()
    sample = finish.render_next(plan["next_template"], plan["next_days"], title="Solo Leveling", episode="05")
    text = [bq("🏁 <b>EPISODE FINISH PACK</b>\nWhen an episode is complete the bot posts, in this order:")]
    if st["mode"] == "off":
        text.append(bq("⚠️ <b>Nothing is sent:</b> the trigger is OFF. Open Sticker Center → choose <b>Each Episode</b>."))
    text += [
        bq(f"╭ 1️⃣ 📝 <b>Next-episode text:</b> {onoff(plan['next_on'])}\n"
           f"│     <code>{esc(short(sample, 40))}</code>\n"
           f"├ 2️⃣ ✨ <b>Sticker:</b> {onoff(plan['sticker_on'])} • <code>{'set ✅' if _sticker_set(st) else 'not set ❌'}</code>\n"
           f"├ 3️⃣ 📣 <b>Promo post:</b> {onoff(plan['promo_on'])} • <code>{'saved ✅' if plan['promo_msg_id'] else 'not saved ❌'}</code>\n"
           f"╰ 📌 <b>When:</b> <code>{esc(pc._mode_text(st))}</code>"),
        bq(f"📅 <b>Date:</b> upload day + <code>{plan['next_days']}</code> days • each anime can have its own text, days or promo."),
    ]
    markup = board(
        [toggle_btn("📝 Text", plan["next_on"], "f:tg:next"), toggle_btn("✨ Sticker", plan["sticker_on"], "f:tg:sticker")],
        [toggle_btn("📣 Promo", plan["promo_on"], "f:tg:promo"), btn("📣 Set Promo Post", "i:promo:g", "red")],
        [btn("➖", "f:days:-1", "red", 3), btn(f"📅 +{plan['next_days']} days", "x:noop", "none", 3), btn("➕", "f:days:1", "green", 3)],
        [btn("✏️ Edit Text", "i:ntext:g", "blue"), btn("♻️ Default Text", "f:rst:g", "none")],
        [btn("🧪 Test Send", "f:test", "green"), btn("🎬 Per-Anime", "p:aflist", "blue")],
        [btn("⏱ Upload Order", "p:order", "red"), btn("✨ Sticker Center", "p:sticker", "blue")],
        home_row(),
    )
    return "sticker", text, markup


def p_aflist():
    return pc._pick_anime("sticker", "🏁 <b>EPISODE FINISH - PICK AN ANIME</b>",
                          "Give it its own next-episode text, days or promo post.", "p:afin", "p:finish")


def p_afin(key):
    info = pc._anime_or_none(key)
    if not info:
        return pc._missing("p:aflist", "sticker")
    plan = db.get_finish(int(key))
    nm, pm = info.get("finish_next_mode") or "", info.get("finish_promo_mode") or ""
    sample = finish.render_next(plan["next_template"], plan["next_days"], title=info.get("title", ""), episode="05")
    scope = {"global": "global rule", "anime": "own rule", "off": "OFF for this anime"}
    text = [
        bq(f"🏁 <b>{esc(short(info['title'], 34))}</b>"),
        bq(f"╭ 📝 <b>Text:</b> {onoff(plan['next_on'])} • <code>{scope[plan['next_scope']]}</code>\n"
           f"│     <code>{esc(short(sample, 40))}</code>\n"
           f"├ 📣 <b>Promo post:</b> {onoff(plan['promo_on'])} • <code>{scope[plan['promo_scope']]}</code>\n"
           f"╰ ✨ <b>Sticker:</b> <code>{esc(pc.sticker_line(int(key)))}</code>"),
        bq("Choose <b>Own</b> to give this anime its own text / days / promo post, or <b>Off</b> (for example before a finale)."),
    ]
    rows = [[btn("📝 Next-episode text", "x:noop", "blue", 1)],
            [radio_btn("🌐 Global", nm == "", f"f:nm:{key}:global", 3),
             radio_btn("👤 Own", nm == "on", f"f:nm:{key}:on", 3), radio_btn("🚫 Off", nm == "off", f"f:nm:{key}:off", 3)]]
    if nm == "on":
        own_days = int(info.get("finish_next_days") or 0)
        rows.append([btn("➖", f"f:nd:{key}:-1", "red", 3),
                     btn(f"📅 +{plan['next_days']} days" + ("" if own_days else " (global)"), "x:noop", "none", 3),
                     btn("➕", f"f:nd:{key}:1", "green", 3)])
        rows.append([btn("✏️ Own Text", f"i:ntext:{key}", "blue"), btn("♻️ Use Global", f"f:rst:{key}", "none")])
    rows.append([btn("📣 Promo post", "x:noop", "blue", 1)])
    rows.append([radio_btn("🌐 Global", pm == "", f"f:pm:{key}:global", 3),
                 radio_btn("👤 Own", pm == "own", f"f:pm:{key}:own", 3), radio_btn("🚫 Off", pm == "off", f"f:pm:{key}:off", 3)])
    if pm == "own":
        rows.append([btn("📣 Set Own Promo Post", f"i:promo:{key}", "red", 1)])
    rows.append([btn("🧪 Test Send", f"f:test:{key}", "green"), btn("✨ Sticker", f"p:ast:{key}", "blue")])
    rows.append(home_row(f"p:anime:{key}", "🔙 Anime"))
    return "sticker", text, board(*rows)


def p_order():
    order = db.get_order()
    quals = db.get_qualities()
    all_q = (not quals) or "ALL" in [q.upper() for q in quals]
    st = db.get_sticker()
    expected = sorted(worker._sticker_expected_set(None, st), key=lambda q: finish.quality_height(q) or 99999)
    text = [
        bq("⏱ <b>UPLOAD ORDER</b>\nThe source may post 1080p first, then 720p, 360p, 480p. The bot waits a little, gathers them "
           "and uploads in your order - the pack (text, sticker, promo) comes after the last one."),
        bq(f"╭ 📶 <b>Order:</b> <code>{esc(ORDER_TEXT[order['mode']])}</code>\n"
           f"├ ⏳ <b>Longest wait for the other qualities:</b> <code>{_wait_text(order['wait'])}</code>\n"
           f"├ 🎞 <b>Qualities uploaded:</b> <code>{'ALL' if all_q else esc(', '.join(quals))}</code>\n"
           f"╰ 🎯 <b>Complete set:</b> <code>{esc(', '.join(expected)) if expected else 'not set'}</code>"),
        bq("💡 <b>360p or 480p first?</b> Tap the qualities you want - a quality that is not selected is skipped.\n"
           "Set the <b>Complete set</b> too: the bot then starts the moment everything has arrived and never waits for nothing."),
    ]
    cur = [x.lower() for x in st["expected"]]
    markup = board(
        [radio_btn("🚫 Off", order["mode"] == "off", "f:om:off", 3),
         radio_btn("⬆️ Low→High", order["mode"] == "low_to_high", "f:om:low_to_high", 3),
         radio_btn("⬇️ High→Low", order["mode"] == "high_to_low", "f:om:high_to_low", 3)],
        [btn("➖1 min", "f:ow:-60", "red", 3), btn(f"⏳ {_wait_text(order['wait'])}", "x:noop", "none", 3), btn("➕1 min", "f:ow:60", "green", 3)],
        [btn("🎞 Qualities to upload", "x:noop", "blue", 1)],
        [radio_btn(q, (not all_q) and q.lower() in [x.lower() for x in quals], f"c:gq:{q}", 4) for q in pc.QUALITY_CHIPS],
        [radio_btn("🌐 Upload All Qualities", all_q, "c:gq:ALL", 1)],
        [btn("🎯 Complete set of an episode", "x:noop", "blue", 1)],
        *pc._expected_rows(cur),
        [btn("🏁 Finish Pack", "p:finish", "green"), btn("✨ Sticker Center", "p:sticker", "blue")],
        home_row(),
    )
    return "sticker", text, markup


# =============================================================================
# BUTTON TAPS   f:<op>[:args]   ->  toast text ('' = silent, None = not mine)
# =============================================================================
async def route(client, query, parts):
    op = parts[0]
    toast = ""
    back = "p:finish"
    if op == "tg":
        name = parts[1]
        field = {"next": "next_on", "sticker": "sticker_on", "promo": "promo_on"}.get(name)
        if field is None:
            return None
        plan = db.get_finish()
        await db.set_finish(**{field: not plan[field]})
        now = not plan[field]
        label = {"next": "📝 Next-episode text", "sticker": "✨ Sticker", "promo": "📣 Promo post"}[name]
        toast = f"{label}: {'ON' if now else 'OFF'}"
        if name == "promo" and now and not plan["promo_msg_id"]:
            toast += " - but no promo post is saved yet (tap Set Promo Post)"
    elif op == "days":
        await db.set_finish(next_days=db.get_finish()["next_days"] + int(parts[1]))
        toast = f"📅 Next episode = upload day + {db.get_finish()['next_days']} days"
    elif op == "rst":
        key = parts[1]
        if key == "g":
            await db.set_finish(next_template=DEFAULT_NEXT_TEMPLATE)
            toast = "♻️ Text back to default"
        else:
            if not pc._anime_or_none(key):
                await pc._render(client, query, "p:aflist")
                return "❌ Anime not found"
            await db.set_anime_field(int(key), "finish_next_text", "")
            await db.set_anime_field(int(key), "finish_next_days", 0)
            toast = "♻️ This anime uses the global text and days again"
            back = f"p:afin:{key}"
    elif op in ("nm", "nd", "pm"):
        key = parts[1]
        info = pc._anime_or_none(key)
        if not info:
            await pc._render(client, query, "p:aflist")
            return "❌ Anime not found"
        back = f"p:afin:{key}"
        if op == "nm":
            mode = {"global": "", "on": "on", "off": "off"}.get(parts[2])
            if mode is None:
                return None
            await db.set_anime_field(int(key), "finish_next_mode", mode)
            toast = {"": "📝 Text: global rule", "on": "📝 Text: own rule", "off": "📝 Text: OFF for this anime"}[mode]
        elif op == "nd":
            cur = int(info.get("finish_next_days") or 0) or db.get_finish(int(key))["next_days"]
            new = max(1, min(60, cur + int(parts[2])))
            await db.set_anime_field(int(key), "finish_next_days", new)
            await db.set_anime_field(int(key), "finish_next_mode", "on")
            toast = f"📅 This anime: upload day + {new} days"
        else:
            mode = {"global": "", "own": "own", "off": "off"}.get(parts[2])
            if mode is None:
                return None
            if mode == "own" and not info.get("finish_promo_msg_id"):
                await pc._begin(client, query, "promo", key=key)        # no own promo yet: ask for it right away
                return ""
            await db.set_anime_field(int(key), "finish_promo_mode", mode)
            toast = {"": "📣 Promo: global", "own": "📣 Promo: own post", "off": "📣 Promo: OFF for this anime"}[mode]
    elif op == "om":
        if parts[1] not in ORDER_SHORT:
            return None
        await db.set_order(mode=parts[1])
        toast = f"⏱ Upload order: {ORDER_SHORT[parts[1]]}"
        back = "p:order"
    elif op == "ow":
        await db.set_order(wait=db.get_order()["wait"] + int(parts[1]))
        toast = f"⏳ Longest wait: {_wait_text(db.get_order()['wait'])}"
        back = "p:order"
    elif op == "test":
        key = parts[1] if len(parts) > 1 else None
        return await worker.send_finish_test(query.message.chat.id, int(key) if key else None)
    else:
        return None
    await pc._render(client, query, pc._cur(query, back))
    return toast


# =============================================================================
# "SEND ME THE VALUE" FLOWS
# =============================================================================
async def apply(p: dict, raw: str):
    """Text of the 'ntext' flow  ->  (ok, html reply).  (The promo post is a message of any kind: see pending_promo_handler.)"""
    key = p.get("key")
    own = key not in (None, "g")
    info = pc._anime_or_none(key) if own else None
    if own and not info:
        return False, "❌ Anime not found."
    raw = (raw or "").strip()
    if raw.lower() in ("-", "off", "clear", "reset", "default"):
        if own:
            await db.set_anime_field(int(key), "finish_next_text", "")
            return True, "♻️ <b>This anime uses the global next-episode text again.</b>"
        await db.set_finish(next_template=DEFAULT_NEXT_TEMPLATE)
        return True, f"♻️ <b>Next-episode text reset:</b> <code>{esc(DEFAULT_NEXT_TEMPLATE)}</code>"
    ok, why = finish.check_template(raw)
    if not ok:
        return False, f"❌ <b>Invalid text:</b> {esc(why)}"
    days = db.get_finish(int(key) if own else None)["next_days"]
    preview = finish.render_next(raw, days, title=(info or {}).get("title", "Solo Leveling"), episode="05")
    if own:
        await db.set_anime_field(int(key), "finish_next_text", raw)
        await db.set_anime_field(int(key), "finish_next_mode", "on")
    else:
        await db.set_finish(next_template=raw, next_on=True)
    return True, f"✅ <b>Next-episode text saved and ON</b>\n<b>Preview:</b>\n<code>{esc(preview)}</code>"


def install(bot_app, owner_filter):
    """Plugs the panels, the f: buttons and the two input flows into pro_commands (called once from register_pro_handlers)."""
    pc.PANELS.update(finish=p_finish, aflist=p_aflist, afin=p_afin, order=p_order)
    pc.PANEL_BANNER.update(finish="sticker", aflist="sticker", afin="sticker", order="sticker")
    pc.PROMPTS.update(PROMPTS)
    pc.ROUTES["f"] = route
    pc.APPLIERS["ntext"] = apply
    pc.ANIME_INPUT_KINDS.update(("ntext", "promo"))

    @bot_app.on_message(filters.private & owner_filter, group=-1)
    async def pending_promo_handler(client, message):
        """After tapping '📣 Set Promo Post' the next message you send (photo + caption, or a forward) is saved as the promo post."""
        uid = pc._uid(message)
        p = pc.PENDING.get(uid)
        if not p or p.get("kind") != "promo":
            return                                      # not waiting for a promo: every other handler works as usual
        text = (getattr(message, "text", None) or "").strip()
        if text.startswith("/"):
            return                                      # /cancel and the other commands still work
        if time.time() - p["ts"] > pc.PENDING_TTL:
            pc.PENDING.pop(uid, None)
            await ui.reply(message, bq("⌛ <b>Timed out.</b> Open the panel again."))
            return message.stop_propagation()
        key = p.get("key")
        own = key not in (None, "g")
        if own and not pc._anime_or_none(key):
            pc.PENDING.pop(uid, None)
            await ui.reply(message, bq("❌ Anime not found."))
            return message.stop_propagation()
        if text == "-":
            if own:
                await db.set_anime_field(int(key), "finish_promo_msg_id", None)
                await db.set_anime_field(int(key), "finish_promo_mode", "")
            else:
                await db.set_finish(promo_msg_id=None, promo_on=False)
            reply = "🗑 <b>Promo post removed.</b>"
        else:
            if not Config.DB_CHANNEL_ID:
                p["ts"] = time.time()
                await ui.reply(message, bq("❌ <b>DB_CHANNEL_ID is not set.</b> The promo post is kept in your DB channel - add it in Render first."))
                return message.stop_propagation()
            try:
                copied = await client.copy_message(chat_id=Config.DB_CHANNEL_ID, from_chat_id=message.chat.id, message_id=message.id)
            except Exception as e:
                p["ts"] = time.time()
                await ui.reply(message, bq(f"❌ <b>Could not save it:</b> <code>{esc(e)}</code>\nIs the bot an Admin of the DB channel? Send it again, or tap Cancel."),
                                  pc._cancel_markup())
                return message.stop_propagation()
            if own:
                await db.set_anime_field(int(key), "finish_promo_msg_id", copied.id)
                await db.set_anime_field(int(key), "finish_promo_mode", "own")
            else:
                await db.set_finish(promo_msg_id=copied.id, promo_on=True)
            reply = "✅ <b>Promo post saved and ON.</b> It is posted after the sticker when an episode is complete."
        pc.PENDING.pop(uid, None)
        await ui.reply(message, reply)
        await pc._finish_input(client, p, message.chat.id)
        return message.stop_propagation()
