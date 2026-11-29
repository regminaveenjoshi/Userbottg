"""
Telegram CONTROL BOT for the Auto-Reply Userbot -- MULTI-USER version
----------------------------------------------------------------------
This is a normal Telegram BOT (made via @BotFather). ANY number of people can
/start it, and EACH person logs in with THEIR OWN api_id, api_hash and phone
number, getting their OWN independent userbot session with their OWN mode /
status / specific-user settings. Nothing is shared between users except the
control bot itself.

Per person, the flow is:
    /start
      -> "Send your API ID"          (from https://my.telegram.org)
      -> "Send your API HASH"
      -> "Send your phone number"    e.g. +91XXXXXXXXXX
      -> "Enter the login code"      (Telegram sends it with spaces between
                                       digits on purpose -- type it exactly
                                       as shown, spaces and all, the bot
                                       strips them automatically)
      -> "Send your 2FA password"    (only if that account has 2FA on)
    -> Logged in! Control panel shown:
         Mode:   Only DM / Only GC / Specific User
         Status: Off / Online / Busy
         Manage specific-user rotation messages (unlimited per user)

Each logged-in account's userbot then auto-replies to ITS OWN incoming
messages according to THAT person's settings only.

First-time setup (before running):
    1. Create a bot with @BotFather, get its BOT TOKEN.
    2. Put BOT_TOKEN into config.json (see config.example.json).
       api_id/api_hash are NOT needed here anymore -- each user supplies
       their own during /start.
    3. Optionally set "main_owner_id" in config.json to your own numeric
       Telegram ID (get it from @userinfobot) to unlock admin powers:
           /ban <numeric_telegram_id>       -- blocks them from the control
                                                bot AND stops their userbot
           /unban <numeric_telegram_id>
           /broadcast <message>              -- sends the message to every
                                                registered user, AND to every
                                                private chat any active
                                                userbot has ever had
           /listusers                        -- lists everyone registered
    4. python3 bot_control.py
"""

import asyncio
import json
import logging
import re
from pathlib import Path

from telethon import TelegramClient, events, Button
from telethon.extensions import markdown as tl_markdown
from telethon.sessions import StringSession
from telethon.tl.types import MessageEntityCustomEmoji
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    FloodWaitError,
)

# Telethon's surrogate-pair helpers moved around across versions -- try both
# known locations so this never hard-crashes the whole bot at import time.
try:
    from telethon import helpers as _tl_helpers
    _add_surrogate = _tl_helpers.add_surrogate
    _del_surrogate = _tl_helpers.del_surrogate
except AttributeError:
    from telethon.utils import add_surrogate as _add_surrogate, del_surrogate as _del_surrogate

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("control-bot")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
WELCOME_BANNER = BASE_DIR / "assets" / "welcome_banner.png"

DEFAULT_USER_SETTINGS = {
    "api_id": 0,
    "api_hash": "",
    "phone": "",
    "session_string": "",
    "mode": "dm",
    "status": "off",
    "status_messages": {
        "online": "Hey! I'm online right now, will reply properly soon.",
        "busy": "I'm busy at the moment, will get back to you later.",
        "always": "Hey, thanks for the message — I reply to everything automatically!",
    },
    "gc_reply_only_on_mention": True,
    "specific_users": {},
}

DEFAULT_CONFIG = {
    "bot_token": "",
    "main_owner_id": 0,
    "banned_ids": [],
    "users": {},  # keyed by str(telegram_user_id) -> DEFAULT_USER_SETTINGS-shaped dict
}


def load_config():
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        merged.update({k: v for k, v in data.items() if k != "users"})
        merged["users"] = data.get("users", {})

        # --- migrate from the old single-account config shape, if present ---
        if "session_string" in data and data.get("session_string"):
            legacy_owner_ids = data.get("owner_ids") or (
                [data["owner_id"]] if data.get("owner_id") else []
            )
            legacy_owner = str(legacy_owner_ids[0]) if legacy_owner_ids else "legacy"
            if legacy_owner not in merged["users"]:
                legacy_entry = json.loads(json.dumps(DEFAULT_USER_SETTINGS))
                legacy_entry.update(
                    {
                        "api_id": data.get("api_id", 0),
                        "api_hash": data.get("api_hash", ""),
                        "session_string": data.get("session_string", ""),
                        "mode": data.get("mode", "dm"),
                        "status": data.get("status", "off"),
                        "status_messages": data.get(
                            "status_messages", DEFAULT_USER_SETTINGS["status_messages"]
                        ),
                        "gc_reply_only_on_mention": data.get(
                            "gc_reply_only_on_mention", True
                        ),
                        "specific_users": data.get("specific_users", {}),
                    }
                )
                merged["users"][legacy_owner] = legacy_entry
                log.info("Migrated legacy single-account config to users['%s']", legacy_owner)

        return merged
    raise FileNotFoundError(
        "config.json not found. Copy config.example.json to config.json and "
        "fill in bot_token first."
    )


