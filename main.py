#!/usr/bin/env python3
"""NjanPlayCheyyum v2 - modern rewrite of VCPlayerBot.

Telegram voice-chat player: bot takes commands, assistant user account
streams audio/video into the group/channel voice chat via py-tgcalls 3.x.

Commands (in the group, or PM with CHAT set):
  /play <name|youtube url>   audio
  /vplay <name|youtube url>  video
  reply to audio/video file with /play or /vplay
  /queue /skip /stop /pause /resume /np /ping /help
"""
import asyncio
from datetime import datetime, timedelta, timezone
import os
import re
import threading
import gc
import ctypes
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, HTTPServer

from pyrogram import Client, filters, idle
from pyrogram.types import Message
# py-tgcalls imported in main() AFTER bot.start(): its sync wrapper captures
# the event loop at import; importing early binds it to a different loop
# than kurigram's, causing 'Future attached to a different loop' on join.
PyTgCalls = MediaStream = AudioQuality = VideoQuality = None
import yt_dlp

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
SESSION_STRING = os.environ["SESSION_STRING"]
CHAT = int(os.environ.get("CHAT", "0")) or None
ADMINS = {int(x) for x in os.environ.get("ADMINS", "").replace(",", " ").split() if x.lstrip("-").isdigit()}
IS_VIDEO_DEFAULT = os.environ.get("IS_VIDEO", "False").lower() == "true"
STARTUP_STREAM = os.environ.get("STARTUP_STREAM", "").strip()

bot = Client("njan_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, workers=2)
assistant = Client("njan_assistant", api_id=API_ID, api_hash=API_HASH,
                   session_string=SESSION_STRING)
calls = None  # created in main()

queues: dict[int, deque] = defaultdict(deque)
now_playing: dict[int, dict] = {}
loop_chats: set[int] = set()
idle_chats: set[int] = set()  # assistant sitting in VC with silence


def sleep_trimmer():
    while True:
        time.sleep(600)
        if not now_playing:
            gc.collect()
            try: ctypes.CDLL("libc.so.6").malloc_trim(0)
            except Exception: pass
            print("sleep trim done", flush=True)

def health_server():
    port = int(os.environ.get("PORT", "0"))
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"OK"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    HTTPServer(("0.0.0.0", port), H).serve_forever()


def target_chat(message: Message) -> int | None:
    if message.chat and message.chat.type.name in ("GROUP", "SUPERGROUP", "CHANNEL"):
        return message.chat.id
    return CHAT


def is_admin(message: Message) -> bool:
    return not ADMINS or (message.from_user and message.from_user.id in ADMINS)


def _cookies_file() -> str | None:
    """Optional YouTube cookies from env YOUTUBE_COOKIES (Netscape format text).
    Owner pastes it in Render env himself; never sent in chat."""
    raw = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if not raw:
        return None
    path = "/tmp/yt_cookies.txt"
    with open(path, "w") as f:
        f.write(raw if raw.startswith("# Netscape") else "# Netscape HTTP Cookie File\n" + raw)
    return path


def ytdlp_info(query: str, video: bool) -> dict:
    """Resolve name/URL via yt-dlp, trying several YouTube player clients.
    Render IPs often hit 'Sign in to confirm you're not a bot' on the default
    client; tv/ios/android clients frequently pass. Cookies env is last resort."""
    is_url = query.startswith(("http://", "https://"))
    target = query if is_url else f"ytsearch1:{query}"
    fmt = ("best[height<=720][ext=mp4]/best[height<=720]/best"
           if video else "bestaudio/best")
    last_err = None
    clients = (None, "mweb") if os.environ.get("YOUTUBE_COOKIES") else (None, "tv", "ios", "android", "mweb", "web_safari")
    for client in clients:
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
                "format": fmt, "socket_timeout": 30,
                "remote_components": ["ejs:github"]}
        if client:
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        cookies = _cookies_file()
        if cookies:
            opts["cookiefile"] = cookies
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target, download=False)
            if info.get("entries"):
                info = info["entries"][0]
            if info.get("url"):
                print(f"yt-dlp ok client={client} title={info.get('title')}", flush=True)
                return {"title": info.get("title", query), "url": info["url"], "query": query, "resolved_at": __import__("time").time(),
                        "duration": info.get("duration"), "video": video,
                        "webpage": info.get("webpage_url", "")}
        except Exception as e:
            last_err = e
            print(f"yt-dlp fail client={client}: {str(e)[:200]}", flush=True)
    if not is_url:  # last resort: SoundCloud search (no bot-check)
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True,
                                   "format": "bestaudio/best", "socket_timeout": 30}) as ydl:
                info = ydl.extract_info(f"scsearch1:{query}", download=False)
            if info.get("entries"):
                info = info["entries"][0]
            if info.get("url"):
                print(f"soundcloud fallback ok title={info.get('title')}", flush=True)
                return {"title": info.get("title", query) + " (SoundCloud)",
                        "url": info["url"], "query": query,
                        "duration": info.get("duration"), "video": False,
                        "webpage": info.get("webpage_url", "")}
        except Exception as e:
            print(f"soundcloud fallback fail: {str(e)[:150]}", flush=True)
    raise last_err or RuntimeError("yt-dlp failed")


