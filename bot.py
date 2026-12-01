import os
import re
import io
import time
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    "https://clientsapi01w.bk6bba-resources.com/results/results.json.php",
    "https://clientsapi02w.bk6bba-resources.com/results/results.json.php",
    "https://results01w.bk6bba-resources.com/results/results.json.php",
]

LINE_URLS = [
    "https://line01w.bk6bba-resources.com/events/list",
    "https://line02w.bk6bba-resources.com/events/list",
    "https://line51w.bk6bba-resources.com/events/list",
]

EVENT_DETAIL_URLS = [
    "https://line01w.bk6bba-resources.com/events/event",
    "https://line02w.bk6bba-resources.com/events/event",
    "https://line51w.bk6bba-resources.com/events/event",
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
        ["📅 Результаты за N дней (2–15)", "🎾 Линия 6ч (расширенная)"],
        ["📦 Оба файла (сегодня + линия 6ч)", "🆔 Мой ID"],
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


def calc_margin(odd1: float | None, odd2: float | None) -> float | None:
    if not odd1 or not odd2 or odd1 <= 1 or odd2 <= 1:
        return None
    return round(((1 / odd1) + (1 / odd2) - 1) * 100, 2)


# ---------- ЛОКАЛЬНЫЙ КЭШ ИСТОРИИ ----------
def update_history_cache(new_df: pd.DataFrame) -> pd.DataFrame:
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


def _fetch_rows_for_date(d_str: str) -> list[dict]:
    """
    Запрашивает результаты за конкретную дату d_str.
    Проверяет фактические даты матчей внутри ответа (а не заголовок lineDate),
    чтобы гарантировать получение реальных архивных событий.
    """
    params_list = [
        {"locale": "ru", "date": d_str, "lineDate": d_str, "sysId": 1},
        {"locale": "ru", "lineDate": d_str, "isArchive": "true", "sysId": 1},
        {"locale": "ru", "date": d_str, "sysId": 1},
    ]

    for url in RESULTS_URLS:
        for params in params_list:
            try:
                resp = requests.get(url, params=params, headers=HEADERS, timeout=20)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                rows = _parse_single_day_json(data)
                if not rows:
                    continue

                # Проверяем, есть ли в распарсенных матчах целевая дата d_str
                dates_in_resp = {r["date_msk"] for r in rows}
                if d_str in dates_in_resp:
                    logger.info(f"Архив за {d_str} успешно получен с {url} ({len(rows)} строк)")
                    return rows
            except Exception as e:
                logger.warning(f"Сбой запроса {url} за {d_str}: {e}")
                continue

    logger.warning(f"Не удалось получить матчи именно за {d_str} ни с одного зеркала")
    return []


def fetch_tt_results_df(mode: str = "today", n_days: int = 1) -> pd.DataFrame:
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
        all_rows.extend(_fetch_rows_for_date(d_str))
        if idx < len(target_dates) - 1:
            time.sleep(0.35)

    fetched_df = pd.DataFrame(all_rows) if all_rows else pd.DataFrame()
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


# ---------- РАСШИРЕННЫЙ ПАРСИНГ ЛИНИИ НА 6 ЧАСОВ ----------
def _fetch_json_mirrors(urls: list[str], params: dict) -> dict | None:
    for url in urls:
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            continue
    return None


def _parse_event_markets_universal(custom_factors: list[dict], target_event_id: int, is_set: bool = False) -> dict:
    win_1, win_2 = None, None
    raw_by_pt = {}

    for cf in custom_factors:
        if cf.get("e") != target_event_id:
            continue
        for f in cf.get("factors", []):
            fid = f.get("f")
            val = f.get("v")
            pt = f.get("pt")

            if fid == 921:
                win_1 = val
            elif fid == 923:
                win_2 = val
            elif pt is not None and val is not None:
                pt_str = str(pt).strip()
                raw_by_pt.setdefault(pt_str, []).append((fid, float(val)))

    min_tot = 12.5 if is_set else 56.5
    max_tot = 35.5 if is_set else 135.5

    totals = {}
    handicaps_1 = {}
    handicaps_2 = {}

    for pt_str, items in raw_by_pt.items():
        items_sorted = sorted(items, key=lambda x: x[0])
        try:
            pt_val = float(pt_str)
        except ValueError:
            continue

        if not pt_str.startswith(("+", "-")) and min_tot <= pt_val <= max_tot and len(items_sorted) >= 2:
            f_over, v_over = items_sorted[0]
            f_under, v_under = items_sorted[1]
            totals[pt_val] = {"over": v_over, "under": v_under}
        elif -25.5 <= pt_val <= 25.5 and len(items_sorted) == 1:
            fid, val = items_sorted[0]
            if fid % 2 == 1:
                handicaps_1[pt_str] = val
            else:
                handicaps_2[pt_str] = val

    handicaps_1 = dict(sorted(handicaps_1.items(), key=lambda x: float(x[0])))
    handicaps_2 = dict(sorted(handicaps_2.items(), key=lambda x: float(x[0])))

    return {
        "win_1": win_1,
        "win_2": win_2,
        "totals": dict(sorted(totals.items())),
        "handicaps_1": handicaps_1,
        "handicaps_2": handicaps_2,
    }


def fetch_extended_tt_line_dfs(hours_ahead: int = 6) -> tuple[pd.DataFrame, pd.DataFrame]:
    base_data = _fetch_json_mirrors(LINE_URLS, {"lang": "ru", "version": 0, "scopeMarket": 1600})
    if not base_data:
        raise RuntimeError("Не удалось получить общую линию Fonbet.")

    sports_map = {
        s["id"]: s.get("name", "")
        for s in base_data.get("sports", [])
        if s.get("parentId") == 3088 or "настольный теннис" in s.get("name", "").lower()
    }

    now_ts = datetime.now(MSK).timestamp()
    max_ts = now_ts + hours_ahead * 3600

    main_events = []
    first_sets_by_parent = {}

    for ev in base_data.get("events", []):
        if ev.get("place") != "line" or ev.get("sportId") not in sports_map:
            continue
        if ev.get("level") == 1:
            start_ts = ev.get("startTime", 0)
            if now_ts - 300 <= start_ts <= max_ts:
                main_events.append(ev)
        elif ev.get("level") == 2 and "1-й сет" in ev.get("name", "").lower():
            first_sets_by_parent[ev.get("parentId")] = ev.get("id")

    if not main_events:
        return pd.DataFrame(), pd.DataFrame()

    # Параллельно дозагружаем полную роспись (events/event) по всем матчам на 6 часов
    details_by_ev_id = {}

    def _load_detail(ev_id: int):
        return ev_id, _fetch_json_mirrors(
            EVENT_DETAIL_URLS,
            {"lang": "ru", "eventId": ev_id, "scopeMarket": 1600},
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(_load_detail, ev["id"]) for ev in main_events]
        for fut in as_completed(futures):
            eid, edata = fut.result()
            if edata:
                details_by_ev_id[eid] = edata

    summary_rows = []
    detailed_totals_rows = []

    for ev in main_events:
        ev_id = ev["id"]
        set1_id = first_sets_by_parent.get(ev_id)
        dt_msk = datetime.fromtimestamp(ev["startTime"], tz=MSK).strftime("%Y-%m-%d %H:%M")
        league = sports_map.get(ev["sportId"], "")
        p1 = ev.get("team1", "")
        p2 = ev.get("team2", "")

        ev_data = details_by_ev_id.get(ev_id)
        cf_list = ev_data.get("customFactors", []) if ev_data else base_data.get("customFactors", [])

        if not set1_id and ev_data:
            for sub_ev in ev_data.get("events", []):
                if sub_ev.get("parentId") == ev_id and "1-й сет" in sub_ev.get("name", "").lower():
                    set1_id = sub_ev.get("id")
                    break

        m_main = _parse_event_markets_universal(cf_list, ev_id, is_set=False)
        m_set1 = _parse_event_markets_universal(cf_list, set1_id, is_set=True) if set1_id else {}

        main_tot_pt, main_tot_over, main_tot_under = None, None, None
        if m_main["totals"]:
            main_tot_pt = min(
                m_main["totals"].keys(),
                key=lambda k: abs((m_main["totals"][k].get("over") or 99) - 1.85),
            )
            main_tot_over = m_main["totals"][main_tot_pt].get("over")
            main_tot_under = m_main["totals"][main_tot_pt].get("under")

        totals_str = " | ".join(
            f"{pt}: Б {vals.get('over', '-')} / М {vals.get('under', '-')}"
            for pt, vals in m_main["totals"].items()
        )
        h1_str = " | ".join(f"Ф1({pt}): {odd}" for pt, odd in m_main["handicaps_1"].items())
        h2_str = " | ".join(f"Ф2({pt}): {odd}" for pt, odd in m_main["handicaps_2"].items())

        s1_tot_pt, s1_over, s1_under = "", "", ""
        if m_set1.get("totals"):
            best_s1 = min(
                m_set1["totals"].keys(),
                key=lambda k: abs((m_set1["totals"][k].get("over") or 99) - 1.85),
            )
            s1_tot_pt = best_s1
            s1_over = m_set1["totals"][best_s1].get("over", "")
            s1_under = m_set1["totals"][best_s1].get("under", "")

        summary_rows.append({
            "event_id": ev_id,
            "datetime_msk": dt_msk,
            "league": league,
            "player_1": p1,
            "player_2": p2,
            "П1": m_main["win_1"],
            "П2": m_main["win_2"],
            "Маржа_1X2_%": calc_margin(m_main["win_1"], m_main["win_2"]),
            "Осн_Тотал": main_tot_pt,
            "ТБ": main_tot_over,
            "ТМ": main_tot_under,
            "Кол_во_тоталов": len(m_main["totals"]),
            "Все_Тоталы": totals_str,
            "Все_Форы_1": h1_str,
            "Все_Форы_2": h2_str,
            "Сет1_П1": m_set1.get("win_1", ""),
            "Сет1_П2": m_set1.get("win_2", ""),
            "Сет1_Тотал": s1_tot_pt,
            "Сет1_ТБ": s1_over,
            "Сет1_ТМ": s1_under,
        })

        for pt, vals in m_main["totals"].items():
            v_over = vals.get("over")
            v_under = vals.get("under")
            shift = round(pt - main_tot_pt, 1) if main_tot_pt is not None else 0.0
            detailed_totals_rows.append({
                "event_id": ev_id,
                "datetime_msk": dt_msk,
                "league": league,
                "player_1": p1,
                "player_2": p2,
                "Осн_Тотал": main_tot_pt,
                "Тотал": pt,
                "Сдвиг_от_осн": shift,
                "ТБ": v_over,
                "ТМ": v_under,
                "Маржа_%": calc_margin(v_over, v_under),
            })

    df_summary = pd.DataFrame(summary_rows).sort_values(["datetime_msk", "league"]).reset_index(drop=True)
    df_details = (
        pd.DataFrame(detailed_totals_rows).sort_values(["datetime_msk", "league", "Тотал"]).reset_index(drop=True)
        if detailed_totals_rows
        else pd.DataFrame()
    )
    return df_summary, df_details


def save_single_df(df: pd.DataFrame, prefix: str, save_to_disk: bool = True) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=prefix[:31])
    xlsx_bytes = buf.getvalue()

    if save_to_disk:
        with open(os.path.join(DATA_DIR, f"{prefix}.xlsx"), "wb") as f:
            f.write(xlsx_bytes)
        df.to_csv(os.path.join(DATA_DIR, f"{prefix}.csv"), index=False, encoding="utf-8-sig")

    return xlsx_bytes