def save_config():
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def user_cfg(owner_id: int) -> dict:
    key = str(owner_id)
    if key not in cfg["users"]:
        cfg["users"][key] = json.loads(json.dumps(DEFAULT_USER_SETTINGS))
        return cfg["users"][key]
    # backfill any fields added in later versions so old saved users don't
    # crash on a missing key (e.g. the new "always" status message)
    entry = cfg["users"][key]
    for k, v in DEFAULT_USER_SETTINGS.items():
        if k not in entry:
            entry[k] = json.loads(json.dumps(v))
    for k, v in DEFAULT_USER_SETTINGS["status_messages"].items():
        entry["status_messages"].setdefault(k, v)
    return entry


cfg = load_config()

if not cfg["bot_token"]:
    raise SystemExit("Please fill bot_token in config.json before running.")

# The CONTROL bot itself (the one logging in with bot_token) still needs
# *some* api_id/api_hash pair to talk to Telegram's servers -- this is
# separate from each user's OWN api_id/api_hash, which they type in during
# /start and which is what their personal userbot actually uses. You can
# set your own pair via "control_api_id"/"control_api_hash" in config.json;
# otherwise this falls back to Telegram Desktop's long-public API
# credentials, which are commonly used for bot-only logins like this one.
CONTROL_API_ID = cfg.get("control_api_id") or 2040
CONTROL_API_HASH = cfg.get("control_api_hash") or "b18441a1ff607e10a989891a5462e627"
control_client = TelegramClient("control_bot_session", CONTROL_API_ID, CONTROL_API_HASH)

user_clients: dict[int, TelegramClient] = {}  # owner_id -> their userbot client

# Per-user conversation state during login / specific-user message entry
STATES: dict[int, dict] = {}


def get_state(owner_id: int) -> dict:
    if owner_id not in STATES:
        STATES[owner_id] = {
            "step": "idle",
            "api_id": None,
            "api_hash": None,
            "phone": None,
            "phone_code_hash": None,
            "pending_specific_key": None,
            "temp_client": None,
        }
    return STATES[owner_id]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_banned(sender_id: int) -> bool:
    return sender_id in cfg.get("banned_ids", [])


def is_main_owner(sender_id: int) -> bool:
    return bool(cfg.get("main_owner_id")) and sender_id == cfg["main_owner_id"]


OWNER_SUPPORT_URL = "https://t.me/darkwavenv"
DIVIDER = "✨━━━━━━━━━━━━━━━✨"

# Telegram Premium custom emoji IDs (found via a "Premium Emoji ID" lookup
# bot). These ONLY render inside normal message text/captions -- sending
# them needs a real MessageEntityCustomEmoji entity (built below in
# render_with_emojis), not plain markdown. Telegram's Bot API has no way to
# put custom emoji, or any custom colour, on an inline keyboard BUTTON
# itself (plain text only, theme-controlled colour only -- that's a hard
# platform limit, not something any bot can change).
PREMIUM_EMOJI = {
    "key": ("🗝", "5278573677900752088"),
    "heart_gear": ("💞", "5267334530171169409"),
    "chart": ("📊", "6093382540784046658"),
    "crown": ("👑", "6228633783944355423"),
    "circle": ("⚪", "5240072014806407027"),
}

_EMOJI_TOKEN_RE = re.compile(r"⟦(\w+)⟧")


def pe(name: str) -> str:
    """Drops a placeholder token for a premium emoji into markdown text.
    Must be rendered via render_with_emojis() before sending -- never use
    this inside a Button label (buttons can't carry custom emoji at all)."""
    return f"⟦{name}⟧"


