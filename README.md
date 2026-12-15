# NjanPlayCheyyum v2
Modern rewrite of VCPlayerBot. Streams audio/video into Telegram voice chat.
Stack: Python 3.12, Pyrogram 2.x, py-tgcalls 3.x, yt-dlp, ffmpeg.
Commands: /play audio, /vplay video, reply-file /play, /queue /skip /pause /resume /stop.
Env: API_ID, API_HASH, BOT_TOKEN, SESSION_STRING, CHAT, ADMINS.
Deploy: Render free Docker web service. Assistant must be member/admin of CHAT, start voice chat first.
