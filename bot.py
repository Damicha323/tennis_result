import os
import re
import io
import time
import asyncio
import logging
from datetime import datetime, timedelta, timezone
import requests
import pandas as pd
from aiohttp import web
from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# --- ПЕРЕМЕННЫЕ ОКРУЖЕНИЯ RAILWAY ---
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "")
PORT = int(os.environ.get("PORT", 8080))

MSK = timezone(timedelta(hours=3))

RESULTS_URLS = [
    "https://results01w.bk6bba-resources.com/results/results.json.php",
    "https://results02w.bk6bba-resources.com/results/results.json.php",
    "https://clientsapi01w.bk6bba-resources.com/results/results.json.php",
]

LINE_URLS = [
    "https://line01w.bk6bba-resources.com/events/list",
    "https://line02w.bk6bba-resources.com/events/list",
    "https://line51w.bk6bba-resources.com/events/list",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9",
}

DATA_DIR = "/tmp/tt_data"
os.makedirs(DATA_DIR, exist_ok=True)
HISTORY_CACHE_PATH = os.path.join(DATA_DIR, "history_cache.csv")

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📊 Результаты (сегодня)", "⏪ Результаты (вчера)"],
        ["📅 Результаты за N дней (2–15)", "🎾 Линия (наст. теннис)"],
        ["📦 Оба файла (сегодня + линия)", "🆔 Мой ID"],
    ],
    resize_keyboard=True,
)

DAYS_INLINE_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton("2 дня", callback_data="days_2"),
            InlineKeyboardButton("3 дня", callback_data="days_3"),
            InlineKeyboardButton("5 дней", callback_data="days_5"),
            InlineKeyboardButton("7 дней", callback_data="days_7"),
        ],
        [
            InlineKeyboardButton("10 дней", callback_data="days_10"),
            InlineKeyboardButton("14 дней", callback_data="days_14"),
            InlineKeyboardButton("15 дней", callback_data="days_15"),
        ],
    ]
)


# ---------- ЛОКАЛЬНЫЙ КЭШ ИСТОРИИ ----------
def update_history_cache(new_df: pd.DataFrame) -> pd.DataFrame:
    """Дописывает новые матчи в локальный кэш и хранит последние 16 дней."""
    if new_df.empty:
        if os.path.exists(HISTORY_CACHE_PATH):
            return pd.read_csv(HISTORY_CACHE_PATH)
        return pd.DataFrame()

    if os.path.exists(HISTORY_CACHE_PATH):
        try:
            old_df = pd.read_csv(HISTORY_CACHE_PATH)
            combined = pd.concat([old_df, new_df], ignore_index=True)
        except Exception:
            combined = new_df.copy()
    else:
        combined = new_df.copy()

    combined = (
        combined.drop_duplicates(subset=["datetime_msk", "competition_id", "player_1", "player_2"])
        .sort_values(["datetime_msk", "league"])
        .reset_index(drop=True)
    )

    cutoff_date = (datetime.now(MSK).date() - timedelta(days=16)).isoformat()
    combined = combined[combined["date_msk"] >= cutoff_date].reset_index(drop=True)
    combined.to_csv(HISTORY_CACHE_PATH, index=False, encoding="utf-8-sig")
    return combined