def save_line_dfs(df_main: pd.DataFrame, df_totals: pd.DataFrame, save_to_disk: bool = True) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df_main.to_excel(writer, index=False, sheet_name="Матчи_Сводка")
        if not df_totals.empty:
            df_totals.to_excel(writer, index=False, sheet_name="Сетка_Тоталов")
    xlsx_bytes = buf.getvalue()

    if save_to_disk:
        with open(os.path.join(DATA_DIR, "line.xlsx"), "wb") as f:
            f.write(xlsx_bytes)
        df_main.to_csv(os.path.join(DATA_DIR, "line.csv"), index=False, encoding="utf-8-sig")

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
                await asyncio.to_thread(save_single_df, df, "today", True)
        else:
            df_m, df_t = await asyncio.to_thread(fetch_extended_tt_line_dfs, 6)
            if not df_m.empty:
                await asyncio.to_thread(save_line_dfs, df_m, df_t, True)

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
        "• Результаты за сегодня, вчера или за 2–15 дней.\n"
        "• Расширенная линия на 6 часов (с сеткой тоталов, форами и 1-м сетом).",
        reply_markup=MAIN_KEYBOARD,
    )


async def send_my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(f"Твой Telegram ID: `{chat_id}`", parse_mode="Markdown")


async def send_results_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Загружаю результаты за сегодня...")
    try:
        df = await asyncio.to_thread(fetch_tt_results_df, "today")
        if df.empty:
            await msg.edit_text("❌ Завершенных матчей за сегодня пока нет.")
            return

        xlsx_bytes = await asyncio.to_thread(save_single_df, df, "today", True)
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
    msg = await update.message.reply_text("⏳ Загружаю архив за вчера...")
    try:
        df = await asyncio.to_thread(fetch_tt_results_df, "yesterday")
        if df.empty:
            await msg.edit_text("❌ Архив за вчера не отдал данные (возможно, зеркало временно закрыто для IP сервера).")
            return

        yest_str = (datetime.now(MSK).date() - timedelta(days=1)).isoformat()
        xlsx_bytes = await asyncio.to_thread(save_single_df, df, f"yesterday_{yest_str}", False)
        await msg.delete()
        await update.message.reply_document(
            document=io.BytesIO(xlsx_bytes),
            filename=f"tt_yesterday_{yest_str}.xlsx",
            caption=f"⏪ Результаты за вчера ({yest_str}): {len(df)} матчей",
        )
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {str(e)[:250]}")


