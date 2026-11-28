# Telegram Auto-Reply Userbot (controlled via a Telegram Bot)

A **control bot** (`bot_control.py`) that you chat with on Telegram to set
everything up — login, mode, status, specific-user rotation — all through
buttons and messages, no file editing after first deploy.

Behind the scenes it logs your own account in as a **userbot** (Telethon)
and makes it auto-reply based on whatever you picked in the control bot.

## How it works

1. You create a normal bot via **@BotFather** and get its token.
2. You deploy this on your VPS and run it.
3. You `/start` your bot on Telegram (from your phone/Telegram app) — it
   becomes locked to you (first person to `/start` = owner).
4. The bot asks for:
   - Your phone number
   - The login code Telegram sends you
   - Your 2FA password (only if you have one set)
5. Your account is now logged in as the userbot. The control bot shows
   buttons:
   - **Mode**: Only DM / Only GC / Specific user
   - **Status**: Off / Online / Busy (each with its own message)
   - **Manage specific-user rotation** — add a username/ID with up to
     100 custom messages; every message that person sends gets the
     **next** message in the list, looping back to the start.

## 1. Create your control bot

1. Open Telegram, message **@BotFather**
2. `/newbot` -> follow prompts -> copy the **bot token**

## 2. Get your API ID & API HASH

Go to https://my.telegram.org -> log in -> "API development tools" ->
create an app -> copy **API ID** and **API Hash**. (These belong to your
*personal* account, the one that will become the userbot.)

## 3. VPS setup

```bash
git clone <your-github-repo-url> autoreply-userbot
cd autoreply-userbot

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp config.example.json config.json
nano config.json   # fill in api_id, api_hash, bot_token (leave owner_id as 0)
```

## 4. Run it

```bash
python3 bot_control.py
```

Now go to Telegram, open your bot, send `/start`, and follow the prompts
(phone number -> code -> password if needed). Once logged in you'll see
the control panel with buttons.

## 5. Keep it running 24/7 (systemd)

Edit `autoreply-userbot.service` if your repo path isn't `/root/autoreply-userbot`,
then:

```bash
sudo cp autoreply-userbot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable autoreply-userbot
sudo systemctl start autoreply-userbot

# check logs
sudo journalctl -u autoreply-userbot -f
```

After this, run `bot_control.py` only through systemd — don't also run it
manually in a terminal at the same time.

## Editing the status messages

Inside the control bot chat, send:
```
/setonline Your custom "I'm online" message
/setbusy Your custom "I'm busy" message
```

## Changing settings later

Just chat with your bot again any time — press buttons to change mode,
status, or manage the specific-user list. No restart needed; changes
apply instantly.

## Important notes / safety

- `config.json` holds your **session_string** after login — this gives
  **full access to your Telegram account**. Never commit it to GitHub
  (already in `.gitignore`), never share it, and keep your VPS secure.
- Only the locked-in owner (whoever ran `/start` first) can control the
  bot or see the menu — everyone else is ignored.
- This is a userbot (runs as your real account), but it only *replies* to
  messages people send you — it never messages anyone first — which is
  low-risk, but using a secondary Telegram account is always the safest
  option.
- To log out and link a different account, press **"Logout userbot"** in
  the menu, then `/start` again.