def render_with_emojis(md_text: str):
    """Parses **bold**/_italic_/etc markdown AND our ⟦name⟧ premium-emoji
    tokens into plain text + real Telegram message entities, correctly
    handling UTF-16 offsets (emoji are outside the Basic Multilingual Plane
    and take 2 UTF-16 units each, unlike most letters). Never raises -- on
    any unexpected error it falls back to plain text with normal fallback
    emoji so a rendering bug can never crash a reply."""
    try:
        plain, entities = tl_markdown.parse(md_text)
        entities = list(entities)
        surrogate = _add_surrogate(plain)

        while True:
            m = _EMOJI_TOKEN_RE.search(surrogate)
            if not m:
                break
            name = m.group(1)
            start, end = m.start(), m.end()
            fallback, doc_id = PREMIUM_EMOJI[name]
            fb_surrogate = _add_surrogate(fallback)
            fb_len = len(fb_surrogate)
            delta = fb_len - (end - start)

            for e in entities:
                if e.offset >= end:
                    e.offset += delta
                elif e.offset + e.length > start:
                    e.length += delta  # token sits inside another entity's span

            entities.append(MessageEntityCustomEmoji(offset=start, length=fb_len, document_id=int(doc_id)))
            surrogate = surrogate[:start] + fb_surrogate + surrogate[end:]

        return _del_surrogate(surrogate), entities
    except Exception:
        log.exception("render_with_emojis failed, falling back to plain markdown-stripped text")
        simple = _EMOJI_TOKEN_RE.sub(lambda m: PREMIUM_EMOJI[m.group(1)][0], md_text)
        simple = simple.replace("**", "")
        return simple, []


def classy_title(text: str) -> str:
    return f"{DIVIDER}\n{pe('crown')} **{text.upper()}** {pe('crown')}\n{DIVIDER}"


def welcome_menu(owner_id: int):
    uc = user_cfg(owner_id)
    logged_in = bool(uc.get("session_string"))
    login_label = "⚙️ CONTROL PANEL ✨" if logged_in else "🔑 LOGIN ✨"
    return [
        [
            Button.inline(login_label, b"menu_login"),
            Button.inline("📊 STATUS ✨", b"menu_status"),
        ],
        [Button.inline("❓ HELP ✨", b"menu_help")],
        [
            Button.url("👑 OWNER ✨", OWNER_SUPPORT_URL),
            Button.url("🛟 SUPPORT ✨", OWNER_SUPPORT_URL),
        ],
    ]


HELP_TEXT = (
    f"{classy_title('How this works')}\n\n"
    "**1️⃣ Login**\n"
    "Press **LOGIN** and follow the steps (your own API ID, API HASH, "
    "phone number, login code, 2FA password if you have one) — this logs "
    "in your account as your own userbot.\n\n"
    "**2️⃣ Mode**\n"
    "   💬 **Only DM** — auto-reply only in private chats\n"
    "   👥 **Only GC** — auto-reply only in groups (when mentioned/replied to)\n"
    "   🎯 **Specific user** — a chosen person gets your rotation messages in "
    "both group chats and private DMs, one after another in a loop, and can "
    "optionally be @tagged in every reply\n\n"
    "**3️⃣ Status**\n"
    "   ⭕ **Off** — auto-reply disabled\n"
    "   🟢 **On** — your \"online\" message\n"
    "   🌙 **Busy** — your \"busy\" message\n"
    "   ⚡ **Always** — replies to every message, every time, even in groups "
    "without being mentioned\n"
    "(specific-user rotation always works, regardless of status)\n\n"
    "Press **STATUS** any time to see your current settings, or "
    "**CONTROL PANEL** to change them."
)


def main_menu(owner_id: int):
    uc = user_cfg(owner_id)
    mode = uc["mode"]
    status = uc["status"]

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
            Button.inline(mark("On", status == "online"), b"status_online"),
        ],
        [
            Button.inline(mark("Busy", status == "busy"), b"status_busy"),
            Button.inline(mark("Always", status == "always"), b"status_always"),
        ],
        [Button.inline("✏️ Edit On/Busy/Always messages", b"edit_messages")],
        [Button.inline("👤 Manage specific-user rotation", b"manage_specific")],
        [Button.inline("ℹ️ Show current settings", b"show_settings")],
        [Button.inline("🚪 Logout my userbot", b"logout")],
        [Button.inline("⬅️ Back", b"back_welcome")],
    ]


