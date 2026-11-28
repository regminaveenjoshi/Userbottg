# Telegram Auto-Reply Userbot — Multi-User (controlled via a Telegram Bot)

One **control bot** (`bot_control.py`) that ANY number of people can chat
with. Each person logs in with **their own** API ID, API HASH and phone
number, and gets **their own independent userbot** with their own mode,
status and specific-user rotation list. Nothing is shared between users
except the control bot itself.

## How it works (per person)

1. They `/start` your bot.
2. It asks for their **API ID**, then their **API HASH** (from
   https://my.telegram.org), then their **phone number**.
3. It sends them a login code request and asks for the code — Telegram
   shows the code with spaces between digits on purpose (e.g. `4 2 7 4 8`);
   type it exactly like that, the bot strips the spaces automatically.
4. If that account has 2FA, it asks for the password.
5. They're logged in — their own userbot starts, and they get a control
   panel with buttons:
   - **Mode**: Only DM / Only GC / Specific user
   - **Status**: Off / Online / Busy (each with its own message)
   - **Manage specific-user rotation** — add a username/ID with unlimited
     custom messages; every message that person sends gets the **next**
     message in the list, looping back to the start.

## 1. Create your control bot

Message **@BotFather** on Telegram → `/newbot` → copy the **bot token**.

## 2. VPS setup

```bash
git clone <your-github-repo-url> autoreply-userbot
cd autoreply-userbot

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp config.example.json config.json
nano config.json   # fill in bot_token
```

Optional: set `"main_owner_id"` in `config.json` to your own numeric
Telegram ID (get it from **@userinfobot**) to unlock admin powers (see
below). Leave it as `0` if you don't want that.

## 3. Run it

```bash
python3 bot_control.py
```

Anyone can now open your bot on Telegram, send `/start`, and follow the
prompts — each person gets their own userbot, independent of everyone
else's.

## 4. Keep it running 24/7 (systemd)

Edit `autoreply-userbot.service` if your repo path isn't
`/root/autoreply-userbot`, then:

```bash
sudo cp autoreply-userbot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable autoreply-userbot
sudo systemctl start autoreply-userbot

sudo journalctl -u autoreply-userbot -f   # check logs
```

Once it's under systemd, don't also run `bot_control.py` manually at the
same time.

## Editing your own status messages

Inside the control bot chat (this affects only YOUR userbot):
```
/setonline Your custom "I'm online" message
/setbusy Your custom "I'm busy" message
```

## Admin commands (main owner only)

If you set `main_owner_id` in `config.json`, only that Telegram account can run:

```
/ban <numeric_telegram_id>       -- blocks them from the control bot AND
                                     stops their userbot immediately
/unban <numeric_telegram_id>
/broadcast <message>              -- sends the message to every registered
                                     user, AND to every private chat any
                                     active userbot has ever had
/listusers                        -- lists everyone registered and their
                                     login status
```

## Important notes / safety

- Each user's `session_string` (stored inside `config.json`, per user)
  gives **full access to that Telegram account**. Never commit
  `config.json` to GitHub (already in `.gitignore`), never share it, and
  keep your VPS secure.
- This is a userbot (runs as each person's real account), but it only
  *replies* to messages sent to them — it never messages anyone first —
  which is low-risk, but using a secondary Telegram account is always the
  safest option.
- `/broadcast` sends messages through each active userbot to everyone
  they've ever DMed — Telegram can flag accounts for mass-messaging, so
  use this sparingly.
- To log out and link a different account, press **"Logout my userbot"**
  in the menu, then `/start` again.