# ---------- ПАРСИНГ РЕЗУЛЬТАТОВ ПО API ----------
def _parse_single_day_json(data: dict) -> list[dict]:
    tt_sport_ids = {
        str(s["id"])
        for s in data.get("sports", [])
        if "настольный теннис" in s.get("name", "").lower()
    }

    event_meta = {}
    for sec in data.get("sections", []):
        if str(sec.get("sport")) in tt_sport_ids:
            for ev_id in sec.get("events", []):
                event_meta[str(ev_id)] = {
                    "league": sec.get("name", ""),
                    "competition_id": sec.get("fonbetCompetitionId"),
                }

    rows = []
    score_pattern = re.compile(r"^(\d+):(\d+)\s*(?:\(([^)]+)\))?$")
    set_pair_pattern = re.compile(r"(\d+)-(\d+)")

    for ev in data.get("events", []):
        ev_id = str(ev.get("id"))
        if ev_id not in event_meta or ev.get("status") != 3:
            continue
        name = ev.get("name", "")
        if " – " not in name:
            continue

        p1, p2 = [p.strip() for p in name.split(" – ", 1)]
        score_raw = ev.get("score", "").strip()
        match = score_pattern.match(score_raw)
        if not match:
            continue

        sets_p1, sets_p2 = int(match.group(1)), int(match.group(2))
        sets_detail = match.group(3) or ""
        pairs = set_pair_pattern.findall(sets_detail)
        p1_pts = sum(int(a) for a, _ in pairs)
        p2_pts = sum(int(b) for _, b in pairs)
        dt_msk = datetime.fromtimestamp(ev["startTime"], tz=MSK)

        rows.append({
            "datetime_msk": dt_msk.strftime("%Y-%m-%d %H:%M"),
            "date_msk": dt_msk.strftime("%Y-%m-%d"),
            "league": event_meta[ev_id]["league"],
            "competition_id": event_meta[ev_id]["competition_id"],
            "player_1": p1,
            "player_2": p2,
            "sets_p1": sets_p1,
            "sets_p2": sets_p2,
            "total_sets": sets_p1 + sets_p2,
            "p1_points": p1_pts,
            "p2_points": p2_pts,
            "total_points": p1_pts + p2_pts,
            "score_raw": score_raw,
            "sets_detail": sets_detail,
            "winner": p1 if sets_p1 > sets_p2 else p2,
        })
    return rows


def _request_day_archive(d_str: str, is_today: bool) -> dict | None:
    """Пробует получить данные за дату d_str, проверяя поле lineDate в ответе API."""
    params_variants = (
        [{"locale": "ru", "date": d_str, "sysId": 1}]
        if is_today
        else [
            {"locale": "ru", "lineDate": d_str, "date": d_str, "sysId": 1},
            {"locale": "ru", "lineDate": d_str, "sysId": 1},
        ]
    )

    for url in RESULTS_URLS:
        for params in params_variants:
            try:
                resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                returned_date = str(data.get("lineDate", ""))
                if is_today or returned_date == d_str:
                    return data
            except Exception as e:
                logger.warning(f"Ошибка {url} ({params}): {e}")
                continue
    return None


def fetch_tt_results_df(mode: str = "today", n_days: int = 1) -> pd.DataFrame:
    """
    mode:
      - 'today': сегодня (и вчера до 04:00 МСК для захвата ночных матчей)
      - 'yesterday': только вчерашний день по МСК
      - 'ndays': последние n_days дней (включая сегодня)
    """
    now_msk = datetime.now(MSK)
    today_date = now_msk.date()
    today_str = today_date.isoformat()

    if mode == "yesterday":
        target_dates = [(today_date - timedelta(days=1)).isoformat()]
    elif mode == "ndays":
        n_days = max(2, min(15, n_days))
        target_dates = [
            (today_date - timedelta(days=offset)).isoformat()
            for offset in range(n_days - 1, -1, -1)
        ]
    else:  # today
        target_dates = [today_str]
        if now_msk.hour < 4:
            target_dates.insert(0, (today_date - timedelta(days=1)).isoformat())

    all_rows = []
    for idx, d_str in enumerate(target_dates):
        is_today = (d_str == today_str)
        data = _request_day_archive(d_str, is_today=is_today)
        if data:
            all_rows.extend(_parse_single_day_json(data))
        else:
            logger.warning(f"Архив API не вернул данные за {d_str}")

        if idx < len(target_dates) - 1:
            time.sleep(0.4)

    fetched_df = pd.DataFrame(all_rows) if all_rows else pd.DataFrame()
    # Объединяем с локальным кэшем истории
    full_cache_df = update_history_cache(fetched_df)

    if full_cache_df.empty:
        return pd.DataFrame()

    if mode == "yesterday":
        yest_str = (today_date - timedelta(days=1)).isoformat()
        df = full_cache_df[full_cache_df["date_msk"] == yest_str]
    elif mode == "ndays":
        start_str = (today_date - timedelta(days=n_days - 1)).isoformat()
        df = full_cache_df[full_cache_df["date_msk"] >= start_str]
    else:  # today
        if now_msk.hour < 4:
            yest_str = (today_date - timedelta(days=1)).isoformat()
            df = full_cache_df[full_cache_df["date_msk"] >= yest_str]
        else:
            df = full_cache_df[full_cache_df["date_msk"] == today_str]

    return df.sort_values(["datetime_msk", "league"]).reset_index(drop=True)