def settings_text(owner_id: int):
    uc = user_cfg(owner_id)
    su = uc["specific_users"]
    su_lines = "\n".join(
        f"  • {k}: {len(v.get('messages', []))} messages"
        + (" 🏷️ tagged" if v.get("tag_user") else "")
        for k, v in su.items()
    ) or "  (none yet)"
    return (
        f"{classy_title('Your settings')}\n\n"
        f"🎛️ Mode: `{uc['mode']}`\n"
        f"🔆 Status: `{uc['status']}`\n"
        f"🟢 On message: {uc['status_messages'].get('online','')}\n"
        f"🌙 Busy message: {uc['status_messages'].get('busy','')}\n"
        f"⚡ Always message: {uc['status_messages'].get('always','')}\n"
        f"👥 GC reply only on mention: `{uc['gc_reply_only_on_mention']}`\n\n"
        f"🎯 Specific users:\n{su_lines}"
    )


_QUOTE_PAIRS = {'"': '"', "“": "”", "'": "'", "‘": "’"}


def _is_quoted(line: str) -> bool:
    return len(line) >= 2 and line[0] in _QUOTE_PAIRS and line[-1] == _QUOTE_PAIRS[line[0]]


def _strip_quotes(line: str) -> str:
    return line[1:-1].strip()


def parse_bulk_messages(text: str) -> list:
    """Lets someone bulk-add rotation messages in one go by pasting several
    quoted lines, e.g.:
        "Haahhaah"
        "Abcd"
        "Hejeh"
    -> 3 separate messages. A single unquoted message (even multi-line) is
    kept exactly as-is, so the old one-message-at-a-time workflow still
    works unchanged."""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if lines and all(_is_quoted(ln) for ln in lines):
        return [_strip_quotes(ln) for ln in lines]
    return [text]


# ---------------------------------------------------------------------------
# Userbot (one per logged-in person) -- the account that actually auto-replies
# ---------------------------------------------------------------------------

async def resolve_specific_key(owner_id, event):
    uc = user_cfg(owner_id)
    sender = await event.get_sender()
    if sender is None:
        return None
    candidates = set()
    username = getattr(sender, "username", None)
    if username:
        candidates.add(username.lower())
    sid = getattr(sender, "id", None)
    if sid is not None:
        candidates.add(str(sid))
    for key in uc["specific_users"]:
        if key.lower().lstrip("@") in candidates or key in candidates:
            return key
    return None


async def send_specific_reply(owner_id, event, key):
    uc = user_cfg(owner_id)
    entry = uc["specific_users"][key]
    messages = entry.get("messages", [])
    if not messages:
        return
    last_index = entry.get("last_index", -1)
    next_index = (last_index + 1) % len(messages)
    entry["last_index"] = next_index
    save_config()

    text = messages[next_index]
    if entry.get("tag_user"):
        try:
            sender = await event.get_sender()
            name = (getattr(sender, "first_name", None) or getattr(sender, "username", None) or "there")
            mention = f"[{name}](tg://user?id={sender.id})"
            text = f"{mention} {text}"
            await event.reply(text, parse_mode="md")
            return
        except Exception:
            log.exception("Tagging failed for owner %s, key %s -- sending plain reply", owner_id, key)
    await event.reply(text)


def make_userbot_handler(owner_id: int):
    """Each logged-in user's client gets its own handler closure, so every
    person's auto-reply uses ONLY their own settings."""

    async def handler(event):
        if event.out:
            return
        if event.sender_id is not None and is_banned(event.sender_id):
            return
        try:
            specific_key = await resolve_specific_key(owner_id, event)
            if specific_key is not None:
                await send_specific_reply(owner_id, event, specific_key)
                return

            uc = user_cfg(owner_id)
            mode = uc["mode"]
            status = uc["status"]
            if status == "off":
                return
            reply_text = uc["status_messages"].get(status)
            if not reply_text:
                return

            client = user_clients.get(owner_id)
            if mode == "dm" and event.is_private:
                await event.reply(reply_text)
            elif mode == "gc" and event.is_group and client is not None:
                # "always" status replies to every single group message, no
                # mention/reply needed -- every other status respects the
                # mention-only setting so the userbot doesn't spam the group
                if status != "always" and uc.get("gc_reply_only_on_mention", True):
                    me = await client.get_me()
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
            log.exception("Error in userbot auto-reply handler for owner %s", owner_id)

    return handler


async def start_user_client_from_session(owner_id: int) -> bool:
    """Reconnect a previously logged-in user's client on process startup."""
    uc = user_cfg(owner_id)
    if not uc.get("session_string") or not uc.get("api_id") or not uc.get("api_hash"):
        return False
    client = TelegramClient(StringSession(uc["session_string"]), uc["api_id"], uc["api_hash"])
    await client.connect()
    if not await client.is_user_authorized():
        log.warning("Saved session for %s is no longer authorized.", owner_id)
        return False
    client.add_event_handler(make_userbot_handler(owner_id), events.NewMessage(incoming=True))
    user_clients[owner_id] = client
    log.info("Resumed userbot for owner %s", owner_id)
    return True


