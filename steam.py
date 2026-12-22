import os
import asyncio
import logging
import time
import json
import re
from html import escape as _html_escape

from aiohttp import ClientSession
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, LinkPreviewOptions, InlineKeyboardMarkup, InlineKeyboardButton,
    CallbackQuery, InlineQuery, InlineQueryResultArticle, InputTextMessageContent,
    ChosenInlineResult
)
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
STEAM_ID = os.getenv("STEAM_ID")
STEAM_API_KEY = os.getenv("STEAM_API_KEY")
OWNER_ID = os.getenv("OWNER_ID")  # <-- Твой Telegram ID
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 60))


EMOJIS = {
    "GAME": "🎮",
    "PLAYER": "👤",
    "DEVELOPER": "👨‍💻",
    "PUBLISHER": "🏢",
    "RATING": "⭐",
    "TAG": "🏷",
    "TIME": "⏱",
    "LINK": "📱",
    "CHECK": "✅",
    "SLEEP": "😴",
    "STOP": "🛑",
    "SEPARATOR": "|",
    "COOP": "👥",
}

# ID категорий Steam, указывающих на кооп/мультиплеер
COOP_CATEGORY_IDS = {1, 9, 24, 36, 37, 38, 39}

# FIX: заголовки «как у браузера» — Steam Store API стал часто отказывать
# дефолтному User-Agent aiohttp (403/429), из-за чего шли «Данные не получены».
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def esc(s) -> str:
    """FIX: экранирует текст для Telegram HTML. Имена игр/друзей могут
    содержать <, > и & (например «Dungeons & Dragons» или ник «<3») —
    без экранирования Telegram rejects разметку и пост не отправляется."""
    return _html_escape(str(s), quote=False)


def esc_url(u) -> str:
    """FIX: экранирует URL для атрибута href= в HTML."""
    return _html_escape(str(u), quote=True)


def has_coop_support(categories: list) -> bool:
    """Проверяет, поддерживает ли игра кооп/мультиплеер по категориям Steam"""
    if not categories:
        return False
    return any(cat.get("id") in COOP_CATEGORY_IDS for cat in categories)


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ==========================================
# СОСТОЯНИЕ БОТА (глобальные переменные)
# ==========================================

last_game_id = None
last_game_name = ""
last_message_id = None
last_message_kind = None     # FIX: "game" | "idle" — какой пост сейчас в канале
last_post_is_photo = False   # FIX: пост с обложкой (фото) или текстовый фолбэк
last_post_caption = ""       # FIX: текст текущего поста — чтобы не редактировать впустую
BOT_USERNAME = None
current_playtime_str = ""
last_coop_friends = []
pending_coop_friends = {}   # {f"{OWNER_ID}:{game_id}": {"friends": [...], "msg_id": int}}

# FIX: сообщение, которое не удалось удалить из-за ВРЕМЕННОЙ ошибки (сеть/флуд).
# Раньше ID в такой ситуации просто терялся, и пост оставался в канале навсегда.
pending_delete = None        # {"chat_id": ..., "message_id": ...}

cached_friends = []
last_friends_update = 0
FRIENDS_CACHE_TTL = 600

cached_game_details = {
    "name": "",
    "developers": None,
    "publishers": None,
    "genres": None,
    "metacritic": None,
    "image_url": "",
    "categories": [],
    "_complete": False,      # FIX: признак «детали успешно получены»
}

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def is_not_modified_error(e: Exception) -> bool:
    """FIX: «message is not modified» — это не ошибка, а «контент и так такой же»."""
    return "message is not modified" in str(e).lower()


# ==========================================
# СОХРАНЕНИЕ СОСТОЯНИЯ (переживает перезагрузку)
# ==========================================

STATE_FILE = "bot_state.json"


def save_state():
    """Сохраняет ID текущего поста и отложенные удаления.
    FIX: запись атомарная (через временный файл) — файл не побьётся
    при внезапной остановке бота."""
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "last_message_id": last_message_id,
                    "channel_id": CHANNEL_ID,
                    "pending_delete": pending_delete,   # FIX: не теряем «сироту»
                },
                f,
            )
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        logging.error(f"❌ Ошибка сохранения состояния: {e}")


def load_state() -> dict:
    """Загружает сохранённое состояние (если есть)."""
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logging.warning(f"⚠️ Не удалось загрузить состояние: {e}")
    return {}


async def delete_message_safe(chat_id, message_id) -> bool:
    """Удаляет сообщение и возвращает:
    True  — сообщения в канале больше нет (удалено / его и не было /
            удалить в принципе невозможно);
    False — временная ошибка (сеть/флуд) — надо повторить попытку позже.

    FIX: раньше last_message_id обнулялся при ЛЮБОЙ ошибке удаления,
    из-за чего посты оставались в канале навсегда («посты-сироты»)."""
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        logging.info(f"🗑️ Сообщение {message_id} удалено")
        return True
    except Exception as e:
        msg = str(e).lower()
        if "not found" in msg:
            logging.info(f"ℹ️ Сообщения {message_id} уже нет в канале")
            return True
        if (
            "forbidden" in type(e).__name__.lower()
            or any(x in msg for x in (
                "can't be deleted", "not enough rights", "chat not found",
                "bot is not a member", "chat_admin_required", "bot was kicked",
            ))
        ):
            logging.error(
                f"❌ Сообщение {message_id} удалить нельзя: {e}. "
                f"Проверь, что бот — администратор канала с правом удаления сообщений."
            )
            return True  # повторять бессмысленно
        # сеть/флуд/5xx — временная ошибка, попробуем позже
        logging.warning(f"⚠️ Временная ошибка удаления {message_id}: {e} — повторю позже")
        return False


async def retry_pending_delete():
    """FIX: доудаление постов, которые раньше не удалось удалить
    (вызывается каждый цикл мониторинга, пока не добьёмся успеха)."""
    global pending_delete, last_message_id

    if not pending_delete:
        return
    chat_id = pending_delete.get("chat_id") or CHANNEL_ID
    msg_id = pending_delete.get("message_id")
    gone = await delete_message_safe(chat_id, msg_id)
    if gone:
        logging.info(f"🗑️ Отложенное удаление сообщения {msg_id} выполнено")
        if last_message_id == msg_id:
            last_message_id = None
        pending_delete = None
        save_state()


async def delete_old_message():
    """Удаляет текущий пост из канала.
    FIX: при временной ошибке ID поста теперь СОХРАНЯЕТСЯ и попадает в
    pending_delete — монитор повторит удаление. ID сбрасывается только
    когда сообщение гарантированно удалено."""
    global last_message_id, pending_delete

    if not last_message_id:
        return

    msg_id = last_message_id
    gone = await delete_message_safe(CHANNEL_ID, msg_id)
    if gone:
        last_message_id = None
        if pending_delete and pending_delete.get("message_id") == msg_id:
            pending_delete = None
        save_state()
    else:
        # временная ошибка — пост в канале ещё есть, запоминаем на повтор
        pending_delete = {"chat_id": CHANNEL_ID, "message_id": msg_id}
        save_state()


