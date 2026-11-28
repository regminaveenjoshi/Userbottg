"""
Telegram CONTROL BOT for the Auto-Reply Userbot
------------------------------------------------
This is a normal Telegram BOT (made via @BotFather) that you chat with to
set everything up -- no file editing, no SSH commands after first deploy.

What it does:
    1. You /start it -> it asks for your phone number -> OTP code -> (if you
       have 2FA) your password. This logs YOUR account in as a userbot
       (Telethon session), fully through chat.
    2. After login, it shows buttons:
         Mode:   Only DM / Only GC / Specific User
         Status: Off / Online / Busy
         Manage specific-user rotation messages (unlimited per user)
    3. In the background, your logged-in account (the userbot) auto-replies
       to incoming messages according to whatever you picked.

First-time setup (before running):
    1. Create a bot with @BotFather on Telegram, get its BOT TOKEN.
    2. Get your own API_ID and API_HASH from https://my.telegram.org
    3. Put BOT_TOKEN, API_ID, API_HASH into config.json (see config.example.json)
       (you can leave owner_ids as [] -- the first person to /start the bot
       becomes an owner automatically)
    4. python3 bot_control.py

Only owners/admins can control it -- everyone else gets ignored. Anyone who
/start's the bot becomes an owner; any owner can add/remove more with:
    /addowner <numeric_telegram_id>
    /removeowner <numeric_telegram_id>
    /listowners
(Get someone's numeric ID via @userinfobot.)

There's also one fixed MAIN OWNER (set via main_owner_id in config.json) who
alone can ban/unban anyone and broadcast messages:
    /ban <numeric_telegram_id>       -- blocks them from the control bot AND
                                         stops the userbot auto-replying to them
    /unban <numeric_telegram_id>
    /broadcast <message>              -- sends the message to every current
                                         owner/admin, AND to every private
                                         chat the userbot has ever had
"""

import asyncio
import json
import logging
import re
from pathlib import Path

from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    FloodWaitError,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("control-bot")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

DEFAULT_CONFIG = {
    "api_id": 0,
    "api_hash": "",
    "bot_token": "",
    "owner_ids": [],
    "main_owner_id": 0,
    "banned_ids": [],
    "session_string": "",
    "mode": "dm",
    "status": "off",
    "status_messages": {
        "online": "Hey! I'm online right now, will reply properly soon.",
        "busy": "I'm busy at the moment, will get back to you later.",
    },
    "gc_reply_only_on_mention": True,
    "specific_users": {},
}


def load_config():
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        merged.update(data)
        # migrate old single "owner_id" field to the new "owner_ids" list
        old_owner_id = data.get("owner_id")
        if old_owner_id and old_owner_id not in merged["owner_ids"]:
            merged["owner_ids"].append(old_owner_id)
        merged.pop("owner_id", None)
        return merged
    raise FileNotFoundError(
        "config.json not found. Copy config.example.json to config.json and "
        "fill in api_id, api_hash and bot_token first."
    )


def save_config():
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


cfg = load_config()

if not cfg["api_id"] or not cfg["api_hash"] or not cfg["bot_token"]:
    raise SystemExit(
        "Please fill api_id, api_hash and bot_token in config.json before running."
    )

control_client = TelegramClient("control_bot_session", cfg["api_id"], cfg["api_hash"])
user_client: TelegramClient | None = None  # created after login

