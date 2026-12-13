import httpx
from datetime import datetime

_callbacks = {}


def init_bot(get_admin_db, get_db_conn, get_setting, get_credits, send_tg_msg_async, get_remote_table):
    _callbacks['get_admin_db'] = get_admin_db
    _callbacks['get_db_conn'] = get_db_conn
    _callbacks['get_setting'] = get_setting
    _callbacks['get_credits'] = get_credits
    _callbacks['send_tg_msg_async'] = send_tg_msg_async
    _callbacks['get_remote_table'] = get_remote_table


async def send_tg_with_keyboard(bot_token, chat_id, text, reply_markup):
    if not bot_token or not chat_id: return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_markup": reply_markup},
                timeout=60.0
            )
    except Exception as e:
        print(f"❌ TG SEND ERROR: {e}")


async def answer_callback(bot_token, callback_id):
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery",
                json={"callback_query_id": callback_id},
                timeout=10.0
            )
    except: pass


def get_buttons():
    return {
        "inline_keyboard": [
            [
                {"text": "🆔 ID", "callback_data": "search_id"},
                {"text": "👤 Username", "callback_data": "search_username"}
            ],
            [
                {"text": "📞 Phone", "callback_data": "search_phone"},
                {"text": "📧 Email", "callback_data": "search_email"}
            ]
        ]
    }


# Remote DB columns (from new schema)
REMOTE_COLUMNS = (
    "id, username, name, phone, email, address, biography, "
    "nbFollowers, nbFollowings, nbPosts, pro, private, langue, "
    "city, genre, localisation, scriptGenrePasse, usedScript4, "
    "age, grande_ville_id, lastUpdate, source"
)


def format_result(r):
    def g(k, maxlen=None):
        v = r.get(k)
        if v is None: return "-"
        s = str(v).strip()
        if not s: return "-"
        if maxlen and len(s) > maxlen:
            return s[:maxlen] + "…"
        return s

    return (
        f"🆔 <b>ID:</b> <code>{g('id')}</code>\n"
        f"👤 <b>Username:</b> @{g('username')}\n"
        f"📛 <b>Name:</b> {g('name')}\n"
        f"📞 <b>Phone:</b> <code>{g('phone')}</code>\n"
        f"📧 <b>Email:</b> {g('email')}\n"
        f"🎂 <b>Age:</b> {g('age')}\n"
        f"🏙️ <b>City:</b> {g('city')}\n"
        f"🌍 <b>Localisation:</b> {g('localisation')}\n"
        f"📍 <b>Address:</b> {g('address', 80)}\n"
        f"📝 <b>Bio:</b> {g('biography', 120)}\n"
        f"🎭 <b>Genre:</b> {g('genre')}\n"
        f"🗣️ <b>Langue:</b> {g('langue')}\n"
        f"👥 <b>Followers:</b> {g('nbFollowers')} | <b>Following:</b> {g('nbFollowings')}\n"
        f"📸 <b>Posts:</b> {g('nbPosts')}\n"
        f"⭐ <b>Pro:</b> {g('pro')} | 🔒 <b>Private:</b> {g('private')}\n"
        f"🏙️ <b>Grande Ville:</b> {g('grande_ville_id')}\n"
        f"📜 <b>Script Genre Passe:</b> {g('scriptGenrePasse', 60)}\n"
        f"🎬 <b>Used Script4:</b> {g('usedScript4', 60)}\n"
        f"🔖 <b>Source:</b> {g('source')}\n"
        f"🕒 <b>Last Update:</b> {g('lastUpdate')}\n"
    )