async def cleanup_old_message_on_startup():
    """Удаляет старое сообщение из канала, оставшееся с прошлой сессии.
    FIX: при временной ошибке ID больше НЕ теряется — сообщение доудалит
    монитор в первом же цикле (раньше пост мог остаться навсегда)."""
    global last_message_id, pending_delete

    state = load_state()
    old_msg_id = state.get("last_message_id")
    old_chat_id = state.get("channel_id") or CHANNEL_ID
    old_pending = state.get("pending_delete")

    if old_pending and old_pending.get("message_id"):
        gone = await delete_message_safe(
            old_pending.get("chat_id") or old_chat_id,
            old_pending.get("message_id"),
        )
        if gone:
            logging.info(f"🗑️ Доудалено отложенное сообщение {old_pending.get('message_id')}")
            old_pending = None

    if old_msg_id:
        gone = False
        for attempt in range(3):
            gone = await delete_message_safe(old_chat_id, old_msg_id)
            if gone:
                break
            await asyncio.sleep(3)
        if gone:
            logging.info(f"🗑️ Удалено старое сообщение {old_msg_id} после перезагрузки")
            last_message_id = None
        else:
            # не смогли удалить из-за сети — оставляем монитору, он доудалит
            logging.warning(
                f"⚠️ Не удалось удалить {old_msg_id} при старте — попробую позже в мониторе"
            )
            last_message_id = old_msg_id
            if not old_pending:
                old_pending = {"chat_id": old_chat_id, "message_id": old_msg_id}
    pending_delete = old_pending
    save_state()


# ==========================================
# КЭШ ДЕТАЛЕЙ ИГР (FIX: против «Данные не получены»)
# ==========================================

GAME_DETAILS_CACHE_FILE = "game_details_cache.json"
GAME_DETAILS_TTL = 24 * 3600   # полные данные считаем свежими сутки
FAILED_DETAILS_TTL = 300       # неполные — пробуем обновить через 5 минут
game_details_cache = {}