# ---------------------------------------------------------------------------
# Control bot: /start and the per-user login conversation
# ---------------------------------------------------------------------------

async def send_panel(event, text: str, buttons, edit: bool = False):
    """Sends (or edits) a control-panel-style message with the branded
    banner image attached, so every main screen (welcome, control panel,
    status, help) looks consistent. Editing an existing photo message just
    updates its caption/buttons and keeps the photo -- only a brand-new
    message needs the file attached again. Renders real premium-emoji
    entities (not just markdown) so they actually show as custom emoji."""
    plain, entities = render_with_emojis(text)
    try:
        if edit:
            await event.edit(plain, buttons=buttons, formatting_entities=entities)
            return
        if WELCOME_BANNER.exists():
            await event.respond(file=str(WELCOME_BANNER), message=plain, buttons=buttons, formatting_entities=entities)
        else:
            await event.respond(plain, buttons=buttons, formatting_entities=entities)
    except Exception:
        log.exception("send_panel failed, falling back to plain text")
        await event.respond(plain, buttons=buttons, formatting_entities=entities)


@control_client.on(events.NewMessage(pattern="/start"))
async def start_cmd(event):
    owner_id = event.sender_id
    if is_banned(owner_id):
        return

    if user_cfg(owner_id).get("session_string") and owner_id not in user_clients:
        await start_user_client_from_session(owner_id)

    caption = (
        f"{classy_title('Welcome')}\n\n"
        "✨ Your personal Telegram auto-reply assistant ✨\n"
        "Your own account. Your own rules. Always on."
    )
    await send_panel(event, caption, welcome_menu(owner_id))


async def begin_login_flow(event, owner_id: int):
    state = get_state(owner_id)
    state["step"] = "awaiting_api_id"
    await event.respond(
        "👋 Let's set up YOUR OWN userbot (your own Telegram account will "
        "auto-reply, using your own settings).\n\n"
        "Step 1/3 — Get your API ID & API HASH from "
        "https://my.telegram.org (log in -> API development tools -> "
        "create an app).\n\n"
        "Send your **API ID** (just the number):"
    )


@control_client.on(events.NewMessage())
async def text_router(event):
    if event.message.text and event.message.text.startswith("/"):
        return  # commands are handled by their own pattern handlers
    if not event.is_private:
        return

    owner_id = event.sender_id
    if is_banned(owner_id):
        return

    state = get_state(owner_id)
    step = state["step"]
    text = (event.message.text or "").strip()

    if step == "awaiting_api_id":
        if not text.isdigit():
            await event.respond("That doesn't look like a number. Send just your API ID, digits only:")
            return
        state["api_id"] = int(text)
        state["step"] = "awaiting_api_hash"
        await event.respond("Step 2/3 — Send your **API HASH**:")

    elif step == "awaiting_api_hash":
        state["api_hash"] = text
        state["step"] = "awaiting_phone"
        await event.respond(
            "Step 3/3 — Send your phone number with country code, e.g. `+91XXXXXXXXXX`"
        )

    elif step == "awaiting_phone":
        cleaned_phone = re.sub(r"[^\d+]", "", text)
        await do_send_code(event, cleaned_phone)

    elif step == "awaiting_code":
        # Telegram's own OTP message shows the code with spaces between
        # digits (e.g. "4 2 7 4 8") to stop it being auto-read/forwarded by
        # bots -- it also auto-invalidates a code typed WITHOUT spaces when
        # sent straight to a bot. So: type it WITH spaces, exactly as shown.
        cleaned_code = re.sub(r"\D", "", text)
        if not cleaned_code:
            await event.respond("That doesn't look like a code. Send just the digits Telegram sent you (spaces are fine):")
            return
        await do_sign_in_code(event, cleaned_code)

    elif step == "awaiting_password":
        await do_sign_in_password(event, text)  # password kept exactly as typed

    elif step == "awaiting_specific_key":
        state["pending_specific_key"] = text.lstrip("@")
        state["step"] = "awaiting_specific_messages"
        uc = user_cfg(owner_id)
        su = uc["specific_users"].get(state["pending_specific_key"], {"messages": []})
        existing_count = len(su.get("messages", []))
        await event.respond(
            f"Now send the messages for **{state['pending_specific_key']}**.\n\n"
            f"Send ONE message to add it as a single reply, or paste several "
            f"QUOTED lines at once to bulk-add them (up to 100+), e.g.:\n\n"
            f'"Haahhaah"\n"Abcd"\n"Hejeh"\n\n'
            f"...becomes 3 separate rotation messages. Send `done` when finished "
            f"({existing_count} already saved, no limit)."
        )

    elif step == "awaiting_specific_messages":
        if text.lower() == "done":
            state["step"] = "idle"
            key = state["pending_specific_key"]
            uc = user_cfg(owner_id)
            count = len(uc["specific_users"].get(key, {}).get("messages", []))
            await event.respond(f"Saved {count} messages for **{key}**.", buttons=main_menu(owner_id))
            state["pending_specific_key"] = None
            return
        key = state["pending_specific_key"]
        uc = user_cfg(owner_id)
        entry = uc["specific_users"].setdefault(key, {"messages": [], "last_index": -1})
        new_messages = parse_bulk_messages(text)
        entry["messages"].extend(new_messages)
        save_config()
        await event.respond(
            f"Added {len(new_messages)} message(s) (total {len(entry['messages'])} so far). "
            f"Send more or `done`."
        )