# ---------- ПАРСИНГ ЛИНИИ ПО API ----------
def fetch_tt_line_df(hours_ahead: int = 4) -> pd.DataFrame:
    data = None
    for url in LINE_URLS:
        try:
            resp = requests.get(
                url,
                params={"lang": "ru", "version": 0, "scopeMarket": 1600},
                headers=HEADERS,
                timeout=20,
            )
            if resp.status_code == 200:
                data = resp.json()
                break
        except Exception:
            continue

    if not data:
        raise RuntimeError("Не удалось получить линию ни с одного зеркала Fonbet.")

    sports_map = {}
    for s in data.get("sports", []):
        if s.get("parentId") == 3088 or "настольный теннис" in s.get("name", "").lower():
            sports_map[s["id"]] = s.get("name", "")

    factors_by_event = {}
    for cf in data.get("customFactors", []):
        ev_id = cf.get("e")
        factors_by_event[ev_id] = {f.get("f"): (f.get("v"), f.get("pt")) for f in cf.get("factors", [])}

    now_ts = datetime.now(MSK).timestamp()
    max_ts = now_ts + hours_ahead * 3600
    rows = []

    for ev in data.get("events", []):
        if ev.get("level") != 1 or ev.get("place") != "line":
            continue
        sport_id = ev.get("sportId")
        if sport_id not in sports_map:
            continue

        start_ts = ev.get("startTime", 0)
        if not (now_ts - 600 <= start_ts <= max_ts):
            continue

        ev_id = ev.get("id")
        f_map = factors_by_event.get(ev_id, {})

        p1_odds = f_map.get(921, ("", None))[0]
        p2_odds = f_map.get(923, ("", None))[0]
        f1_odds, f1_pt = f_map.get(927, ("", ""))
        f2_odds, f2_pt = f_map.get(928, ("", ""))
        tot_over, tot_pt = f_map.get(930, ("", ""))
        tot_under, _ = f_map.get(931, ("", ""))

        dt_msk = datetime.fromtimestamp(start_ts, tz=MSK)
        rows.append({
            "datetime_msk": dt_msk.strftime("%Y-%m-%d %H:%M"),
            "league": sports_map.get(sport_id, ""),
            "player_1": ev.get("team1", ""),
            "player_2": ev.get("team2", ""),
            "П1": p1_odds,
            "П2": p2_odds,
            "Фора_1": f1_pt,
            "Кэф_Ф1": f1_odds,
            "Фора_2": f2_pt,
            "Кэф_Ф2": f2_odds,
            "Тотал": tot_pt,
            "Больше": tot_over,
            "Меньше": tot_under,
        })

    if not rows:
        return pd.DataFrame()

    return pd.DataFrame(rows).sort_values(["datetime_msk", "league"]).reset_index(drop=True)


def save_files(df: pd.DataFrame, prefix: str, save_to_disk: bool = True) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=prefix[:31])
    xlsx_bytes = buf.getvalue()

    if save_to_disk:
        with open(os.path.join(DATA_DIR, f"{prefix}.xlsx"), "wb") as f:
            f.write(xlsx_bytes)
        df.to_csv(os.path.join(DATA_DIR, f"{prefix}.csv"), index=False, encoding="utf-8-sig")

    return xlsx_bytes