def load_game_details_cache():
    global game_details_cache
    try:
        if os.path.exists(GAME_DETAILS_CACHE_FILE):
            with open(GAME_DETAILS_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            now = time.time()
            game_details_cache = {
                str(k): v for k, v in data.items()
                if isinstance(v, dict) and now - v.get("ts", 0) < GAME_DETAILS_TTL * 3
            }
            logging.info(f"📦 Кэш деталей игр загружен: {len(game_details_cache)} записей")
    except Exception as e:
        logging.warning(f"⚠️ Не удалось загрузить кэш деталей игр: {e}")
        game_details_cache = {}


def save_game_details_cache():
    try:
        tmp = GAME_DETAILS_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(game_details_cache, f, ensure_ascii=False)
        os.replace(tmp, GAME_DETAILS_CACHE_FILE)
    except Exception as e:
        logging.error(f"❌ Ошибка сохранения кэша деталей игр: {e}")


def _fallback_details(game_id: str, fallback_name: str) -> dict:
    """Данные, когда Steam Store недоступен. FIX: поля = None, а не
    «Данные не получены» — строки с None просто не выводятся в пост."""
    return {
        "name": fallback_name,
        "developers": None,
        "publishers": None,
        "genres": None,
        "metacritic": None,
        "image_url": f"https://cdn.cloudflare.steamstatic.com/steam/apps/{game_id}/header.jpg",
        "categories": [],
        "_complete": False,
    }


# ==========================================
# INLINE-РЕЖИМ
# ==========================================

@dp.inline_query()
async def inline_query_handler(inline_query: InlineQuery):
    query = inline_query.query.strip().lower()
    results = []

    if query == "" or query == "current":
        if last_game_name:
            # FIX: esc() — имя игры может содержать &, <, >
            text = (
                f"{EMOJIS['GAME']} <b>Сейчас играю в:</b> {esc(last_game_name)}"
                + "\n"
                + f"{EMOJIS['TIME']} <b>Время:</b> {esc(current_playtime_str)}"
                + "\n\n"
                + f"🔗 <a href='https://store.steampowered.com/app/{last_game_id}'>Страница в Steam</a>"
            )
            results.append(
                InlineQueryResultArticle(
                    id="current_game",
                    title=f"🎮 Сейчас играю в: {last_game_name}",
                    description=f"⏱ Время: {current_playtime_str}",
                    input_message_content=InputTextMessageContent(
                        message_text=text,
                        parse_mode="HTML"
                    ),
                    thumb_url=cached_game_details.get("image_url", "")
                )
            )
        else:
            text = (
                f"{EMOJIS['SLEEP']} <b>Сейчас не играю</b>"
                + "\n\n"
                + f"{EMOJIS['PLAYER']} <a href='https://steamcommunity.com/profiles/{STEAM_ID}'>Мой профиль в Steam</a>"
            )
            results.append(
                InlineQueryResultArticle(
                    id="not_playing",
                    title="😴 Сейчас не играю",
                    description="Нажми, чтобы отправить статус",
                    input_message_content=InputTextMessageContent(
                        message_text=text,
                        parse_mode="HTML"
                    )
                )
            )

    if query == "stats":
        text = (
            "📊 <b>Статистика Steam</b>"
            + "\n\n"
            + f"{EMOJIS['GAME']} Последняя игра: {esc(last_game_name or 'Нет')}"
            + "\n"
            + f"{EMOJIS['TIME']} Время: {esc(current_playtime_str or '0 мин.')}"
            + "\n\n"
            + f"🔗 <a href='https://steamcommunity.com/profiles/{STEAM_ID}'>Мой профиль</a>"
        )
        results.append(
            InlineQueryResultArticle(
                id="stats",
                title="📊 Моя статистика",
                description="Нажми, чтобы отправить статистику",
                input_message_content=InputTextMessageContent(
                    message_text=text,
                    parse_mode="HTML"
                )
            )
        )

    if query == "help":
        text = (
            "<b>📖 Доступные команды:</b>"
            + "\n\n"
            + "• <code>current</code> — текущая игра"
            + "\n"
            + "• <code>stats</code> — статистика"
            + "\n"
            + "• <code>help</code> — эта справка"
        )
        results.append(
            InlineQueryResultArticle(
                id="help",
                title="❓ Помощь",
                description="Список команд",
                input_message_content=InputTextMessageContent(
                    message_text=text,
                    parse_mode="HTML"
                )
            )
        )

    if not results:
        text = (
            "<b>📖 Доступные команды:</b>"
            + "\n\n"
            + "• <code>current</code> — текущая игра"
            + "\n"
            + "• <code>stats</code> — статистика"
            + "\n"
            + "• <code>help</code> — эта справка"
            + "\n\n"
            + f"💡 <b>Inline-режим:</b> Напиши @{BOT_USERNAME} в любом чате!"
        )
        results.append(
            InlineQueryResultArticle(
                id="unknown_command",
                title="❓ Неизвестная команда",
                description="Доступные команды: current, stats, help",
                input_message_content=InputTextMessageContent(
                    message_text=text,
                    parse_mode="HTML"
                )
            )
        )

    try:
        await inline_query.answer(results[:50], cache_time=1)
    except Exception as e:
        logging.error(f"❌ Ошибка отправки inline: {e}")


@dp.chosen_inline_result()
async def chosen_inline_result_handler(chosen_result: ChosenInlineResult):
    pass


# ==========================================
# ОСНОВНАЯ ЛОГИКА
# ==========================================

async def get_friend_list(session: ClientSession) -> list:
    global cached_friends, last_friends_update

    now = time.time()
    if cached_friends and (now - last_friends_update) < FRIENDS_CACHE_TTL:
        return cached_friends

    url = f"http://api.steampowered.com/ISteamUser/GetFriendList/v1/?key={STEAM_API_KEY}&steamid={STEAM_ID}&relationship=friend"
    try:
        async with session.get(url, headers=BROWSER_HEADERS, timeout=15) as response:
            if response.status == 200:
                data = await response.json(content_type=None)
                friends = data.get("friendslist", {}).get("friends", []) or []
                cached_friends = [f["steamid"] for f in friends]
                last_friends_update = now
                logging.info(f"👥 Список друзей обновлён: {len(cached_friends)} друзей")
                return cached_friends
            elif response.status == 401:
                logging.warning("⚠️ Профиль Steam приватный — список друзей недоступен")
            else:
                logging.warning(f"⚠️ GetFriendList вернул {response.status}")
    except Exception as e:
        logging.error(f"❌ Ошибка получения списка друзей: {e}")

    return cached_friends


async def get_friends_playing_same_game(session: ClientSession, game_id: str) -> list:
    friends = await get_friend_list(session)
    if not friends:
        return []

    chunks = [friends[i:i + 100] for i in range(0, len(friends), 100)]
    playing_friends = []

    for chunk in chunks:
        steamids = ",".join(chunk)
        url = f"http://api.steampowered.com/ISteamUser/GetPlayerSummaries/v0002/?key={STEAM_API_KEY}&steamids={steamids}"
        try:
            async with session.get(url, headers=BROWSER_HEADERS, timeout=15) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    players = data.get("response", {}).get("players", [])
                    for player in players:
                        if str(player.get("gameid")) == str(game_id):
                            name = player.get("personaname", "Неизвестный")
                            playing_friends.append(name)
        except Exception as e:
            logging.error(f"❌ Ошибка получения статусов друзей: {e}")

    if playing_friends:
        logging.info(f"👥 Найдено {len(playing_friends)} друзей в игре {game_id}")

    return playing_friends


def build_game_caption(game_name: str, devs, pubs, meta, genres, playtime: str, store_link: str, coop_friends: list = None) -> str:
    """Собирает текст поста.

    FIX (главный для «Данные не получены»):
      • строки с недоступными данными (None) НЕ выводятся вовсе —
        раньше вместо них писалось «Данные не получены»;
      • все тексты экранируются для HTML (esc) — названия с & < > и
        ники друзей вида «<3» больше не ломают пост."""
    parts = [
        f"{EMOJIS['GAME']} {EMOJIS['SEPARATOR']} Сейчас играю в: <b>{esc(game_name)}</b>",
    ]
    if devs:
        parts.append(f"{EMOJIS['DEVELOPER']} {EMOJIS['SEPARATOR']} Разработчики: {esc(devs)}")
    if pubs:
        parts.append(f"{EMOJIS['PUBLISHER']} {EMOJIS['SEPARATOR']} Издатели: {esc(pubs)}")
    if meta:
        parts.append(f"{EMOJIS['RATING']} {EMOJIS['SEPARATOR']} Оценка Metacritic: {int(meta)}/100")
    if genres:
        parts.append(f"{EMOJIS['TAG']} {EMOJIS['SEPARATOR']} Жанры: {esc(genres)}")
    if coop_friends:
        friends_str = ", ".join(esc(f) for f in coop_friends)
        parts.append(f"{EMOJIS['COOP']} {EMOJIS['SEPARATOR']} Вместе с: <b>{friends_str}</b>")
    parts.append(f"{EMOJIS['TIME']} {EMOJIS['SEPARATOR']} Всего наиграно: {esc(playtime or '—')}")
    parts.append("")

    return "\n".join(parts)


def build_inline_keyboard(game_id: str) -> InlineKeyboardMarkup:
    store_url = f"https://store.steampowered.com/app/{game_id}"
    profile_url = f"https://steamcommunity.com/profiles/{STEAM_ID}"

    keyboard = [
        [
            InlineKeyboardButton(text="🎮 Страница в Steam", url=store_url),
            InlineKeyboardButton(text="👤 Мой профиль", url=profile_url)
        ],
        [
            InlineKeyboardButton(text="🏆 Достижения", url=f"https://steamcommunity.com/profiles/{STEAM_ID}/stats/{game_id}/achievements"),
            InlineKeyboardButton(text="📊 Статистика", url=f"https://steamcommunity.com/profiles/{STEAM_ID}/stats/{game_id}")
        ]
    ]

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


async def get_steam_status(session: ClientSession):
    """Возвращает (ok, game_id, game_name).

    FIX (важно!): раньше ЛЮБАЯ ошибка Steam API возвращала (None, None),
    и бот считал, что ты НЕ играешь — удалял игровой пост и слал «не играю»,
    а через минуту постил игру заново (мерцание постов).
    Теперь:
      ok=True  — Steam ответил, статусу можно верить (game_id=None → не играю);
      ok=False — Steam API недоступен, статус НЕИЗВЕСТЕН — посты не трогаем.
    """
    url = f"http://api.steampowered.com/ISteamUser/GetPlayerSummaries/v0002/?key={STEAM_API_KEY}&steamids={STEAM_ID}"
    for attempt in range(3):
        try:
            async with session.get(url, headers=BROWSER_HEADERS, timeout=15) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    players = data.get("response", {}).get("players", [])
                    if players:
                        player = players[0]
                        return True, player.get("gameid"), player.get("gameextrainfo")
                    # пустой ответ — подозрительно (ключ/SteamID) — не считаем «не играю»
                    logging.warning("⚠️ GetPlayerSummaries вернул пустой список — проверь STEAM_API_KEY/STEAM_ID")
                    return False, None, None
                elif response.status in (429, 500, 502, 503):
                    logging.warning(f"⚠️ GetPlayerSummaries: статус {response.status} (попытка {attempt + 1}/3)")
                    await asyncio.sleep(2 + attempt * 2)
                else:
                    logging.warning(f"⚠️ GetPlayerSummaries: неожиданный статус {response.status}")
                    return False, None, None
        except Exception as e:
            logging.error(f"Ошибка Steam API (попытка {attempt + 1}/3): {e}")
            await asyncio.sleep(2)
    return False, None, None


async def get_game_details(session: ClientSession, game_id: str, fallback_name: str = "Unknown") -> dict:
    """FIX «Данные не получены» — теперь:
      • 3 попытки с нарастающими паузами вместо одного запроса;
      • обработка 429 (лимиты Steam Store) с ожиданием;
      • браузерный User-Agent (см. BROWSER_HEADERS);
      • дисковый кэш на 24 часа — переживает перезапуск бота;
      • если данных для appid реально нет (не-Steam игра) — поля None,
        и эти строки в посте просто не выводятся;
      • при полном сбое отдаётся устаревший кэш, если есть."""
    global game_details_cache

    key = str(game_id)
    now = time.time()

    entry = game_details_cache.get(key)
    if entry:
        ttl = GAME_DETAILS_TTL if entry.get("details", {}).get("_complete") else FAILED_DETAILS_TTL
        if now - entry.get("ts", 0) < ttl:
            return entry["details"]

    url = f"https://store.steampowered.com/api/appdetails?appids={game_id}&cc=us"

    for attempt in range(3):
        try:
            async with session.get(url, headers=BROWSER_HEADERS, timeout=20) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    app_data = data.get(str(game_id)) or {}
                    if app_data.get("success"):
                        game_data = app_data.get("data") or {}
                        details = {
                            "name": game_data.get("name") or fallback_name,
                            # FIX: or [...] вместо dict.get(k, [...]) — пустой список
                            # раньше давал ПУСТУЮ строку в посте вместо данных
                            "developers": ", ".join(game_data.get("developers") or []) or None,
                            "publishers": ", ".join(game_data.get("publishers") or []) or None,
                            "genres": ", ".join(
                                str(g.get("description"))
                                for g in (game_data.get("genres") or [])
                                if g.get("description")
                            ) or None,
                            "metacritic": (game_data.get("metacritic") or {}).get("score"),
                            "image_url": game_data.get("header_image") or
                                          f"https://cdn.cloudflare.steamstatic.com/steam/apps/{game_id}/header.jpg",
                            "categories": game_data.get("categories") or [],
                            "_complete": True,
                        }
                        game_details_cache[key] = {"ts": now, "details": details}
                        save_game_details_cache()
                        return details
                    else:
                        # Steam определённо ответил: для этого appid данных нет
                        # (например, не-Steam игра) — ретраи не помогут
                        logging.info(f"ℹ️ AppDetails: success=false для {game_id} — строк с данными не будет")
                        details = _fallback_details(game_id, fallback_name)
                        game_details_cache[key] = {"ts": now, "details": details}
                        save_game_details_cache()
                        return details
                elif response.status == 429:
                    wait_s = 5 * (attempt + 1)
                    logging.warning(
                        f"⚠️ Steam Store API: лимит запросов (429), жду {wait_s} сек. (попытка {attempt + 1}/3)"
                    )
                    await asyncio.sleep(wait_s)
                else:
                    logging.warning(
                        f"⚠️ AppDetails для {game_id}: статус {response.status} (попытка {attempt + 1}/3)"
                    )
                    await asyncio.sleep(2 + attempt * 2)
        except Exception as e:
            logging.error(f"Ошибка при получении деталей игры {game_id} (попытка {attempt + 1}/3): {e}")
            await asyncio.sleep(2 + attempt * 2)

    # Steam недоступен — лучше устаревший кэш, чем «Данные не получены»
    if entry:
        logging.warning(f"♻️ Steam Store недоступен для {game_id} — использую кэш (возможно, устаревший)")
        return entry["details"]
    return _fallback_details(game_id, fallback_name)


async def get_player_game_time(session: ClientSession, game_id: str):
    """FIX: возвращает минуты или None, если данные получить не удалось.
    Раньше при сбое API возвращался 0 — и пост показывал «Всего наиграно: 0 мин.»,
    а потом «прыгал» обратно на настоящее время."""
    url = f"http://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?key={STEAM_API_KEY}&steamid={STEAM_ID}&include_appinfo=1"
    for attempt in range(2):
        try:
            async with session.get(url, headers=BROWSER_HEADERS, timeout=15) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    games = data.get("response", {}).get("games", []) or []
                    for game in games:
                        if str(game.get("appid")) == str(game_id):
                            return int(game.get("playtime_forever", 0))
                    # игры нет в библиотеке (не-Steam и т.п.) — честный ноль
                    return 0
                elif response.status in (429, 500, 502, 503):
                    logging.warning(f"⚠️ GetOwnedGames: статус {response.status} (попытка {attempt + 1}/2)")
                    await asyncio.sleep(3)
                else:
                    logging.warning(f"⚠️ GetOwnedGames: статус {response.status}")
                    return None
        except Exception as e:
            logging.error(f"Ошибка при получении времени в игре (попытка {attempt + 1}/2): {e}")
            await asyncio.sleep(2)
    return None


def format_playtime(minutes: int) -> str:
    hours = minutes // 60
    mins = minutes % 60
    if hours > 0 and mins > 0:
        return f"{hours} ч. {mins} мин."
    elif hours > 0:
        return f"{hours} ч."
    else:
        return f"{mins} мин."


async def send_idle_message() -> bool:
    """FIX: возвращает True/False — отправилось ли сообщение. Если нет,
    монитор попробует снова (раньше пост игры уже был удалён, а «не играю»
    могло не появиться вовсе)."""
    global last_message_id, last_message_kind, last_post_is_photo

    message = (
        f"{EMOJIS['SLEEP']} {EMOJIS['SEPARATOR']} <b>Сейчас не играю</b>"
        + "\n\n"
        + f"{EMOJIS['PLAYER']} {EMOJIS['SEPARATOR']} <a href='https://steamcommunity.com/profiles/{STEAM_ID}'>Мой профиль в Steam</a>"
    )
    try:
        msg = await bot.send_message(
            chat_id=CHANNEL_ID,
            text=message,
            parse_mode="HTML",
            link_preview_options=NO_PREVIEW
        )
        last_message_id = msg.message_id
        last_message_kind = "idle"
        last_post_is_photo = False
        save_state()
        logging.info("✅ Отправлено сообщение о простое")
        return True
    except Exception as e:
        logging.error(f"❌ Ошибка отправки сообщения о простое: {e}")
        return False


async def edit_post_caption(msg_id: int, new_caption: str, game_id: str) -> bool:
    """Редактирует пост в канале: caption — у фото-поста, text — у текстового.

    FIX 1: раньше всегда вызывался edit_message_caption, а фолбэк-пост без
    обложки НЕ имеет caption → редактирование вечно падало с ошибкой.
    FIX 2 (самое важное): при ошибке last_message_id НЕ сбрасывается —
    раньше он обнулялся, и пост становился «сиротой», который бот потом
    не мог удалить → в канале оставались старые посты с играми!
    FIX 3: «message is not modified» — это не ошибка."""
    global last_post_caption

    keyboard = build_inline_keyboard(game_id)
    try:
        if last_post_is_photo:
            await bot.edit_message_caption(
                chat_id=CHANNEL_ID,
                message_id=msg_id,
                caption=new_caption,
                parse_mode="HTML",
                reply_markup=keyboard
            )
        else:
            await bot.edit_message_text(
                chat_id=CHANNEL_ID,
                message_id=msg_id,
                text=new_caption,
                parse_mode="HTML",
                reply_markup=keyboard,
                link_preview_options=NO_PREVIEW
            )
        if msg_id == last_message_id:
            last_post_caption = new_caption
        return True
    except Exception as e:
        if is_not_modified_error(e):
            # содержимое и так совпадает — не ошибка
            if msg_id == last_message_id:
                last_post_caption = new_caption
            return True
        logging.error(f"❌ Ошибка редактирования поста {msg_id}: {e}")
        return False


async def send_game_update(game_id: str, game_name: str, session: ClientSession):
    global last_message_id, cached_game_details, last_coop_friends
    global last_post_caption, last_post_is_photo, last_message_kind

    details = await get_game_details(session, game_id, fallback_name=game_name)
    playtime_minutes = await get_player_game_time(session, game_id)
    playtime_str = format_playtime(playtime_minutes) if playtime_minutes is not None else "—"

    # По умолчанию НЕ ищем друзей — ждём ответа из ЛС
    last_coop_friends = []
    cached_game_details = details

    game_display = details.get("name") or game_name
    caption = build_game_caption(
        game_display,
        details.get("developers"),
        details.get("publishers"),
        details.get("metacritic"),
        details.get("genres"),
        playtime_str,
        f"https://store.steampowered.com/app/{game_id}",
    )

    keyboard = build_inline_keyboard(game_id)

    try:
        msg = await bot.send_photo(
            chat_id=CHANNEL_ID,
            photo=details["image_url"],
            caption=caption,
            parse_mode="HTML",
            reply_markup=keyboard
        )
        last_message_id = msg.message_id
        last_post_is_photo = True
        logging.info(f"✅ Отправлен новый пост: {game_display}")
    except Exception as e:
        logging.error(f"❌ Ошибка отправки фото-поста: {e}")
        # Фолбэк: текстовый пост без обложки
        msg = await bot.send_message(
            chat_id=CHANNEL_ID,
            text=caption,
            parse_mode="HTML",
            link_preview_options=NO_PREVIEW,
            reply_markup=keyboard
        )
        last_message_id = msg.message_id
        last_post_is_photo = False
        logging.info("✅ Отправлен текстовый пост (без обложки)")

    last_message_kind = "game"
    last_post_caption = caption
    save_state()

    # Проверяем, есть ли друзья в игре и поддерживает ли игра кооп
    friends_in_game = await get_friends_playing_same_game(session, game_id)
    is_coop = has_coop_support(details.get("categories", []))

    if friends_in_game and is_coop and last_message_id and OWNER_ID:
        # Есть друзья и игра кооп — спрашиваем
        try:
            await bot.send_message(
                chat_id=OWNER_ID,
                text=f"🎮 <b>Начал играть в:</b> {esc(game_display)}\nИграешь с кем-то?",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [
                        InlineKeyboardButton(text="Да 👥", callback_data=f"coop_yes:{game_id}:{last_message_id}"),
                        InlineKeyboardButton(text="Нет 🚫", callback_data=f"coop_no:{game_id}:{last_message_id}")
                    ]
                ])
            )
            logging.info(f"📨 Вопрос в ЛС отправлен (msg_id: {last_message_id}, друзей: {len(friends_in_game)})")
        except Exception as e:
            logging.error(f"❌ Не удалось отправить вопрос в ЛС: {e}")
    elif friends_in_game and not is_coop:
        logging.info(f"ℹ️ Друзей в игре {len(friends_in_game)}, но игра одиночная — вопрос не отправляем")
    else:
        logging.info("ℹ️ Друзей в игре нет — вопрос не отправляем")

    return game_display, playtime_str