async def do_send_code(event, phone):
    owner_id = event.sender_id
    state = get_state(owner_id)
    try:
        temp_client = TelegramClient(StringSession(), state["api_id"], state["api_hash"])
        await temp_client.connect()
        sent = await temp_client.send_code_request(phone)
        state["temp_client"] = temp_client
        state["phone"] = phone
        state["phone_code_hash"] = sent.phone_code_hash
        state["step"] = "awaiting_code"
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
        log.exception("send_code_request failed for owner %s", owner_id)
        await event.respond("Something went wrong sending the code. Check your API ID/HASH and try /start again.")


async def do_sign_in_code(event, code):
    owner_id = event.sender_id
    state = get_state(owner_id)
    temp_client = state["temp_client"]
    try:
        await temp_client.sign_in(phone=state["phone"], code=code, phone_code_hash=state["phone_code_hash"])
        await finish_login(event)
    except SessionPasswordNeededError:
        state["step"] = "awaiting_password"
        await event.respond("🔒 Your account has 2FA enabled. Send your password:")
    except PhoneCodeInvalidError:
        await event.respond("Wrong code, try again (remember: with spaces between digits):")
    except Exception:
        log.exception("sign_in with code failed for owner %s", owner_id)
        await event.respond("Login failed. Try /start again.")


async def do_sign_in_password(event, password):
    owner_id = event.sender_id
    state = get_state(owner_id)
    try:
        await state["temp_client"].sign_in(password=password)
        await finish_login(event)
    except Exception:
        log.exception("sign_in with password failed for owner %s", owner_id)
        await event.respond("Wrong password or login failed. Try again, or /start to restart.")


async def finish_login(event):
    owner_id = event.sender_id
    state = get_state(owner_id)
    temp_client = state["temp_client"]

    uc = user_cfg(owner_id)
    uc["api_id"] = state["api_id"]
    uc["api_hash"] = state["api_hash"]
    uc["phone"] = state["phone"]
    uc["session_string"] = temp_client.session.save()
    save_config()

    temp_client.add_event_handler(make_userbot_handler(owner_id), events.NewMessage(incoming=True))
    user_clients[owner_id] = temp_client

    state["step"] = "idle"
    state["temp_client"] = None

    me = await temp_client.get_me()
    await send_panel(
        event,
        f"{classy_title('Logged In')}\n\n"
        f"✅ Logged in as **{me.first_name}**! Your userbot is now running "
        f"(only for YOUR account, with YOUR own settings).\n\nPick your settings below:",
        main_menu(owner_id),
    )


# ---------------------------------------------------------------------------
# Control bot: button callbacks (always act on the clicking user's OWN config)
# ---------------------------------------------------------------------------