async def handle_webhook(bot_token, data):
    bot_token = bot_token.strip()
    get_admin_db = _callbacks['get_admin_db']
    get_db_conn = _callbacks['get_db_conn']
    get_setting = _callbacks['get_setting']
    get_credits = _callbacks['get_credits']
    send_msg = _callbacks['send_tg_msg_async']
    get_remote_table = _callbacks['get_remote_table']

    # Check bot is active
    conn = get_admin_db(); c = conn.cursor()
    c.execute("SELECT is_active FROM bots WHERE bot_token = %s", (bot_token,))
    bot_row = c.fetchone()
    if not bot_row or bot_row[0] == 0:
        c.close(); conn.close()
        return {"status": "bot disabled"}

    # ==================== BUTTON CLICK ====================
    if "callback_query" in data:
        callback = data["callback_query"]
        chat_id = str(callback["message"]["chat"]["id"])
        callback_id = callback["id"]
        cb_data = callback.get("data", "")

        await answer_callback(bot_token, callback_id)

        c.execute("SELECT api_key FROM bot_users WHERE telegram_id = %s AND bot_token = %s", (chat_id, bot_token))
        user_row = c.fetchone()
        if not user_row or not user_row[0]:
            await send_msg(bot_token, chat_id, "❌ Please login first. Send /start")
            c.close(); conn.close()
            return {"ok": True}

        mode_map = {
            "search_id":       ("id",       "🆔 Send me an <b>ID</b> to search."),
            "search_username": ("username", "👤 Send me a <b>Username</b> to search."),
            "search_phone":    ("phone",    "📞 Send me a <b>Phone Number</b> to search."),
            "search_email":    ("email",    "📧 Send me an <b>Email</b> to search."),
        }
        if cb_data in mode_map:
            mode, msg = mode_map[cb_data]
            c.execute("UPDATE bot_users SET search_mode = %s WHERE telegram_id = %s AND bot_token = %s",
                      (mode, chat_id, bot_token))
            conn.commit()
            await send_msg(bot_token, chat_id, msg)

        c.close(); conn.close()
        return {"ok": True}

    # ==================== TEXT MESSAGE ====================
    if "message" not in data or "text" not in data["message"]:
        return {"ok": True}

    chat_id = str(data["message"]["chat"]["id"])
    text = data["message"]["text"].strip()
    tg_username = data["message"]["from"].get("username", "Unknown")

    c.execute("SELECT is_blocked, api_key, search_mode FROM bot_users WHERE telegram_id = %s AND bot_token = %s",
              (chat_id, bot_token))
    user_row = c.fetchone()

    if user_row and user_row[0] == 1:
        await send_msg(bot_token, chat_id, "🚫 You are blocked by Admin.")
        c.close(); conn.close()
        return {"ok": True}

    # /start
    if text.startswith("/start"):
        if user_row and user_row[1]:
            await send_tg_with_keyboard(bot_token, chat_id,
                f"Welcome back! Key: <code>{user_row[1]}</code>\n\nChoose search type below 👇",
                get_buttons())
        else:
            await send_msg(bot_token, chat_id, "Welcome! 🔐 Please send your <b>API Key</b> to login (e.g. HTK-XXXX).")
        c.close(); conn.close()
        return {"ok": True}

    # LOGIN FLOW
    if not user_row or not user_row[1]:
        c.execute("SELECT api_key, expiry_date, is_active, key_type FROM api_keys WHERE api_key = %s", (text,))
        api_row = c.fetchone()
        if api_row:
            if api_row[2] == 0 or datetime.strptime(api_row[1], "%Y-%m-%d").date() < datetime.now().date():
                await send_msg(bot_token, chat_id, "❌ This API Key is expired or blocked.")
            else:
                c.execute("""INSERT INTO bot_users (telegram_id, bot_token, api_key, username, joined_date, search_mode)
                             VALUES (%s, %s, %s, %s, %s, NULL)
                             ON CONFLICT (telegram_id, bot_token) DO UPDATE SET api_key = EXCLUDED.api_key, is_blocked = 0, search_mode = NULL""",
                          (chat_id, bot_token, text, tg_username, datetime.now().strftime("%Y-%m-%d")))
                conn.commit()
                await send_tg_with_keyboard(bot_token, chat_id,
                    f"✅ Login Successful!\nKey Type: <b>{api_row[3].upper()}</b>\n\nChoose search type 👇",
                    get_buttons())
        else:
            await send_msg(bot_token, chat_id, "❌ Invalid API Key.")
        c.close(); conn.close()
        return {"ok": True}

    # SEARCH FLOW
    api_key = user_row[1]
    search_mode = user_row[2]

    if not search_mode:
        await send_tg_with_keyboard(bot_token, chat_id,
            "⚠️ Pehle search type select karo 👇",
            get_buttons())
        c.close(); conn.close()
        return {"ok": True}

    c.execute("SELECT expiry_date, max_limit, used_count, is_active, rate_limit_seconds, last_request_time, key_type FROM api_keys WHERE api_key = %s", (api_key,))
    api_data = c.fetchone()

    if not api_data or api_data[3] == 0 or datetime.strptime(api_data[0], "%Y-%m-%d").date() < datetime.now().date():
        await send_msg(bot_token, chat_id, "❌ Your API Key is expired or blocked.")
        c.close(); conn.close()
        return {"ok": True}

    expiry, max_limit, used_count, is_active, rate_limit, last_req_str, key_type = api_data

    # Legacy 'mobile' -> 'phone'
    effective_key_type = "phone" if key_type == "mobile" else key_type

    # Key type validation (universal allows all)
    if effective_key_type != "universal" and search_mode != effective_key_type:
        await send_msg(bot_token, chat_id,
                       f"❌ Your API Key is restricted to <b>{effective_key_type.title()}</b> search only.")
        c.close(); conn.close()
        return {"ok": True}

    if used_count >= max_limit:
        await send_msg(bot_token, chat_id, "❌ API Limit Exceeded. Contact Admin.")
        c.close(); conn.close()
        return {"ok": True}

    if last_req_str:
        last_req_time = datetime.strptime(last_req_str, "%Y-%m-%d %H:%M:%S")
        if (datetime.now() - last_req_time).total_seconds() < rate_limit:
            await send_msg(bot_token, chat_id, f"⏳ Rate limit exceeded. Wait {rate_limit}s.")
            c.close(); conn.close()
            return {"ok": True}

    # SEARCH IN REMOTE DB
    remote_table = get_remote_table()
    db_conn = get_db_conn()
    cursor = db_conn.cursor()
    query = f"SELECT {REMOTE_COLUMNS} FROM {remote_table} WHERE {search_mode} = ? LIMIT 10"

    try:
        cursor.execute(query, (text,))
        desc = cursor.getdescription()
        results = [{col[0]: r[i] for i, col in enumerate(desc)} for r in cursor]
    except Exception as e:
        await send_msg(bot_token, chat_id, f"❌ Database Error: {e}")
        c.close(); conn.close()
        return {"ok": True}

    found = len(results) > 0
    status_str = "Found" if found else "Not Found"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    c.execute("UPDATE api_keys SET used_count = used_count + 1, last_request_time = %s WHERE api_key = %s",
              (now_str, api_key))
    c.execute("INSERT INTO search_logs (api_key, number, status, timestamp, ip_address) VALUES (%s, %s, %s, %s, %s)",
              (api_key, text, status_str, now_str, f"TG-{chat_id}"))
    c.execute("UPDATE bot_users SET search_mode = NULL WHERE telegram_id = %s AND bot_token = %s",
              (chat_id, bot_token))
    conn.commit()

    b_credits = get_credits("bot")
    credit_text = (
        f"\n━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Credits:</b>\n"
        f"👨‍💻 Developer: {b_credits.get('developer', 'N/A')}\n"
        f"👤 Name: {b_credits.get('name', 'N/A')}\n"
        f"📱 Telegram: {b_credits.get('telegram', 'N/A')}"
    )

    if found:
        # Chunked sending — Telegram 4096 char limit
        header = f"✅ <b>{len(results)} Result(s) for {text}:</b>\n\n"
        chunks = []
        current = header
        for r in results:
            block = "━━━━━━━━━━━━━━━\n" + format_result(r)
            if len(current) + len(block) + len(credit_text) > 3800:
                chunks.append(current)
                current = header + block
            else:
                current += block
        current += credit_text
        chunks.append(current)

        for idx, chunk in enumerate(chunks):
            if idx == 0:
                await send_tg_with_keyboard(bot_token, chat_id, chunk, get_buttons())
            else:
                await send_msg(bot_token, chat_id, chunk)
    else:
        reply = f"❌ No results found for <b>{text}</b>.\n{credit_text}"
        await send_tg_with_keyboard(bot_token, chat_id, reply, get_buttons())

    c.close(); conn.close()
    return {"ok": True}