# Per-chat conversation state for the owner (simple in-memory state machine)
STATE = {
    "step": "idle",       # idle | awaiting_phone | awaiting_code | awaiting_password
                           # | awaiting_specific_key | awaiting_specific_messages
    "phone": None,
    "phone_code_hash": None,
    "pending_specific_key": None,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_banned(sender_id: int) -> bool:
    return sender_id in cfg.get("banned_ids", [])


def is_main_owner(sender_id: int) -> bool:
    return cfg.get("main_owner_id") and sender_id == cfg["main_owner_id"]


def is_owner(sender_id: int) -> bool:
    if is_banned(sender_id):
        return False
    if is_main_owner(sender_id):
        return True
    if not cfg["owner_ids"]:
        return True  # no owners yet -- handled in /start
    return sender_id in cfg["owner_ids"]


def main_menu():
    mode = cfg["mode"]
    status = cfg["status"]

    def mark(label, active):
        return f"✅ {label}" if active else label

    return [
        [
            Button.inline(mark("Only DM", mode == "dm"), b"mode_dm"),
            Button.inline(mark("Only GC", mode == "gc"), b"mode_gc"),
        ],
        [Button.inline(mark("Specific user mode", mode == "specific"), b"mode_specific")],
        [
            Button.inline(mark("Off", status == "off"), b"status_off"),
            Button.inline(mark("Online", status == "online"), b"status_online"),
            Button.inline(mark("Busy", status == "busy"), b"status_busy"),
        ],
        [Button.inline("✏️ Edit Online/Busy messages", b"edit_messages")],
        [Button.inline("👤 Manage specific-user rotation", b"manage_specific")],
        [Button.inline("ℹ️ Show current settings", b"show_settings")],
        [Button.inline("🚪 Logout userbot", b"logout")],
    ]


def settings_text():
    su = cfg["specific_users"]
    su_lines = "\n".join(
        f"  • {k}: {len(v.get('messages', []))} messages" for k, v in su.items()
    ) or "  (none yet)"
    return (
        "**Current settings**\n\n"
        f"Mode: `{cfg['mode']}`\n"
        f"Status: `{cfg['status']}`\n"
        f"Online message: {cfg['status_messages'].get('online','')}\n"
        f"Busy message: {cfg['status_messages'].get('busy','')}\n"
        f"GC reply only on mention: `{cfg['gc_reply_only_on_mention']}`\n\n"
        f"Specific users:\n{su_lines}"
    )


# ---------------------------------------------------------------------------
# Userbot (the account that actually auto-replies)
# ---------------------------------------------------------------------------

async def resolve_specific_key(event):
    sender = await event.get_sender()
    if sender is None:
        return None
    candidates = set()
    username = getattr(sender, "username", None)
    if username:
        candidates.add(username.lower())
    user_id = getattr(sender, "id", None)
    if user_id is not None:
        candidates.add(str(user_id))
    for key in cfg.get("specific_users", {}):
        if key.lower().lstrip("@") in candidates or key in candidates:
            return key
    return None


async def send_specific_reply(event, key):
    entry = cfg["specific_users"][key]
    messages = entry.get("messages", [])
    if not messages:
        return
    last_index = entry.get("last_index", -1)
    next_index = (last_index + 1) % len(messages)
    entry["last_index"] = next_index
    save_config()
    await event.reply(messages[next_index])
    log.info("Specific-user reply -> %s : message #%d", key, next_index + 1)


async def userbot_handler(event):
    if event.out:
        return
    if event.sender_id is not None and is_banned(event.sender_id):
        return  # banned -- userbot never replies to this person
    try:
        specific_key = await resolve_specific_key(event)
        if specific_key is not None:
            await send_specific_reply(event, specific_key)
            return

        mode = cfg.get("mode", "dm")
        status = cfg.get("status", "off")
        if status == "off":
            return
        reply_text = cfg["status_messages"].get(status)
        if not reply_text:
            return

        if mode == "dm" and event.is_private:
            await event.reply(reply_text)
        elif mode == "gc" and event.is_group:
            if cfg.get("gc_reply_only_on_mention", True):
                me = await user_client.get_me()
                is_mention = event.mentioned
                is_reply_to_me = False
                if event.is_reply:
                    replied = await event.get_reply_message()
                    if replied and replied.sender_id == me.id:
                        is_reply_to_me = True
                if not (is_mention or is_reply_to_me):
                    return
            await event.reply(reply_text)
    except Exception:
        log.exception("Error in userbot auto-reply handler")


async def start_user_client():
    global user_client
    user_client = TelegramClient(
        StringSession(cfg["session_string"]), cfg["api_id"], cfg["api_hash"]
    )
    await user_client.connect()
    if not await user_client.is_user_authorized():
        log.warning("Saved session is no longer authorized.")
        return False
    user_client.add_event_handler(userbot_handler, events.NewMessage(incoming=True))
    log.info("Userbot connected and listening.")
    return True


# ---------------------------------------------------------------------------
# Control bot: commands
# ---------------------------------------------------------------------------

@control_client.on(events.NewMessage(pattern="/start"))
async def start_cmd(event):
    sender_id = event.sender_id
    if is_banned(sender_id):
        return  # banned -- silently ignore
    if sender_id not in cfg["owner_ids"]:
        cfg["owner_ids"].append(sender_id)
        save_config()
        log.info("New owner added via /start: %s", sender_id)

    if cfg.get("session_string"):
        if user_client is None:
            await start_user_client()
        await event.respond(
            "Your userbot is already logged in. Here's the control panel:",
            buttons=main_menu(),
        )
        return

    STATE["step"] = "awaiting_phone"
    await event.respond(
        "👋 Let's log in your Telegram account as the userbot.\n\n"
        "Send your phone number with country code, e.g. `+91XXXXXXXXXX`"
    )


@control_client.on(events.NewMessage())
async def text_router(event):
    if event.message.text and event.message.text.startswith("/start"):
        return  # handled above
    if not is_owner(event.sender_id):
        return
    if not event.is_private:
        return

    step = STATE["step"]
    text = (event.message.text or "").strip()

    if step == "awaiting_phone":
        # keep only digits and a leading +
        cleaned_phone = re.sub(r"[^\d+]", "", text)
        await do_send_code(event, cleaned_phone)
    elif step == "awaiting_code":
        # Telegram's own OTP message shows the code with spaces between
        # digits (e.g. "4 2 7 4 8") to stop it being auto-read/forwarded.
        # Strip everything except digits so it works whichever way it's pasted.
        cleaned_code = re.sub(r"\D", "", text)
        if not cleaned_code:
            await event.respond("That doesn't look like a code. Send just the digits Telegram sent you:")
            return
        await do_sign_in_code(event, cleaned_code)
    elif step == "awaiting_password":
        await do_sign_in_password(event, text)  # password kept exactly as typed
    elif step == "awaiting_specific_key":
        STATE["pending_specific_key"] = text.lstrip("@")
        STATE["step"] = "awaiting_specific_messages"
        su = cfg["specific_users"].get(STATE["pending_specific_key"], {"messages": []})
        existing_count = len(su.get("messages", []))
        await event.respond(
            f"Now send the messages for **{STATE['pending_specific_key']}**, "
            f"ONE PER MESSAGE. Send `done` when finished "
            f"({existing_count} already saved, no limit)."
        )
    elif step == "awaiting_specific_messages":
        if text.lower() == "done":
            STATE["step"] = "idle"
            key = STATE["pending_specific_key"]
            count = len(cfg["specific_users"].get(key, {}).get("messages", []))
            await event.respond(
                f"Saved {count} messages for **{key}**.", buttons=main_menu()
            )
            STATE["pending_specific_key"] = None
            return
        key = STATE["pending_specific_key"]
        entry = cfg["specific_users"].setdefault(key, {"messages": [], "last_index": -1})
        entry["messages"].append(text)
        save_config()
        await event.respond(f"Added ({len(entry['messages'])} so far). Send more or `done`.")


async def do_send_code(event, phone):
    global user_client
    try:
        user_client = TelegramClient(StringSession(), cfg["api_id"], cfg["api_hash"])
        await user_client.connect()
        sent = await user_client.send_code_request(phone)
        STATE["phone"] = phone
        STATE["phone_code_hash"] = sent.phone_code_hash
        STATE["step"] = "awaiting_code"
        await event.respond(
            "📩 Code sent! Check your Telegram app for the login code.\n\n"
            "⚠️ Type it with a SPACE between each digit (e.g. `1 2 3 4 5`), "
            "not all together — Telegram auto-cancels codes sent as plain "
            "digits to a bot. I'll handle the spacing automatically from here."
        )
    except PhoneNumberInvalidError:
        await event.respond("That phone number looks invalid. Send it again, e.g. `+91XXXXXXXXXX`")
    except FloodWaitError as e:
        await event.respond(f"Telegram asked to wait {e.seconds}s before retrying. Try again later.")
    except Exception:
        log.exception("send_code_request failed")
        await event.respond("Something went wrong sending the code. Try /start again.")


async def do_sign_in_code(event, code):
    try:
        await user_client.sign_in(
            phone=STATE["phone"], code=code, phone_code_hash=STATE["phone_code_hash"]
        )
        await finish_login(event)
    except SessionPasswordNeededError:
        STATE["step"] = "awaiting_password"
        await event.respond("🔒 Your account has 2FA enabled. Send your password:")
    except PhoneCodeInvalidError:
        await event.respond("Wrong code, try again:")
    except Exception:
        log.exception("sign_in with code failed")
        await event.respond("Login failed. Try /start again.")


async def do_sign_in_password(event, password):
    try:
        await user_client.sign_in(password=password)
        await finish_login(event)
    except Exception:
        log.exception("sign_in with password failed")
        await event.respond("Wrong password or login failed. Try again, or /start to restart.")


async def finish_login(event):
    session_string = user_client.session.save()
    cfg["session_string"] = session_string
    save_config()
    user_client.add_event_handler(userbot_handler, events.NewMessage(incoming=True))
    STATE["step"] = "idle"
    me = await user_client.get_me()
    await event.respond(
        f"✅ Logged in as **{me.first_name}**! Your userbot is now running.\n\n"
        "Pick your settings below:",
        buttons=main_menu(),
    )


# ---------------------------------------------------------------------------
# Control bot: button callbacks
# ---------------------------------------------------------------------------

@control_client.on(events.CallbackQuery())
async def callback_router(event):
    if not is_owner(event.sender_id):
        return
    data = event.data.decode()

    if data.startswith("mode_"):
        cfg["mode"] = data.split("_", 1)[1]
        save_config()
        await event.edit(f"Mode set to **{cfg['mode']}**.", buttons=main_menu())

    elif data.startswith("status_"):
        cfg["status"] = data.split("_", 1)[1]
        save_config()
        await event.edit(f"Status set to **{cfg['status']}**.", buttons=main_menu())

    elif data == "edit_messages":
        await event.respond(
            "To change the Online message, send:\n`/setonline your message here`\n\n"
            "To change the Busy message, send:\n`/setbusy your message here`"
        )

    elif data == "manage_specific":
        su = cfg["specific_users"]
        buttons = [[Button.inline(f"✏️ {k}", f"edit_su_{k}".encode())] for k in su]
        buttons.append([Button.inline("➕ Add new user", b"add_su")])
        buttons.append([Button.inline("⬅️ Back", b"back_main")])
        await event.edit("Specific-user rotation list:", buttons=buttons)

    elif data == "add_su":
        STATE["step"] = "awaiting_specific_key"
        await event.respond("Send the username (without @) or numeric user ID of the person:")

    elif data.startswith("edit_su_"):
        key = data.split("edit_su_", 1)[1]
        buttons = [
            [Button.inline("➕ Add more messages", f"addmsg_{key}".encode())],
            [Button.inline("🗑️ Remove this user", f"delsu_{key}".encode())],
            [Button.inline("⬅️ Back", b"manage_specific")],
        ]
        count = len(cfg["specific_users"].get(key, {}).get("messages", []))
        await event.edit(f"**{key}** — {count} messages saved.", buttons=buttons)

    elif data.startswith("addmsg_"):
        key = data.split("addmsg_", 1)[1]
        STATE["step"] = "awaiting_specific_key"
        # Pre-fill the key by simulating it was just typed
        STATE["pending_specific_key"] = key
        STATE["step"] = "awaiting_specific_messages"
        await event.respond(f"Send messages for **{key}**, one per message. Send `done` when finished.")

    elif data.startswith("delsu_"):
        key = data.split("delsu_", 1)[1]
        cfg["specific_users"].pop(key, None)
        save_config()
        await event.edit(f"Removed **{key}**.", buttons=main_menu())

    elif data == "show_settings":
        await event.respond(settings_text(), buttons=main_menu())

    elif data == "logout":
        if user_client is not None:
            try:
                await user_client.log_out()
            except Exception:
                pass
        cfg["session_string"] = ""
        save_config()
        await event.edit("Logged out. Send /start to log in again.")

    elif data == "back_main":
        await event.edit("Control panel:", buttons=main_menu())


@control_client.on(events.NewMessage(pattern=r"/setonline (.+)"))
async def set_online(event):
    if not is_owner(event.sender_id):
        return
    cfg["status_messages"]["online"] = event.pattern_match.group(1)
    save_config()
    await event.respond("Online message updated.", buttons=main_menu())


@control_client.on(events.NewMessage(pattern=r"/setbusy (.+)"))
async def set_busy(event):
    if not is_owner(event.sender_id):
        return
    cfg["status_messages"]["busy"] = event.pattern_match.group(1)
    save_config()
    await event.respond("Busy message updated.", buttons=main_menu())


@control_client.on(events.NewMessage(pattern=r"/addowner (.+)"))
async def add_owner(event):
    if not is_owner(event.sender_id):
        return
    raw = event.pattern_match.group(1).strip()
    try:
        new_id = int(raw)
    except ValueError:
        await event.respond(
            "Send the numeric Telegram user ID (not a username). "
            "They can get it from @userinfobot."
        )
        return
    if new_id in cfg["owner_ids"]:
        await event.respond("That person is already an owner/admin.")
        return
    cfg["owner_ids"].append(new_id)
    save_config()
    await event.respond(f"✅ Added `{new_id}` as an owner/admin. They can now /start this bot too.")


@control_client.on(events.NewMessage(pattern=r"/removeowner (.+)"))
async def remove_owner(event):
    if not is_owner(event.sender_id):
        return
    raw = event.pattern_match.group(1).strip()
    try:
        remove_id = int(raw)
    except ValueError:
        await event.respond("Send the numeric Telegram user ID to remove.")
        return
    if remove_id not in cfg["owner_ids"]:
        await event.respond("That ID isn't an owner/admin.")
        return
    if len(cfg["owner_ids"]) == 1:
        await event.respond("Can't remove the last remaining owner.")
        return
    cfg["owner_ids"].remove(remove_id)
    save_config()
    await event.respond(f"Removed `{remove_id}` from owners/admins.")


@control_client.on(events.NewMessage(pattern="/listowners"))
async def list_owners(event):
    if not is_owner(event.sender_id):
        return
    ids = "\n".join(f"  • `{i}`" for i in cfg["owner_ids"]) or "  (none)"
    await event.respond(f"Current owners/admins:\n{ids}")


@control_client.on(events.NewMessage(pattern=r"/ban (.+)"))
async def ban_user(event):
    if not is_main_owner(event.sender_id):
        return  # only the main owner can ban
    raw = event.pattern_match.group(1).strip()
    try:
        target_id = int(raw)
    except ValueError:
        await event.respond("Send the numeric Telegram user ID to ban.")
        return
    if is_main_owner(target_id):
        await event.respond("Can't ban the main owner.")
        return
    if target_id not in cfg["banned_ids"]:
        cfg["banned_ids"].append(target_id)
    if target_id in cfg["owner_ids"]:
        cfg["owner_ids"].remove(target_id)
    save_config()
    await event.respond(
        f"🚫 Banned `{target_id}` -- they can no longer use the control bot, "
        f"and the userbot will stop auto-replying to them."
    )


@control_client.on(events.NewMessage(pattern=r"/unban (.+)"))
async def unban_user(event):
    if not is_main_owner(event.sender_id):
        return
    raw = event.pattern_match.group(1).strip()
    try:
        target_id = int(raw)
    except ValueError:
        await event.respond("Send the numeric Telegram user ID to unban.")
        return
    if target_id not in cfg["banned_ids"]:
        await event.respond("That ID isn't banned.")
        return
    cfg["banned_ids"].remove(target_id)
    save_config()
    await event.respond(f"✅ Unbanned `{target_id}`.")


@control_client.on(events.NewMessage(pattern=r"/broadcast ([\s\S]+)"))
async def broadcast_message(event):
    if not is_main_owner(event.sender_id):
        return
    text = event.pattern_match.group(1)

    sent_owners = 0
    failed_owners = 0
    for oid in list(cfg["owner_ids"]):
        try:
            await control_client.send_message(oid, text)
            sent_owners += 1
        except Exception:
            failed_owners += 1

    sent_dms = 0
    failed_dms = 0
    if user_client is not None:
        try:
            async for dialog in user_client.iter_dialogs():
                if not dialog.is_user:
                    continue
                try:
                    await user_client.send_message(dialog.id, text)
                    sent_dms += 1
                    await asyncio.sleep(1)  # be gentle, avoid Telegram spam limits
                except Exception:
                    failed_dms += 1
        except Exception:
            log.exception("Broadcast over userbot DMs failed")

    await event.respond(
        f"📢 Broadcast done.\n"
        f"Owners/admins: {sent_owners} sent, {failed_owners} failed.\n"
        f"Userbot DM contacts: {sent_dms} sent, {failed_dms} failed."
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    await control_client.start(bot_token=cfg["bot_token"])
    log.info("Control bot is up.")

    if cfg.get("session_string"):
        ok = await start_user_client()
        if not ok:
            log.warning("Could not resume userbot session; owner will need to /start again to re-login.")

    await control_client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