@control_client.on(events.CallbackQuery())
async def callback_router(event):
    owner_id = event.sender_id
    if is_banned(owner_id):
        return
    data = event.data.decode()
    uc = user_cfg(owner_id)

    if data == "menu_login":
        if uc.get("session_string"):
            if owner_id not in user_clients:
                await start_user_client_from_session(owner_id)
            await event.edit("Your control panel:", buttons=main_menu(owner_id))
        else:
            await begin_login_flow(event, owner_id)

    elif data == "menu_status":
        if uc.get("session_string"):
            await send_panel(event, settings_text(owner_id), welcome_menu(owner_id))
        else:
            await send_panel(
                event,
                "You're not logged in yet. Press **LOGIN** to set up your userbot.",
                welcome_menu(owner_id),
            )

    elif data == "menu_help":
        await send_panel(event, HELP_TEXT, welcome_menu(owner_id))

    elif data == "back_welcome":
        await event.edit("Main menu:", buttons=welcome_menu(owner_id))

    elif data.startswith("mode_"):
        uc["mode"] = data.split("_", 1)[1]
        save_config()
        await event.edit(f"Mode set to **{uc['mode']}**.", buttons=main_menu(owner_id))

    elif data.startswith("status_"):
        uc["status"] = data.split("_", 1)[1]
        save_config()
        await event.edit(f"Status set to **{uc['status']}**.", buttons=main_menu(owner_id))

    elif data == "edit_messages":
        await event.respond(
            "To change your Online message, send:\n`/setonline your message here`\n\n"
            "To change your Busy message, send:\n`/setbusy your message here`"
        )

    elif data == "manage_specific":
        su = uc["specific_users"]
        buttons = [[Button.inline(f"✏️ {k}", f"edit_su_{k}".encode())] for k in su]
        buttons.append([Button.inline("➕ Add new user", b"add_su")])
        buttons.append([Button.inline("⬅️ Back", b"back_main")])
        await event.edit("Your specific-user rotation list:", buttons=buttons)

    elif data == "add_su":
        get_state(owner_id)["step"] = "awaiting_specific_key"
        await event.respond("Send the username (without @) or numeric user ID of the person:")

    elif data.startswith("edit_su_"):
        key = data.split("edit_su_", 1)[1]
        entry = uc["specific_users"].get(key, {})
        tag_on = entry.get("tag_user", False)
        buttons = [
            [Button.inline("➕ Add more messages", f"addmsg_{key}".encode())],
            [Button.inline(f"🏷️ Tag user when replying: {'ON ✅' if tag_on else 'OFF'}", f"toggletag_{key}".encode())],
            [Button.inline("🗑️ Remove this user", f"delsu_{key}".encode())],
            [Button.inline("⬅️ Back", b"manage_specific")],
        ]
        count = len(entry.get("messages", []))
        await event.edit(f"**{key}** — {count} messages saved.", buttons=buttons)

    elif data.startswith("addmsg_"):
        key = data.split("addmsg_", 1)[1]
        state = get_state(owner_id)
        state["pending_specific_key"] = key
        state["step"] = "awaiting_specific_messages"
        await event.respond(
            f"Send messages for **{key}**.\n\n"
            f"Send ONE message to add it as a single reply, or paste several "
            f"QUOTED lines at once to bulk-add them (up to 100+), e.g.:\n\n"
            f'"Haahhaah"\n"Abcd"\n"Hejeh"\n\n'
            f"...becomes 3 separate rotation messages. Send `done` when finished."
        )

    elif data.startswith("toggletag_"):
        key = data.split("toggletag_", 1)[1]
        entry = uc["specific_users"].setdefault(key, {"messages": [], "last_index": -1})
        entry["tag_user"] = not entry.get("tag_user", False)
        save_config()
        tag_on = entry["tag_user"]
        buttons = [
            [Button.inline("➕ Add more messages", f"addmsg_{key}".encode())],
            [Button.inline(f"🏷️ Tag user when replying: {'ON ✅' if tag_on else 'OFF'}", f"toggletag_{key}".encode())],
            [Button.inline("🗑️ Remove this user", f"delsu_{key}".encode())],
            [Button.inline("⬅️ Back", b"manage_specific")],
        ]
        count = len(entry.get("messages", []))
        await event.edit(f"**{key}** — {count} messages saved.", buttons=buttons)

    elif data.startswith("delsu_"):
        key = data.split("delsu_", 1)[1]
        uc["specific_users"].pop(key, None)
        save_config()
        await event.edit(f"Removed **{key}**.", buttons=main_menu(owner_id))

    elif data == "show_settings":
        await send_panel(event, settings_text(owner_id), main_menu(owner_id))

    elif data == "logout":
        client = user_clients.pop(owner_id, None)
        if client is not None:
            try:
                await client.log_out()
            except Exception:
                pass
        uc["session_string"] = ""
        save_config()
        await event.edit("Logged out. Send /start to log in again.")

    elif data == "back_main":
        await event.edit("Control panel:", buttons=main_menu(owner_id))