# ---------- ВЕБ-СЕРВЕР ДЛЯ ПРЯМЫХ ССЫЛОК И GOOGLE ТАБЛИЦ ----------
async def handle_web_file(request: web.Request) -> web.Response:
    filename = request.match_info.get("filename", "")
    allowed = {"today.xlsx", "today.csv", "line.xlsx", "line.csv"}
    if filename not in allowed:
        return web.Response(status=404, text="File not found")

    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.exists(filepath):
        if filename.startswith("today"):
            df = await asyncio.to_thread(fetch_tt_results_df, "today")
            if not df.empty:
                await asyncio.to_thread(save_files, df, "today", True)
        else:
            df = await asyncio.to_thread(fetch_tt_line_df, 4)
            if not df.empty:
                await asyncio.to_thread(save_files, df, "line", True)

    if not os.path.exists(filepath):
        return web.Response(status=404, text="No data yet")

    return web.FileResponse(filepath)


async def start_web_server():
    app_web = web.Application()
    app_web.router.add_get("/{filename}", handle_web_file)
    runner = web.AppRunner(app_web)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"🌐 HTTP-сервер запущен на порту {PORT}")


# ---------- ОБРАБОТЧИКИ TELEGRAM ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Выбери нужный отчет в меню ниже.\n"
        "Чтобы выгрузить архив за несколько дней, нажми «📅 Результаты за N дней (2–15)» "
        "или просто отправь в чат число от 2 до 15.",
        reply_markup=MAIN_KEYBOARD,
    )


async def send_my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        f"Твой Telegram ID: `{chat_id}`",
        parse_mode="Markdown",
    )


async def send_results_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Загружаю результаты за сегодня...")
    try:
        df = await asyncio.to_thread(fetch_tt_results_df, "today")
        if df.empty:
            await msg.edit_text("❌ Завершенных матчей за сегодня пока нет.")
            return

        xlsx_bytes = await asyncio.to_thread(save_files, df, "today", True)
        now_str = datetime.now(MSK).strftime("%Y-%m-%d_%H%M")
        await msg.delete()
        await update.message.reply_document(
            document=io.BytesIO(xlsx_bytes),
            filename=f"tt_today_{now_str}.xlsx",
            caption=f"📊 Результаты за сегодня: {len(df)} матчей ({datetime.now(MSK).strftime('%d.%m %H:%M')} МСК)",
        )
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {str(e)[:250]}")


async def send_results_yesterday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Загружаю результаты за вчера...")
    try:
        df = await asyncio.to_thread(fetch_tt_results_df, "yesterday")
        if df.empty:
            await msg.edit_text("❌ Матчи за вчера не найдены (зеркало архива не отдало данные за эту дату).")
            return

        yest_str = (datetime.now(MSK).date() - timedelta(days=1)).isoformat()
        xlsx_bytes = await asyncio.to_thread(save_files, df, f"yesterday_{yest_str}", False)
        await msg.delete()
        await update.message.reply_document(
            document=io.BytesIO(xlsx_bytes),
            filename=f"tt_yesterday_{yest_str}.xlsx",
            caption=f"⏪ Результаты за вчера ({yest_str}): {len(df)} матчей",
        )
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {str(e)[:250]}")


async def send_results_ndays(target_msg, n_days: int):
    status_msg = await target_msg.reply_text(f"⏳ Собираю архив за {n_days} дн. (запросов к API: {n_days})...")
    try:
        df = await asyncio.to_thread(fetch_tt_results_df, "ndays", n_days)
        if df.empty:
            await status_msg.edit_text("❌ Матчи за выбранный период не найдены.")
            return

        today_str = datetime.now(MSK).strftime("%Y-%m-%d")
        dates_count = df["date_msk"].nunique()
        xlsx_bytes = await asyncio.to_thread(save_files, df, f"last_{n_days}d", False)
        await status_msg.delete()
        await target_msg.reply_document(
            document=io.BytesIO(xlsx_bytes),
            filename=f"tt_last_{n_days}_days_{today_str}.xlsx",
            caption=f"📅 Результаты за {n_days} дн. (дат в файле: {dates_count}): {len(df)} уникальных матчей",
        )
    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка выгрузки за {n_days} дн.: {str(e)[:250]}")