async def play_next(chat_id: int):
    if not queues[chat_id]:
        now_playing.pop(chat_id, None)
        try:
            await calls.leave_call(chat_id)
        except Exception:
            pass
        return
    item = queues[chat_id].popleft()
    import time as _t
    if item.get("query") and _t.time() - item.get("resolved_at", 0) > 300:  # fresh only if queued >5min
        try:
            fresh = await asyncio.to_thread(ytdlp_info, item["query"], item["video"])
            item.update(fresh)
        except Exception as e:
            print(f"fresh resolve fail, using queued url: {e}", flush=True)
    now_playing[chat_id] = item
    stream = MediaStream(
        item["url"],
        AudioQuality.HIGH,
        VideoQuality.HD_720p,
        video_flags=(MediaStream.Flags.REQUIRED if item["video"]
                     else MediaStream.Flags.IGNORE),
    )
    await calls.play(chat_id, stream)


async def on_stream_end(_, update):
    if update.chat_id in idle_chats and update.chat_id not in now_playing:
        await join_idle(update.chat_id)  # keep sitting in VC
        return
    if update.chat_id in loop_chats and update.chat_id in now_playing:
        queues[update.chat_id].appendleft(now_playing[update.chat_id])
    await play_next(update.chat_id)


async def enqueue(message: Message, query: str, video: bool):
    chat_id = target_chat(message)
    if not chat_id:
        await message.reply("Set CHAT env or use me in a group.")
        return
    status = await message.reply("🔎 Searching…")
    try:
        item = await asyncio.to_thread(ytdlp_info, query, video)
    except Exception as e:
        await status.edit(f"❌ Not found: {e}")
        return
    idle_chats.discard(chat_id)
    item["by"] = message.from_user.first_name if message.from_user else "?"
    if chat_id in now_playing:
        queues[chat_id].append(item)
        await status.edit(f"➕ Queued #{len(queues[chat_id])}: **{item['title']}**")
    else:
        queues[chat_id].append(item)
        try:
            await play_next(chat_id)
            await status.edit(f"▶️ Playing {'📺' if video else '🎵'} **{item['title']}**")
        except Exception as e:
            now_playing.pop(chat_id, None)
            await status.edit(f"❌ Could not join voice chat: {e}\n"
                              "Start the voice chat first, assistant must be admin/member.")


@bot.on_message(filters.command(["play", "vplay"]))
async def play_cmd(_, message: Message):
    video = message.command[0] == "vplay" or IS_VIDEO_DEFAULT
    reply = message.reply_to_message
    if reply and (reply.audio or reply.video or reply.voice or reply.document):
        chat_id = target_chat(message)
        status = await message.reply("⬇️ Downloading file…")
        path = await reply.download()
        item = {"title": (reply.audio.title if reply.audio and reply.audio.title
                          else os.path.basename(path)),
                "url": path, "video": video, "by": message.from_user.first_name}
        if chat_id in now_playing:
            queues[chat_id].append(item)
            await status.edit(f"➕ Queued: **{item['title']}**")
        else:
            queues[chat_id].append(item)
            await play_next(chat_id)
            await status.edit(f"▶️ Playing **{item['title']}**")
        return
    query = " ".join(message.command[1:]).strip()
    if not query:
        await message.reply("Usage: /play <song name or YouTube link> · /vplay for video")
        return
    await enqueue(message, query, video)


@bot.on_message(filters.command("queue"))
async def queue_cmd(_, message: Message):
    chat_id = target_chat(message)
    lines = []
    if chat_id in now_playing:
        lines.append(f"▶️ Now: **{now_playing[chat_id]['title']}**")
    for i, item in enumerate(queues[chat_id], 1):
        lines.append(f"{i}. {item['title']}")
    await message.reply("\n".join(lines) or "Queue empty.")


@bot.on_message(filters.command(["skip", "stop", "pause", "resume", "mute", "unmute", "loop"]))
async def control_cmd(_, message: Message):
    if not is_admin(message):
        await message.reply("Admins only.")
        return
    chat_id = target_chat(message)
    cmd = message.command[0]
    try:
        if cmd == "skip":
            await play_next(chat_id)
            await message.reply("⏭ Skipped.")
        elif cmd == "stop":
            queues[chat_id].clear()
            now_playing.pop(chat_id, None)
            await calls.leave_call(chat_id)
            await message.reply("⏹ Stopped, left voice chat.")
        elif cmd == "pause":
            await calls.pause(chat_id)
            await message.reply("⏸ Paused.")
        elif cmd == "resume":
            await calls.resume(chat_id)
            await message.reply("▶️ Resumed.")
        elif cmd == "mute":
            await calls.mute(chat_id)
            await message.reply("🔇 Muted.")
        elif cmd == "loop":
            loop_chats.symmetric_difference_update({chat_id})
            await message.reply("🔁 Loop " + ("on" if chat_id in loop_chats else "off"))
        elif cmd == "unmute":
            await calls.unmute(chat_id)
            await message.reply("🔊 Unmuted.")
    except Exception as e:
        await message.reply(f"❌ {e}")


