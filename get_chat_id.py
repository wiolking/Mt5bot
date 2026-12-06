"""
Prints the chat IDs your Telegram bot can see. Run on your own computer:

    pip install requests
    python get_chat_id.py <BOT_TOKEN>

1. Send /start to the bot in a private chat  -> shows your private chat id (positive number)
2. Add the bot to your group and send /start@YourBotName in the group -> shows the group id
   (negative number, usually starting with -100)
"""
import sys

import requests

if len(sys.argv) != 2:
    sys.exit("Usage: python get_chat_id.py <BOT_TOKEN>")
r = requests.get(f"https://api.telegram.org/bot{sys.argv[1]}/getUpdates", timeout=20)
data = r.json()
if not data.get("ok"):
    sys.exit(f"Telegram error: {data}")
seen = {}
for upd in data.get("result", []):
    for key in ("message", "channel_post", "my_chat_member", "edited_message"):
        chat = (upd.get(key) or {}).get("chat")
        if chat:
            seen[chat["id"]] = f'{chat.get("type")}: {chat.get("title") or chat.get("username") or chat.get("first_name")}'
if not seen:
    print("No chats yet. Send /start to the bot (and /start@BotName in the group), then run this again.")
for cid, desc in seen.items():
    print(cid, "->", desc)