async def ask_ndays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Выбери количество дней из кнопок ниже или отправь в чат любое число от **2** до **15**:",
        reply_markup=DAYS_INLINE_KEYBOARD,
        parse_mode="Markdown",
    )


async def handle_days_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data.startswith("days_"):
        n_days = int(query.data.split("_")[1])
        await send_results_ndays(query.message, n_days)


async def send_line(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Загружаю актуальную линию НТ...")
    try:
        df = await asyncio.to_thread(fetch_tt_line_df, 4)
        if df.empty:
            await msg.edit_text("❌ В линии на ближайшие 4 часа матчей НТ не найдено.")
            return

        xlsx_bytes = await asyncio.to_thread(save_files, df, "line", True)
        now_str = datetime.now(MSK).strftime("%Y-%m-%d_%H%M")
        await msg.delete()
        await update.message.reply_document(
            document=io.BytesIO(xlsx_bytes),
            filename=f"tt_line_{now_str}.xlsx",
            caption=f"🎾 Линия НТ (4 ч): {len(df)} матчей ({datetime.now(MSK).strftime('%d.%m %H:%M')} МСК)",
        )
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка линии: {str(e)[:250]}")


async def send_both(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_results_today(update, context)
    await send_line(update, context)


# ---------- АВТООТПРАВКА КАЖДЫЕ 2 ЧАСА ----------
async def scheduled_push(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Плановое обновление...")
    try:
        df_res = await asyncio.to_thread(fetch_tt_results_df, "today")
        df_line = await asyncio.to_thread(fetch_tt_line_df, 4)

        now_str = datetime.now(MSK).strftime("%Y-%m-%d_%H%M")
        time_label = datetime.now(MSK).strftime("%d.%m %H:%M")

        if not df_res.empty:
            res_bytes = await asyncio.to_thread(save_files, df_res, "today", True)
            if ADMIN_CHAT_ID:
                await context.bot.send_document(
                    chat_id=int(ADMIN_CHAT_ID),
                    document=io.BytesIO(res_bytes),
                    filename=f"tt_today_{now_str}.xlsx",
                    caption=f"⏰ Автообновление | Сегодня: {len(df_res)} матчей ({time_label} МСК)",
                )

        if not df_line.empty:
            line_bytes = await asyncio.to_thread(save_files, df_line, "line", True)
            if ADMIN_CHAT_ID:
                await context.bot.send_document(
                    chat_id=int(ADMIN_CHAT_ID),
                    document=io.BytesIO(line_bytes),
                    filename=f"tt_line_{now_str}.xlsx",
                    caption=f"⏰ Автообновление | Линия (4 ч): {len(df_line)} матчей ({time_label} МСК)",
                )
    except Exception as e:
        logger.error(f"Ошибка в scheduled_push: {e}")


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = update.message.text.strip()

    if txt == "📊 Результаты (сегодня)":
        await send_results_today(update, context)
    elif txt == "⏪ Результаты (вчера)":
        await send_results_yesterday(update, context)
    elif txt == "📅 Результаты за N дней (2–15)":
        await ask_ndays(update, context)
    elif txt == "🎾 Линия (наст. теннис)":
        await send_line(update, context)
    elif txt == "📦 Оба файла (сегодня + линия)":
        await send_both(update, context)
    elif txt == "🆔 Мой ID":
        await send_my_id(update, context)
    elif txt.isdigit():
        num = int(txt)
        if 2 <= num <= 15:
            await send_results_ndays(update.message, num)
        else:
            await update.message.reply_text("Укажи число дней от **2** до **15**.", parse_mode="Markdown")


async def post_init(application: Application):
    await start_web_server()


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("today", send_results_today))
    app.add_handler(CommandHandler("yesterday", send_results_yesterday))
    app.add_handler(CommandHandler("line", send_line))
    app.add_handler(CommandHandler("both", send_both))
    app.add_handler(CallbackQueryHandler(handle_days_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))

    if app.job_queue:
        app.job_queue.run_repeating(scheduled_push, interval=7200, first=60)

    logger.info("🤖 Бот запущен")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
