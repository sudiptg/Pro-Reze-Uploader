"""
MAIN CHANNEL POST - the small pure helpers   (v7: one post can go to several Main Channels)

  chan_key(ref)                          one stable text for "-1001234", "@FlyTon_Anime" or "flyton_anime" (used to compare channels)
  posts_of(record, channels)             the posts of one anime that are still inside the edit window: {chan_key: {"msg", "photo", "pic"}}
  status_text(results, ep, quality)      the one-line result shown in the "episode uploaded" message to the owner

The bot work (sending / editing) is in worker.py, the buttons are in main_panel.py, the saved list is in database.py.
This file imports nothing, so database.py, worker.py and the panel can all use it.
"""


def chan_key(ref) -> str:
    """-1001234 -> "-1001234"   |   "@FlyTon_Anime" / "flyton_anime" -> "flyton_anime"   (same channel = same key)."""
    return str(ref).strip().lstrip("@").lower()


def posts_of(record, channels: list) -> dict:
    """
    The Main Channel posts remembered for one anime, one entry per channel:  {chan_key: {"msg": id, "photo": bool, "pic": file_id}}.
    A record written by the one-channel version has no "posts" - its single post sits in the first channel of the list.
    """
    if not record:
        return {}
    posts = {}
    for key, entry in (record.get("posts") or {}).items():
        if isinstance(entry, dict) and entry.get("msg"):
            posts[str(key)] = {"msg": int(entry["msg"]), "photo": bool(entry.get("photo")), "pic": entry.get("pic")}
    if not posts and record.get("main_msg_id") and channels:
        posts[chan_key(channels[0]["id"])] = {
            "msg": int(record["main_msg_id"]), "photo": bool(record.get("has_photo")), "pic": record.get("pic_file_id"),
        }
    return posts


def channel_label(channel: dict) -> str:
    """How a channel is named in messages: its title, else its id / @username."""
    return str(channel.get("title") or channel.get("id") or "?")


def status_text(results: list, ep_display: str, quality_str: str) -> str:
    """
    results: [{"channel": {...}, "outcome": "posted" | "edited" | "synced" | "failed", "photo": bool, "error": str}, ...]
    One channel gives the same short lines as always; several channels give "2/3 channels ✅" plus what failed.
    """
    if not results:
        return "Skipped (no Main Channel is chosen for this anime)"
    if len(results) == 1:
        r = results[0]
        if r["outcome"] == "failed":
            return f"Failed ({r['error']})"
        if r["outcome"] == "edited":
            return f"Edited (Ep {ep_display} | {quality_str}) ✅"
        if r["outcome"] == "synced":
            return f"Synced (Ep {ep_display} | {quality_str}) ✅"
        return f"Posted with Pic ✅ (Ep {ep_display})" if r["photo"] else f"Posted (Ep {ep_display}) ✅"
    good = [r for r in results if r["outcome"] != "failed"]
    bad = [r for r in results if r["outcome"] == "failed"]
    line = f"{len(good)}/{len(results)} channels ✅ (Ep {ep_display})"
    if bad:
        line += " | Failed: " + ", ".join(f"{channel_label(r['channel'])} ({str(r['error'])[:60]})" for r in bad[:3])
        if len(bad) > 3:
            line += f" +{len(bad) - 3} more"
    return line