@bot.on_message(filters.command(["start", "help"]))
async def help_cmd(_, message: Message):
    await message.reply(
        "🎵 **NjanPlayCheyyum v2**\n"
        "/play <name/link> — play audio in voice chat\n"
        "/vplay <name/link> — play video\n"
        "Reply to a file with /play\n"
        "/join · /leave · /queue · /np · /skip · /pause · /resume · /mute · /unmute · /loop · /stop · /ping · /version")


@bot.on_message(filters.command("np"))
async def np_cmd(_, message: Message):
    chat_id = target_chat(message)
    item = now_playing.get(chat_id)
    await message.reply(f"▶️ Now playing: **{item['title']}**" if item else "Nothing playing.")


@bot.on_message(filters.command("version"))
async def version_cmd(_, message: Message):
    await message.reply(f"yt-dlp {yt_dlp.version.__version__} · cookies: {'on' if os.environ.get('YOUTUBE_COOKIES') else 'off'}")


async def join_idle(chat_id: int):
    """Assistant joins voice chat with silence, auto-starting VC if needed."""
    import subprocess
    silence = "/tmp/silence.mp3"
    if not os.path.exists(silence):
        subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i",
                        "anullsrc=r=48000:cl=stereo", "-t", "60",
                        "-q:a", "9", silence], capture_output=True)
    await calls.play(chat_id, MediaStream(
        silence, AudioQuality.HIGH, VideoQuality.HD_720p,
        video_flags=MediaStream.Flags.IGNORE))


@bot.on_message(filters.command("join"))
async def join_cmd(_, message: Message):
    if not is_admin(message):
        await message.reply("Admins only.")
        return
    chat_id = target_chat(message)
    if not chat_id:
        await message.reply("Set CHAT env or use me in a group.")
        return
    try:
        idle_chats.add(chat_id)
        await join_idle(chat_id)
        await message.reply("🎧 Assistant joined voice chat. /play a song, /leave to exit.")
    except Exception as e:
        idle_chats.discard(chat_id)
        await message.reply(f"❌ Could not join: {e}\nAssistant must be admin with voice-chat permission.")


@bot.on_message(filters.command("leave"))
async def leave_cmd(_, message: Message):
    if not is_admin(message):
        await message.reply("Admins only.")
        return
    chat_id = target_chat(message)
    idle_chats.discard(chat_id)
    queues[chat_id].clear()
    now_playing.pop(chat_id, None)
    try:
        await calls.leave_call(chat_id)
    except Exception:
        pass
    await message.reply("👋 Left voice chat.")


@bot.on_message(filters.command("ping"))
async def ping_cmd(_, message: Message):
    await message.reply("🏓 Pong!")


DUBAI = timezone(timedelta(hours=4))  # Asia/Dubai, no DST


def sunday_window(now=None):
    """Seconds left in Sun 00:00-12:00 Asia/Dubai window, else None.

    Railway cron (0 20 * * 6 UTC = Sun 00:00 Dubai) starts the service;
    this gate makes any start outside the window exit at once, and the
    timer below ends the run at 12:00 Dubai so next week's cron is not
    skipped for a still-running previous execution.
    """
    now = now or datetime.now(DUBAI)
    if now.weekday() != 6 or now.hour >= 12:  # Sunday == 6
        return None
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    return (noon - now).total_seconds()


def _window_end():
    print("Sunday 12:00 Asia/Dubai reached, exiting (scheduled off)", flush=True)
    os._exit(0)


def main():
    global calls, PyTgCalls, MediaStream, AudioQuality, VideoQuality
    remaining = sunday_window()
    if remaining is None:
        print("Outside Sun 00:00-12:00 Asia/Dubai window, exiting (scheduled off)",
              flush=True)
        return
    threading.Timer(remaining, _window_end).start()
    print(f"Sunday window: on for {remaining / 3600:.2f}h, off at 12:00 Asia/Dubai",
          flush=True)
    threading.Thread(target=health_server, daemon=True).start()
    threading.Thread(target=sleep_trimmer, daemon=True).start()
    bot.start()  # kurigram creates its sync loop here
    from pytgcalls import PyTgCalls as _PTC, idle as calls_idle, filters as call_filters
    from pytgcalls.types import MediaStream as _MS, AudioQuality as _AQ, VideoQuality as _VQ
    PyTgCalls, MediaStream, AudioQuality, VideoQuality = _PTC, _MS, _AQ, _VQ
    calls = PyTgCalls(assistant, workers=1)
    calls.on_update(call_filters.stream_end())(on_stream_end)
    calls.start()  # also starts assistant client, same loop as bot
    me = bot.get_me()
    print(f"NjanPlayCheyyum v2 started as @{me.username}", flush=True)
    if STARTUP_STREAM and CHAT:
        item = ytdlp_info(STARTUP_STREAM, IS_VIDEO_DEFAULT)
        queues[CHAT].append(item)
        asyncio.get_event_loop().create_task(play_next(CHAT))
    calls_idle()


if __name__ == "__main__":
    main()