# ==========================================
# МОНИТОРИНГ БЕСПЛАТНЫХ ИГР (FREE TO KEEP)
# ==========================================

FREE_GAMES_CHECK_INTERVAL = int(os.getenv("FREE_GAMES_CHECK_INTERVAL", 3600))
FREE_GAMES_CACHE_FILE = "free_games_cache.json"

# Кэш ID игр, о которых уже успешно уведомили.
# Важно: ID добавляется в кэш только ПОСЛЕ успешной отправки сообщения.
notified_free_games = set()


def load_free_games_cache():
    """Загружает кэш успешно отправленных уведомлений."""
    global notified_free_games
    try:
        if os.path.exists(FREE_GAMES_CACHE_FILE):
            with open(FREE_GAMES_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                notified_free_games = set(str(x) for x in data.get("notified", []))
                logging.info(
                    f"🎁 Кэш бесплатных игр загружен: {len(notified_free_games)} записей"
                )
    except Exception as e:
        logging.warning(f"⚠️ Не удалось загрузить кэш бесплатных игр: {e}")
        notified_free_games = set()


def save_free_games_cache():
    """Сохраняет кэш успешно отправленных уведомлений."""
    try:
        with open(FREE_GAMES_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {"notified": sorted(notified_free_games)},
                f,
                ensure_ascii=False,
                indent=2,
            )
    except Exception as e:
        logging.error(f"❌ Ошибка сохранения кэша бесплатных игр: {e}")


async def get_steam_free_games_search(session: ClientSession) -> list:
    """
    Получает список игр, которые Steam Search показывает как бесплатные со скидкой.
    Дополнительная проверка через Steam AppDetails ниже отсекает обычные F2P-игры.
    """
    url = "https://store.steampowered.com/search/results/"
    params = {
        "maxprice": "free",
        "specials": "1",
        "json": "1",
        "count": "50",
        "start": "0",
        "category1": "998",
        "hidef2p": "1",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US,en;q=0.8",
    }

    games = []
    try:
        async with session.get(url, params=params, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                logging.warning(f"⚠️ Steam Search вернул статус {resp.status}")
                return games

            data = await resp.json(content_type=None)
            items = data.get("items", [])

            for item in items:
                logo_url = item.get("logo", "")
                match = re.search(r"/apps/(\d+)/", logo_url)
                if not match:
                    continue

                appid = match.group(1)
                games.append({
                    "id": appid,
                    "name": item.get("name", "Unknown"),
                })

            logging.info(
                f"🔍 Steam Search: найдено {len(games)} кандидатов на бесплатную раздачу"
            )

    except Exception as e:
        logging.error(f"❌ Ошибка Steam Search: {e}")

    return games


async def get_gamerpower_steam_games(session: ClientSession) -> list:
    """
    Получает активные игровые Steam-раздачи через GamerPower API.

    Для кнопки «Claim Game» используется open_giveaway_url.
    Это важно: gamerpower_url — страница самой записи GamerPower,
    а open_giveaway_url — ссылка открытия/получения раздачи.
    """
    url = "https://www.gamerpower.com/api/giveaways"
    params = {
        "platform": "steam",
        "type": "game",
    }
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }

    games = []

    try:
        async with session.get(
            url,
            params=params,
            headers=headers,
            timeout=15,
        ) as resp:
            if resp.status != 200:
                logging.warning(f"⚠️ GamerPower вернул статус {resp.status}")
                return games

            data = await resp.json(content_type=None)

            if not isinstance(data, list):
                logging.warning("⚠️ GamerPower вернул неожиданный формат данных")
                return games

            for item in data:
                gp_id = str(item.get("id", "")).strip()
                if not gp_id:
                    continue

                # Именно эта ссылка соответствует действию Claim Game.
                claim_url = str(item.get("open_giveaway_url", "")).strip()

                # Запасной вариант на случай, если API не отдаст open_giveaway_url.
                if not claim_url:
                    claim_url = str(item.get("gamerpower_url", "")).strip()

                if not claim_url:
                    logging.warning(
                        f"⚠️ GamerPower: у раздачи {gp_id} нет ссылки Claim Game"
                    )
                    continue

                title = str(item.get("title", "Unknown"))
                title = (
                    title.replace(" (Steam) Giveaway", "")
                    .replace(" (Steam)", "")
                    .strip()
                )

                # API GamerPower может возвращать статус active/expired.
                # На всякий случай не добавляем явно завершённые раздачи.
                status = str(item.get("status", "active")).lower().strip()
                if status and status not in {"active", "ongoing"}:
                    logging.info(
                        f"⏭️ GamerPower: пропускаю неактивную раздачу {title} (status={status})"
                    )
                    continue

                games.append({
                    "gp_id": gp_id,
                    "name": title,
                    "url": claim_url,
                    "gamerpower_url": str(item.get("gamerpower_url", "")).strip(),
                    "end_date": item.get("end_date", "N/A"),
                    "worth": item.get("worth", "???"),
                    "image": item.get("image", ""),
                    "source": "gamerpower",
                })

            logging.info(f"🔍 GamerPower: найдено {len(games)} активных Steam-раздач")

    except Exception as e:
        logging.error(f"❌ Ошибка GamerPower API: {e}")

    return games


async def is_real_freebie(session: ClientSession, appid: str) -> dict:
    """
    Проверяет через Steam AppDetails, является ли игра временно бесплатной,
    а не обычной free-to-play игрой.
    """
    url = f"https://store.steampowered.com/api/appdetails?appids={appid}&cc=us"

    try:
        async with session.get(url, headers=BROWSER_HEADERS, timeout=15) as resp:
            if resp.status != 200:
                logging.warning(
                    f"⚠️ Steam AppDetails для {appid} вернул статус {resp.status}"
                )
                return None

            data = await resp.json(content_type=None)
            app_data = data.get(str(appid), {})

            if not app_data.get("success"):
                return None

            game_data = app_data.get("data", {})

            # Только полноценная игра, не DLC/саундтрек/ПО.
            if game_data.get("type") != "game":
                return None

            if not game_data.get("is_free"):
                return None

            price = game_data.get("price_overview")

            # Настоящий Free to Keep:
            # раньше игра стоила > 0, сейчас финальная цена = 0.
            if price and price.get("initial", 0) > 0 and price.get("final", 0) == 0:
                return {
                    "id": str(appid),
                    "name": game_data.get("name", "Unknown"),
                    "header_image": game_data.get("header_image", ""),
                    "store_url": f"https://store.steampowered.com/app/{appid}",
                    "original_price": price.get(
                        "initial_formatted",
                        price.get("final_formatted", "???"),
                    ),
                    "discount": price.get("discount_percent", 100),
                }

    except Exception as e:
        logging.error(f"❌ Ошибка проверки AppDetails для {appid}: {e}")

    return None


async def check_and_notify_free_games(session: ClientSession):
    """
    Проверяет бесплатные Steam-раздачи из двух источников:
    1. Steam Store — временный Free to Keep.
    2. GamerPower — активные Steam game giveaways.

    ID раздачи записывается в кэш только после успешной отправки уведомления.
    """
    global notified_free_games

    if not OWNER_ID:
        logging.warning(
            "⚠️ OWNER_ID не задан, уведомления о бесплатных играх отключены"
        )
        return

    new_notifications = []

    # ------------------------------------------
    # ИСТОЧНИК 1: прямые Free to Keep в Steam
    # ------------------------------------------
    steam_games = await get_steam_free_games_search(session)

    for game in steam_games:
        appid = str(game["id"])

        if appid in notified_free_games:
            continue

        details = await is_real_freebie(session, appid)
        # FIX: небольшая пауза между запросами к Steam Store —
        # меньше риск словить 429 (лимит), из-за которого основному
        # монитору прилетали «Данные не получены»
        await asyncio.sleep(0.3)
        if not details:
            continue

        new_notifications.append({
            "cache_id": appid,
            "type": "steam_direct",
            "name": details["name"],
            "url": details["store_url"],
            "image": details["header_image"],
            "extra": (
                f"💰 Обычная цена: {details['original_price']} | "
                f"📉 Скидка: {details['discount']}%"
            ),
        })

        logging.info(f"🆓 Найдена временная Steam-раздача: {details['name']}")

    # ------------------------------------------
    # ИСТОЧНИК 2: GamerPower
    # ------------------------------------------
    gp_games = await get_gamerpower_steam_games(session)

    for game in gp_games:
        cache_id = f"gp_{game['gp_id']}"

        if cache_id in notified_free_games:
            continue

        new_notifications.append({
            "cache_id": cache_id,
            "type": "gamerpower",
            "name": game["name"],
            # ВАЖНО: open_giveaway_url / Claim Game.
            "url": game["url"],
            "image": game["image"],
            "extra": (
                f"💰 Стоимость: {game['worth']} | "
                f"⏳ До: {game['end_date']}"
            ),
        })

        logging.info(
            f"🆓 Найдена GamerPower-раздача: {game['name']} → {game['url']}"
        )

    # ------------------------------------------
    # ОТПРАВКА УВЕДОМЛЕНИЙ
    # ------------------------------------------
    if not new_notifications:
        logging.info("ℹ️ Новых бесплатных раздач не найдено")
        return

    for game in new_notifications:
        # FIX: экранируем ВСЕ тексты для HTML (раньше сбрасывалось только имя,
        # а worth/end_date с & или < тоже ломали уведомление)
        safe_name = esc(game["name"])
        safe_extra = esc(game["extra"])
        safe_url = esc_url(game["url"])

        text = (
            f"🎁 <b>Бесплатная игра!</b>\n\n"
            f"🎮 <b>{safe_name}</b>\n"
            f"{safe_extra}\n\n"
            f"🔗 <a href=\"{safe_url}\">Забрать игру — Claim Game</a>"
        )

        try:
            if game.get("image"):
                await bot.send_photo(
                    chat_id=OWNER_ID,
                    photo=game["image"],
                    caption=text,
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(
                    chat_id=OWNER_ID,
                    text=text,
                    parse_mode="HTML",
                    link_preview_options=NO_PREVIEW,
                )

            # КРИТИЧНО: считаем раздачу отправленной только после успеха Telegram API.
            notified_free_games.add(game["cache_id"])
            save_free_games_cache()

            logging.info(
                f"📨 Уведомление успешно отправлено: {game['name']}"
            )
            await asyncio.sleep(0.5)

        except Exception as e:
            # ID НЕ попадает в кэш, поэтому следующая проверка попробует отправить снова.
            logging.error(
                f"❌ Ошибка отправки уведомления '{game['name']}': {e}"
            )


async def free_games_monitor():
    """Фоновая задача: мониторинг бесплатных игр."""
    load_free_games_cache()
    logging.info(
        f"🎁 Мониторинг бесплатных игр запущен "
        f"(интервал: {FREE_GAMES_CHECK_INTERVAL} сек.)"
    )

    async with ClientSession() as session:
        while True:
            try:
                await check_and_notify_free_games(session)
            except Exception as e:
                logging.error(
                    f"❌ Ошибка в цикле мониторинга бесплатных игр: {e}"
                )

            await asyncio.sleep(FREE_GAMES_CHECK_INTERVAL)


# ==========================================
# КОМАНДА /free — ручная проверка
# ==========================================

@dp.message(F.text.in_({"/free", "/бесплатно", "!free"}))
async def free_games_command(message: Message):
    """Ручная проверка бесплатных игр (только для владельца)."""
    if not OWNER_ID or str(message.from_user.id) != OWNER_ID:
        await message.answer("⛔ Эта команда только для владельца бота.")
        return

    await message.answer("🔍 Проверяю бесплатные игры, подожди...")

    try:
        async with ClientSession() as session:
            await check_and_notify_free_games(session)
        await message.answer(
            "✅ Проверка завершена! Если найдены новые раздачи — "
            "я уже отправил их в ЛС."
        )
    except Exception as e:
        logging.error(f"❌ Ошибка ручной проверки /free: {e}")
        await message.answer("❌ При проверке произошла ошибка. Подробности в логах.")


# ==========================================
# МОНИТОР Steam — сердце бота
# ==========================================

async def steam_monitor():
    global last_game_id, last_game_name, current_playtime_str
    global cached_game_details, last_coop_friends

    logging.info("🚀 Мониторинг Steam запущен...")

    async with ClientSession() as session:
        while True:
            try:
                # FIX: доудаление постов, которые раньше не удалось удалить
                # (сеть/флуд) — повторяем каждый цикл, пока не добьёмся успеха
                await retry_pending_delete()

                ok, game_id, game_name = await get_steam_status(session)
                if not ok:
                    # FIX: раньше любая ошибка Steam API считалась «не играю» —
                    # бот удалял игровой пост и слал «не играю», потом постил
                    # игру заново. Теперь просто пропускаем цикл.
                    logging.warning("⚠️ Steam API недоступен — пропускаю цикл, посты не трогаю")
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                if game_id and not game_name and game_id != last_game_id:
                    # FIX: Steam при запуске игры иногда сначала отдаёт ID без
                    # названия — ждём название, посты не трогаем
                    logging.info(f"⏳ Игра {game_id}: название пока не получено — жду, посты не трогаю")
                elif game_id and game_name:
                    if game_id != last_game_id:
                        logging.info(f"🎯 Обнаружена новая игра: {game_name} (ID: {game_id})")
                        await delete_old_message()
                        actual_game_name, playtime_str = await send_game_update(game_id, game_name, session)
                        last_game_id = game_id
                        last_game_name = actual_game_name
                        current_playtime_str = playtime_str
                    else:
                        # та же игра — обновляем время (и, при необходимости, детали)
                        new_playtime_minutes = await get_player_game_time(session, game_id)
                        new_playtime_str = (
                            format_playtime(new_playtime_minutes)
                            if new_playtime_minutes is not None
                            else current_playtime_str  # FIX: сбой API не «обнуляет» время
                        )

                        # FIX (self-heal): если при создании поста детали игры
                        # получить не удалось — пробуем снова при каждом обновлении
                        if not cached_game_details.get("_complete"):
                            cached_game_details = await get_game_details(
                                session, game_id, fallback_name=last_game_name or game_name
                            )

                        new_caption = build_game_caption(
                            last_game_name or cached_game_details.get("name") or "Игра",
                            cached_game_details.get("developers"),
                            cached_game_details.get("publishers"),
                            cached_game_details.get("metacritic"),
                            cached_game_details.get("genres"),
                            new_playtime_str,
                            f"https://store.steampowered.com/app/{game_id}",
                            coop_friends=last_coop_friends,
                        )
                        # FIX: редактируем только если текст реально изменился —
                        # «message is not modified» больше не будет ошибкой
                        if new_caption != last_post_caption:
                            logging.info(f"✏️ Обновляю пост: {new_playtime_str}")
                            if last_message_id:
                                edited = await edit_post_caption(last_message_id, new_caption, game_id)
                                if edited:
                                    current_playtime_str = new_playtime_str
                        # если редактирование не удалось — ID поста СОХРАНЁН,
                        # следующий цикл попробует снова, а при смене игры пост
                        # гарантированно удалится
                elif game_id:
                    # та же игра, название временно пропало — пост не трогаем
                    logging.debug(f"Игра {game_id}: название временно недоступно, пост не трогаю")
                else:
                    # точно не играем (Steam ответил корректно)
                    if last_game_id is not None or last_message_kind == "game":
                        logging.info(f"{EMOJIS['STOP']} Игра завершена.")
                        await delete_old_message()
                        # FIX: сбрасываем состояние игры только после успешной
                        # отправки «не играю», иначе повторим на следующем цикле
                        if await send_idle_message():
                            last_game_id = None
                            last_game_name = ""
                            current_playtime_str = ""
                            last_coop_friends = []
            except Exception as e:
                logging.error(f"Ошибка в цикле мониторинга: {e}")

            await asyncio.sleep(CHECK_INTERVAL)


async def _update_post_with_friends(game_id: str, msg_id: int, friends: list) -> bool:
    """Редактирует пост в канале, добавляя строку с друзьями.
    FIX: возвращает bool, а не бросает исключение; все тексты экранируются."""
    new_caption = build_game_caption(
        last_game_name or cached_game_details.get("name") or "Игра",
        cached_game_details.get("developers"),
        cached_game_details.get("publishers"),
        cached_game_details.get("metacritic"),
        cached_game_details.get("genres"),
        current_playtime_str,
        f"https://store.steampowered.com/app/{game_id}",
        coop_friends=friends,
    )
    ok = await edit_post_caption(msg_id, new_caption, game_id)
    if ok:
        logging.info(f"👥 Добавлены друзья в пост: {friends}")
    else:
        logging.error(f"❌ Не удалось добавить друзей в пост {msg_id}")
    return ok


@dp.callback_query(F.data.startswith("coop_"))
async def handle_coop_callback(callback_query: CallbackQuery):
    """Обработка ответа из ЛС: играем ли с кем-то.
    FIX: вся логика обёрнута в try/except — раньше необработанное исключение
    оставляло кнопку «крутиться» вечно, а ошибка падала только в логи."""
    global last_coop_friends, pending_coop_friends

    if not OWNER_ID or str(callback_query.from_user.id) != OWNER_ID:
        await callback_query.answer("Не для тебя кнопка 😏", show_alert=True)
        return

    try:
        data = callback_query.data.split(":")
        if len(data) < 3 or not data[2].lstrip("-").isdigit():
            await callback_query.answer("Ошибка данных", show_alert=True)
            return

        action = data[0]
        game_id = data[1]
        msg_id = int(data[2])

        if action == "coop_yes":
            async with ClientSession() as session:
                friends = await get_friends_playing_same_game(session, game_id)
            if not friends:
                await callback_query.answer("Друзей в игре не найдено 🤷")
                return

            if len(friends) == 1:
                # Один друг — сразу добавляем
                last_coop_friends = friends
                if await _update_post_with_friends(game_id, msg_id, friends):
                    await callback_query.answer(f"👥 Добавлен: {friends[0]}")
                else:
                    await callback_query.answer("Не удалось обновить пост 😔", show_alert=True)
                return

            # Несколько друзей — предлагаем выбор
            key = f"{OWNER_ID}:{game_id}"
            pending_coop_friends[key] = {"friends": friends, "msg_id": msg_id}

            buttons = []
            for idx, name in enumerate(friends):
                display_name = name if len(name) <= 20 else name[:17] + "..."
                buttons.append([InlineKeyboardButton(
                    text=display_name,
                    callback_data=f"coop_pick:{game_id}:{msg_id}:{idx}"
                )])

            buttons.append([
                InlineKeyboardButton(text="👥 Все", callback_data=f"coop_all:{game_id}:{msg_id}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data=f"coop_cancel:{game_id}:{msg_id}")
            ])

            game_title = last_game_name or cached_game_details.get("name") or "Игра"
            await bot.send_message(
                chat_id=OWNER_ID,
                text=f"🎮 <b>{esc(game_title)}</b>\nВыбери, с кем играешь:",  # FIX: esc()
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
            )
            await callback_query.answer("Выбери друзей 👇")

        elif action == "coop_no":
            await callback_query.answer("Ок, строка с друзьями не будет добавлена ✅")

        elif action == "coop_pick":
            if len(data) != 4 or not data[3].isdigit():
                await callback_query.answer("Ошибка данных", show_alert=True)
                return
            idx = int(data[3])
            key = f"{OWNER_ID}:{game_id}"
            stored = pending_coop_friends.pop(key, None)
            if not stored or idx >= len(stored["friends"]):
                await callback_query.answer("Данные устарели, начни заново", show_alert=True)
                return
            selected = [stored["friends"][idx]]
            last_coop_friends = selected
            if await _update_post_with_friends(game_id, msg_id, selected):
                await callback_query.answer(f"👥 Добавлен: {selected[0]}")
            else:
                await callback_query.answer("Не удалось обновить пост 😔", show_alert=True)

        elif action == "coop_all":
            key = f"{OWNER_ID}:{game_id}"
            stored = pending_coop_friends.pop(key, None)
            if not stored:
                async with ClientSession() as session:
                    friends = await get_friends_playing_same_game(session, game_id)
                if not friends:
                    await callback_query.answer("Данные устарели, друзей не найдено", show_alert=True)
                    return
                stored = {"friends": friends}
            last_coop_friends = stored["friends"]
            if await _update_post_with_friends(game_id, msg_id, stored["friends"]):
                await callback_query.answer(f"👥 Добавлены все: {len(stored['friends'])} друзей")
            else:
                await callback_query.answer("Не удалось обновить пост 😔", show_alert=True)

        elif action == "coop_cancel":
            key = f"{OWNER_ID}:{game_id}"
            pending_coop_friends.pop(key, None)
            await callback_query.answer("Отменено ✅")

        else:
            await callback_query.answer("Неизвестная команда", show_alert=True)

    except Exception as e:
        logging.error(f"❌ Ошибка обработки coop-кнопки: {e}")
        try:
            await callback_query.answer("Произошла ошибка, попробуй позже 😔", show_alert=True)
        except Exception:
            pass


@dp.callback_query(F.data.startswith("steam_"))
async def handle_steam_callback(callback_query: CallbackQuery):
    await callback_query.answer("Открываю ссылку...", show_alert=False)


@dp.message()
async def echo_handler(message: Message):
    status = (
        f"{EMOJIS['GAME']} Играю в <b>{esc(last_game_name)}</b>"  # FIX: esc()
        if last_game_name
        else f"{EMOJIS['SLEEP']} Не играю"
    )
    await message.answer(
        f"Бот работает! {EMOJIS['CHECK']}"
        + "\n\nСтатус: "
        + status
        + "\n\n"
        + f"💡 <b>Inline-режим:</b> Напиши @{BOT_USERNAME} в любом чате!",
        parse_mode="HTML",
        link_preview_options=NO_PREVIEW
    )


# ==========================================
# ЗАПУСК
# ==========================================

async def run_forever(name: str, factory):
    """FIX: «супервизор» фоновых задач — если задача упала с ошибкой,
    перезапускаем её через 30 сек (раньше монитор мог тихо умереть,
    и бот переставал следить за постами)."""
    while True:
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.error(f"💥 Фоновая задача «{name}» упала: {e}. Перезапуск через 30 сек.")
            await asyncio.sleep(30)


async def main():
    global BOT_USERNAME

    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username
        logging.info(f"✅ Бот запущен: @{BOT_USERNAME}")
    except Exception as e:
        logging.error(f"❌ Не удалось получить username бота: {e}")
        BOT_USERNAME = "Steambotik"

    # Удаляем старое сообщение из канала, оставшееся с прошлой сессии
    await cleanup_old_message_on_startup()

    # Загружаем кэши
    load_free_games_cache()
    load_game_details_cache()

    # Запускаем все фоновые задачи (с автоперезапуском при падении)
    asyncio.create_task(run_forever("steam_monitor", steam_monitor))
    asyncio.create_task(run_forever("free_games_monitor", free_games_monitor))

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
