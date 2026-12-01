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
        ["📅 Результаты за N дней (2–30)", "🎾 Линия 6ч (расширенная)"],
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
        ],
        [
            InlineKeyboardButton("7 дней", callback_data="days_7"),
            InlineKeyboardButton("10 дней", callback_data="days_10"),
            InlineKeyboardButton("15 дней", callback_data="days_15"),
        ],
        [
            InlineKeyboardButton("20 дней", callback_data="days_20"),
            InlineKeyboardButton("30 дней", callback_data="days_30"),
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

    cutoff_date = (datetime.now(MSK).date() - timedelta(days=31)).isoformat()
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
        n_days = max(2, min(30, n_days))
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

    df_summary = pd.DataFrame(summary_rows).sort_values(["datetime_msk", "league"]).reset_index