@control_client.on(events.NewMessage(pattern=r"/setonline (.+)"))
async def set_online(event):
    if is_banned(event.sender_id):
        return
    uc = user_cfg(event.sender_id)
    uc["status_messages"]["online"] = event.pattern_match.group(1)
    save_config()
    await event.respond("Online message updated.", buttons=main_menu(event.sender_id))


@control_client.on(events.NewMessage(pattern=r"/setbusy (.+)"))
async def set_busy(event):
    if is_banned(event.sender_id):
        return
    uc = user_cfg(event.sender_id)
    uc["status_messages"]["busy"] = event.pattern_match.group(1)
    save_config()
    await event.respond("Busy message updated.", buttons=main_menu(event.sender_id))


# ---------------------------------------------------------------------------
# Main-owner-only admin commands
# ---------------------------------------------------------------------------

@control_client.on(events.NewMessage(pattern=r"/ban (.+)"))
async def ban_user(event):
    if not is_main_owner(event.sender_id):
        return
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
    client = user_clients.pop(target_id, None)
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
    save_config()
    await event.respond(
        f"🚫 Banned `{target_id}` — they can no longer use the control bot, "
        f"and their userbot (if any) has been stopped."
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
    await event.respond(f"✅ Unbanned `{target_id}`. They can /start again.")


@control_client.on(events.NewMessage(pattern="/listusers"))
async def list_users(event):
    if not is_main_owner(event.sender_id):
        return
    lines = []
    for uid, uc in cfg["users"].items():
        status = "logged in" if uc.get("session_string") else "not logged in"
        banned = " (BANNED)" if int(uid) in cfg["banned_ids"] else ""
        lines.append(f"  • `{uid}` — {status}{banned}")
    await event.respond("Registered users:\n" + ("\n".join(lines) or "  (none)"))


@control_client.on(events.NewMessage(pattern=r"/broadcast ([\s\S]+)"))
async def broadcast_message(event):
    if not is_main_owner(event.sender_id):
        return
    text = event.pattern_match.group(1)

    sent_users = 0
    failed_users = 0
    for uid in list(cfg["users"].keys()):
        try:
            await control_client.send_message(int(uid), text)
            sent_users += 1
        except Exception:
            failed_users += 1

    sent_dms = 0
    failed_dms = 0
    for client in list(user_clients.values()):
        try:
            async for dialog in client.iter_dialogs():
                if not dialog.is_user:
                    continue
                try:
                    await client.send_message(dialog.id, text)
                    sent_dms += 1
                    await asyncio.sleep(1)  # be gentle, avoid Telegram spam limits
                except Exception:
                    failed_dms += 1
        except Exception:
            log.exception("Broadcast over one userbot's DMs failed")

    await event.respond(
        f"📢 Broadcast done.\n"
        f"Registered users: {sent_users} sent, {failed_users} failed.\n"
        f"Userbot DM contacts: {sent_dms} sent, {failed_dms} failed."
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def install_loop_exception_handler(loop):
    """Stop a single background task's exception (e.g. a network hiccup on
    one user's userbot) from ever taking down the whole process."""

    def handler(loop, context):
        exc = context.get("exception")
        log.error("Unhandled asyncio error (ignored, process keeps running): %s", context.get("message"), exc_info=exc)

    loop.set_exception_handler(handler)


async def run_once():
    await control_client.start(bot_token=cfg["bot_token"])
    log.info("Control bot is up.")

    for uid_str in list(cfg["users"].keys()):
        try:
            await start_user_client_from_session(int(uid_str))
        except Exception:
            log.exception("Failed to resume userbot for %s (will stay logged out until they /start again)", uid_str)

    await control_client.run_until_disconnected()


async def main():
    """Outer safety net: if something unexpected still kills the control
    bot's connection, log it and reconnect instead of exiting the process
    (systemd's Restart=on-failure is the second safety net on top of this)."""
    loop = asyncio.get_running_loop()
    install_loop_exception_handler(loop)

    backoff = 5
    while True:
        try:
            await run_once()
            break  # run_until_disconnected() returned normally -> clean shutdown
        except KeyboardInterrupt:
            raise
        except Exception:
            log.exception("Control bot crashed, restarting in %ss...", backoff)
            try:
                await control_client.disconnect()
            except Exception:
                pass
            user_clients.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    asyncio.run(main())