async def send_results_ndays(target_msg, n_days: int):
    status_msg = await target_msg.reply_text(f"⏳ Собираю архив за {n_days} дн....")
    try:
        df = await asyncio.to_thread(fetch_tt_results_df, "ndays", n_days)
        if df.empty:
            await status_msg.edit_text("❌ Матчи за выбранный период не найдены.")
            return

        today_str = datetime.now(MSK).strftime("%Y-%m-%d")
        dates_count = df["date_msk"].nunique()
        xlsx_bytes = await asyncio.to_thread(save_single_df, df, f"last_{n_days}d", False)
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
    msg = await update.message.reply_text("⏳ Собираю расширенную линию НТ на 6 часов (включая альтернативные тоталы)...")
    try:
        df_main, df_totals = await asyncio.to_thread(fetch_extended_tt_line_dfs, 6)
        if df_main.empty:
            await msg.edit_text("❌ В линии на ближайшие 6 часов матчей НТ не найдено.")
            return

        xlsx_bytes = await asyncio.to_thread(save_line_dfs, df_main, df_totals, True)
        now_str = datetime.now(MSK).strftime("%Y-%m-%d_%H%M")
        avg_t = round(df_main["Кол_во_тоталов"].mean(), 1)
        await msg.delete()
        await update.message.reply_document(
            document=io.BytesIO(xlsx_bytes),
            filename=f"tt_ext_line_6h_{now_str}.xlsx",
            caption=(
                f"🎾 Расширенная линия (6 ч): {len(df_main)} матчей | "
                f"в ср. {avg_t} тоталов/матч ({datetime.now(MSK).strftime('%d.%m %H:%M')} МСК)"
            ),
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
        df_main, df_totals = await asyncio.to_thread(fetch_extended_tt_line_dfs, 6)

        now_str = datetime.now(MSK).strftime("%Y-%m-%d_%H%M")
        time_label = datetime.now(MSK).strftime("%d.%m %H:%M")

        if not df_res.empty:
            res_bytes = await asyncio.to_thread(save_single_df, df_res, "today", True)
            if ADMIN_CHAT_ID:
                await context.bot.send_document(
                    chat_id=int(ADMIN_CHAT_ID),
                    document=io.BytesIO(res_bytes),
                    filename=f"tt_today_{now_str}.xlsx",
                    caption=f"⏰ Автообновление | Сегодня: {len(df_res)} матчей ({time_label} МСК)",
                )

        if not df_main.empty:
            line_bytes = await asyncio.to_thread(save_line_dfs, df_main, df_totals, True)
            if ADMIN_CHAT_ID:
                await context.bot.send_document(
                    chat_id=int(ADMIN_CHAT_ID),
                    document=io.BytesIO(line_bytes),
                    filename=f"tt_ext_line_6h_{now_str}.xlsx",
                    caption=f"⏰ Автообновление | Линия 6 ч: {len(df_main)} матчей ({time_label} МСК)",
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
    elif txt == "🎾 Линия 6ч (расширенная)":
        await send_line(update, context)
    elif txt == "📦 Оба файла (сегодня + линия 6ч)":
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
