"""Generate dated premarket and official-close reports for the existing AI watchlist."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
import json
import math
import os
import time as clock
from pathlib import Path
import re
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import requests

from ai_recommend import SEED, TZ, discover

CALENDAR = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
TWSE = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TAIFEX = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/"
US = {"道瓊": "^DJI", "標普 500": "^GSPC", "那斯達克綜合": "^IXIC",
      "羅素 2000": "^RUT", "費半": "^SOX", "台積電 ADR": "TSM", "美元／台幣": "TWD=X"}
FEEDS = {"國際情勢（聯合國新聞）": "https://news.un.org/feed/subscribe/en/news/all/rss.xml",
         "重大事件（Fed 貨幣政策）": "https://www.federalreserve.gov/feeds/press_monetary.xml"}
BLS = "https://www.bls.gov/schedule/news_release/bls.ics"


def fetch(url, **params):
    response = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=18)
    response.raise_for_status()
    return response


def number(value):
    result = float(str(value).replace(",", ""))
    if not math.isfinite(result):
        raise ValueError("數值無效")
    return result


def market_date(value):
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 7:
        digits = str(int(digits[:3]) + 1911) + digits[3:]
    return datetime.strptime(digits, "%Y%m%d").date()


def closed_dates(rows, year):
    dated = [(market_date(raw_date), title) for raw_date, title in rows]
    if dated and all(day.year == year for day, _ in dated):
        return {day for day, title in dated
                if not any(word in title for word in ("開始交易日", "最後交易日"))}
    return None


@lru_cache
def holidays(year):
    for value in (year, year - 1911):
        try:
            data = fetch(CALENDAR, response="json", queryYear=value).json()
            if data.get("stat", "").lower() == "ok":
                result = closed_dates(((row[0], row[1]) for row in data["data"]), year)
                if result is not None:
                    return result
        except (requests.RequestException, KeyError, ValueError):
            continue
    api = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
    try:
        data = fetch(api).json()
        result = closed_dates(((row["Date"], row["Name"]) for row in data), year)
        if result is not None:
            return result
    except (requests.RequestException, KeyError, ValueError):
        pass
    # Official fallback when TWSE's endpoint rolls over to next year's calendar.
    # 2026: https://www.tpex.org.tw/storage/eb_data/11411/114007545811-1.pdf
    # 2027: https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule
    published = {
        2026: "01-01 02-12 02-13 02-16 02-17 02-18 02-19 02-20 02-27 04-03 04-06 05-01 06-19 09-25 09-28 10-09 10-26 12-25",
        2027: "01-01 02-02 02-03 02-04 02-05 02-08 02-09 02-10 03-01 04-05 04-06 04-30 06-09 09-15 09-28 10-11 10-25 12-24 12-31",
    }
    if year in published:
        return {date.fromisoformat(f"{year}-{day}") for day in published[year].split()}
    raise ValueError(f"無法核實 {year} 年交易日曆")


def trading_day(day):
    extra = {value.strip() for value in os.environ.get("EXTRA_CLOSURES", "").split(",")}
    return day.weekday() < 5 and day.isoformat() not in extra and day not in holidays(day.year)


def adjacent(day, step):
    while True:
        day += timedelta(days=step)
        if trading_day(day):
            return day


def field(row, *keys):
    for key in keys:
        if key in row:
            return row[key]
    raise ValueError(f"來源缺少欄位 {keys[0]}")


def official(market, day):
    if market == "TW":
        data = fetch(TWSE, response="json", date=day.strftime("%Y%m%d"), type="ALLBUT0999").json()
        if data.get("stat", "").lower() != "ok" or market_date(data.get("date")) != day:
            raise ValueError("證交所指定交易日行情尚未可用")
        table = next((t for t in data.get("tables", []) if
                      {"證券代號", "收盤價", "成交股數"} <= set(t.get("fields", []))), None)
        if not table:
            raise ValueError("證交所缺少收盤表")
        rows = [dict(zip(table["fields"], row)) for row in table["data"]]
        keys = ("證券代號", "收盤價", "成交股數", "開盤價", "最高價", "最低價")
    else:
        rows = [row for row in fetch(TPEX).json() if market_date(field(row, "Date", "日期")) == day]
        keys = ("SecuritiesCompanyCode", "Close", "TradingShares", "Open", "High", "Low")
    result = {}
    for row in rows:
        try:
            if market == "TWO":
                code = field(row, keys[0], "SecuritiesCode", "Code")
                close = number(field(row, keys[1], "ClosingPrice", "ClosePrice"))
                volume = number(field(row, keys[2], "TradingVolume", "TradeVolume"))
                prices = [number(field(row, key, alt)) for key, alt in
                          zip(keys[3:], ("OpeningPrice", "HighestPrice", "LowestPrice"))]
            else:
                code = row[keys[0]]
                close, volume, *prices = [number(row[key]) for key in keys[1:]]
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0 and volume > 0 and min(prices) > 0:
            result[str(code).strip()] = (close, int(volume), *prices)
    if not result:
        raise ValueError("指定日期無可驗證正式收盤資料")
    return result


def historical_candles(code, market, basis):
    symbol = f"{code}.{market}"
    chart = fetch(YAHOO + symbol, interval="1d", range="6mo").json()["chart"]["result"][0]
    quotes = chart["indicators"]["quote"][0]
    history = {}
    for index, timestamp in enumerate(chart["timestamp"]):
        day = datetime.fromtimestamp(timestamp, TZ).date()
        if day >= basis:
            continue
        raw_close = quotes["close"][index]
        if raw_close is None or number(raw_close) <= 0:
            continue
        candle = {"date": day.isoformat(), "close": number(raw_close)}
        for key in ("open", "high", "low", "volume"):
            values = quotes.get(key) or []
            value = values[index] if index < len(values) else None
            candle[key] = number(value) if value is not None else None
        history[day] = candle
    return history


def chart_points(history, latest):
    points = [history[day] for day in sorted(history)][-48:] + [latest]
    prices = [point["close"] for point in points]
    visible = []
    for index in range(max(0, len(points) - 30), len(points)):
        averages = {f"ma{n}": round(sum(prices[index + 1 - n:index + 1]) / n, 2)
                    for n in (5, 10, 20) if index + 1 >= n}
        visible.append({**points[index], **averages})
    return visible


def stock(item, theme, basis, closes, previous, mode):
    code, market = item["code"], item["market"]
    if code not in closes[market]:
        raise ValueError("缺指定日期官方收盤及成交量")
    close, volume, opening, high, low = closes[market][code]
    history = historical_candles(code, market, basis)
    if len(history) < 19 or previous not in history:
        raise ValueError("歷史日 K 不足或缺前一交易日")
    prior = [history[day] for day in sorted(history)[-19:]]
    ma = {n: (sum(candle["close"] for candle in prior[-(n - 1):]) + close) / n for n in (5, 10, 20)}
    if not all(close > average for average in ma.values()):
        return None
    vols = [candle["volume"] for candle in prior[-5:]]
    ratio = volume / (sum(vols) / 5) if all(v is not None and v > 0 for v in vols) else None
    extension = (close / ma[20] - 1) * 100
    change = (close / history[previous]["close"] - 1) * 100
    risk = ["股價跌破本報告基準日低點或 MA5 時，取消觀察"]
    if extension >= 10:
        risk.append("距 MA20 已逾 10%，留意乖離")
    if ratio is None:
        risk.append("前五日均量缺值")
    elif ratio < 1:
        risk.append("成交量低於前五日均量")
    if close < opening:
        risk.append("收盤低於開盤，留意賣壓")
    latest = {"date": basis.isoformat(), "open": opening, "high": high, "low": low,
              "close": close, "volume": volume}
    return {**item, **theme, "candles": chart_points(history, latest), "price": close, "volume": volume, "open": opening, "high": high, "low": low,
            "quote_date": basis.isoformat(), "quote_time": datetime.combine(basis, time(13, 30), TZ).isoformat(),
            "source": ("TWSE" if market == "TW" else "TPEx") + " 正式日行情；Yahoo Finance 歷史未還原日 K",
            "source_url": TWSE if market == "TW" else TPEX,
            **{f"ma{n}": round(v, 2) for n, v in ma.items()},
            "above_ma20_pct": round(extension, 2), "change_pct": round(change, 2),
            "volume_ratio": round(ratio, 2) if ratio is not None else None, "risks": risk,
            "watch": f"{'開盤後' if mode == 'pre' else '下一交易日'}若守住 MA5 {ma[5]:.2f}，再觀察是否帶量突破 {high:g}；跌破 {low:g} 取消觀察。"}


def yahoo(symbol, cutoff):
    chart = fetch(YAHOO + symbol, interval="1d", range="10d").json()["chart"]["result"][0]
    meta = chart["meta"]
    zone = ZoneInfo(meta["exchangeTimezoneName"])
    local = cutoff.astimezone(zone)
    quotes = chart["indicators"]["quote"][0]["close"]
    # US regular equity/index closes have occurred by 16:00 New York time.
    # For FX, conservatively use a completed source-calendar day.
    usable_through = local.date()
    if symbol == "TWD=X" or local.time() < time(16):
        usable_through -= timedelta(days=1)
    days = {}
    for stamp, close in zip(chart["timestamp"], quotes):
        day = datetime.fromtimestamp(stamp, zone).date()
        if close is not None and day <= usable_through and number(close) > 0:
            days[day] = close
    if len(days) < 2:
        raise ValueError("缺兩筆完整日 K")
    prior, latest = sorted(days)[-2:]
    if (local.date() - latest).days > 5:
        raise ValueError("日行情過期")
    return {"value": days[latest], "change_pct": round((days[latest] / days[prior] - 1) * 100, 2),
            "date": latest.isoformat(), "timezone": str(zone),
            "detail": "最近已完成日 K；日期依來源時區"}


def night(day, previous):
    rows = fetch(TAIFEX).json()
    eligible = [r for r in rows if r.get("Contract", "").strip() == "TX"
                and market_date(r["Date"]) == day
                and r.get("TradingSession", "").strip() in ("盤後", "盤後交易時段", "After Hours")]
    def month(row):
        return str(field(row, "ContractMonth(Week)", "ContractMonthWeek")).strip()
    eligible = [r for r in eligible if re.fullmatch(r"\d{6}", month(r))]
    if not eligible:
        raise ValueError("期交所尚無本交易日 TX 月契約夜盤")
    nearest = min(eligible, key=month)
    close = number(field(nearest, "Close", "ClosingPrice", "Last"))
    opening = number(nearest["Open"])
    if min(close, opening) <= 0:
        raise ValueError("近月夜盤缺有效開收盤值")
    return {"value": close, "change_pct": round((close / opening - 1) * 100, 2),
            "date": day.isoformat(), "as_of": datetime.combine(previous + timedelta(days=1), time(5), TZ).isoformat(),
            "detail": f"TX {month(nearest)} 夜盤收盤，漲跌相對該夜盤開盤"}


def rss(url, cutoff):
    root = ElementTree.fromstring(fetch(url).content)
    channel = root.find("./channel")
    if channel is None:
        raise ValueError("RSS 頻道格式異常")
    items = []
    for entry in channel.findall("item"):
        try:
            stamp = parsedate_to_datetime(entry.findtext("pubDate", ""))
        except (TypeError, ValueError):
            continue
        if stamp.tzinfo is None:
            continue
        if cutoff - timedelta(days=3) <= stamp <= cutoff:
            items.append({"title": entry.findtext("title"), "url": entry.findtext("link"),
                          "as_of": stamp.astimezone(TZ).isoformat()})
    return {"items": items[:6], "detail": "近 72 小時來源公告" if items else "近 72 小時未見此來源更新"}


def events(cutoff):
    content = re.sub(r"\r?\n[ \t]", "", fetch(BLS).text)
    if "BEGIN:VCALENDAR" not in content or "BEGIN:VEVENT" not in content:
        raise ValueError("BLS 行事曆格式異常")
    events = []
    parsed = 0
    for event in re.findall(r"BEGIN:VEVENT\s*(.*?)END:VEVENT", content, re.S):
        start = re.search(r"^DTSTART(?P<params>[^:]*):(?P<value>\d{8}T\d{6}Z?)\s*$", event, re.M)
        title = re.search(r"^SUMMARY[^:]*:(.*)$", event, re.M)
        if not start or not title:
            continue
        raw = start["value"]
        if raw.endswith("Z"):
            zone = ZoneInfo("UTC")
        elif "TZID=America/New_York" in start["params"] or "TZID=US/Eastern" in start["params"]:
            zone = ZoneInfo("America/New_York")
        else:
            continue
        stamp = datetime.strptime(raw.rstrip("Z"), "%Y%m%dT%H%M%S").replace(tzinfo=zone)
        parsed += 1
        if cutoff <= stamp < cutoff + timedelta(hours=36):
            events.append({"title": title[1].strip(), "as_of": stamp.astimezone(TZ).isoformat(), "url": BLS})
    if not parsed:
        raise ValueError("BLS 事件時區或日期無法核實")
    return {"items": sorted(events, key=lambda e: e["as_of"]),
            "detail": "未來 36 小時內的 BLS 預定發布時間" if events else "解析後無未來 36 小時可確認的 BLS 事件"}


def context(day, previous, cutoff):
    sources = [(label, YAHOO + symbol, yahoo, (symbol, cutoff)) for label, symbol in US.items()]
    sources.extend((label, url, rss, (url, cutoff)) for label, url in FEEDS.items())
    sources.extend([("台指期夜盤", TAIFEX, night, (day, previous)), ("重大事件（BLS）", BLS, events, (cutoff,))])
    result = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = [(label, url, pool.submit(fn, *args)) for label, url, fn, args in sources]
        for label, url, job in pending:
            entry = {"url": url}
            try:
                entry.update(job.result(), status="可用")
            except Exception as exc:
                entry.update(status="資料缺失", detail=str(exc))
            result[label] = {**entry, "checked_at": datetime.now(TZ).isoformat()}
    return result


def archive_path(mode, scheduled):
    return Path("reports") / scheduled.date().isoformat() / f"{mode}_{scheduled:%H%M}.json"


def save(mode, report):
    scheduled = datetime.fromisoformat(report["scheduled_at"])
    archive = archive_path(mode, scheduled)
    latest = Path("reports") / f"ai_{mode}_latest.json"
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    paths = [archive]
    old = json.loads(latest.read_text(encoding="utf-8")) if latest.exists() else {}
    if old.get("scheduled_at", "") <= report["scheduled_at"]:
        paths.append(latest)
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(payload, encoding="utf-8")
        temp.replace(path)
    print(payload)


def recover(now):
    from ai_recommend import run as run_intraday

    day = now.date()
    if not trading_day(day):
        return
    for mode, hour, minute in (("pre", 8, 15), ("recommend", 9, 15), ("recommend", 11, 15),
                               ("recommend", 13, 15), ("close", 16, 0)):
        scheduled = datetime.combine(day, time(hour, minute), TZ)
        if now < scheduled or archive_path(mode, scheduled).is_file():
            continue
        if mode == "recommend":
            run_intraday(now, scheduled)
        else:
            run(mode, now)



def run(mode, now, preview=False):
    day = now.date()
    if not trading_day(day):
        print("交易日曆顯示休市，本次不更新。")
        return 0
    earliest_close = time(13, 30) if preview else time(16)
    before_close = mode == "close" and now.time() < earliest_close
    outside_pre = mode == "pre" and not preview and now.time() < time(8, 5)
    if before_close or outside_pre:
        print("已離開或尚未到達指定時段，本次不更新。")
        return 0
    scheduled = datetime.combine(day, time(8, 15) if mode == "pre" else time(16), TZ)
    if not preview and archive_path(mode, scheduled).is_file():
        return 0
    previous = adjacent(day, -1)
    basis = day if mode == "close" else previous
    prior = adjacent(basis, -1)
    cutoff = min(now, datetime.combine(day, time(8, 15), TZ)) if mode == "pre" else now
    report = {"generated_at": now.isoformat(), "scheduled_at": scheduled.isoformat(), "trade_date": day.isoformat(),
              "quote_date": basis.isoformat(), "as_of": cutoff.isoformat(), "mode": mode,
              "candidates": [], "errors": {}, "sources": {},
              "watch_date": (adjacent(day, 1) if mode == "close" else day).isoformat()}
    if mode == "pre":
        report["sources"] = context(day, previous, cutoff)
        indicators = [report["sources"][key].get("change_pct") for key in ("費半", "台積電 ADR", "台指期夜盤")]
        if any(v is None for v in indicators):
            report["analysis"] = "半導體或夜盤訊號缺漏，開盤先確認量價與題材強弱。"
        elif all(v > 0 for v in indicators):
            report["analysis"] = "費半、台積電 ADR 與台指期夜盤皆走強，觀察 AI 股是否帶量延續。"
        elif all(v < 0 for v in indicators):
            report["analysis"] = "三項訊號均弱，等量價止穩後再觀察。"
        else:
            report["analysis"] = "半導體與台指期訊號分歧，等開盤確認方向。"
        fx = report["sources"]["美元／台幣"].get("change_pct")
        if fx is not None:
            direction = "走貶" if fx > 0 else "走升" if fx < 0 else "持平"
            report["analysis"] += f"美元／台幣最近完整日 K 變動 {fx:+g}%，台幣{direction}。"
        if report["sources"]["重大事件（BLS）"].get("items") or report["sources"]["重大事件（Fed 貨幣政策）"].get("items") or report["sources"]["國際情勢（聯合國新聞）"].get("items"):
            report["analysis"] += "有事件或國際消息更新，開盤前核對下列來源與發布時間。"
    closes = {}
    for market, url in (("TW", TWSE), ("TWO", TPEX)):
        entry = {"url": url}
        try:
            closes[market] = official(market, basis)
            entry.update(status="可用", date=basis.isoformat())
        except Exception as exc:
            entry.update(status="資料缺失", detail=str(exc))
        report["sources"][market] = {**entry, "checked_at": datetime.now(TZ).isoformat()}
    try:
        universe, themes = discover()
    except Exception as exc:
        report["errors"]["AI 題材名冊"] = str(exc)
        universe, themes = {}, {}
    if not closes:
        report["errors"]["行情"] = "兩市場指定交易日的官方收盤資料皆無法核實"
    codes = sorted(themes, key=lambda c: (c not in SEED, c))[:120]
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {code: pool.submit(stock, universe[code], themes[code], basis, closes, prior, mode)
                for code in codes if universe[code]["market"] in closes}
        for code, job in jobs.items():
            try:
                if (candidate := job.result()) is not None:
                    report["candidates"].append(candidate)
            except Exception as exc:
                report["errors"][code] = str(exc)
    if mode == "pre":
        broad = [report["sources"][key].get("change_pct") for key in ("道瓊", "標普 500", "那斯達克綜合", "羅素 2000")]
        valid = [change for change in broad if change is not None]
        report["analysis"] += f"美股四大指數有 {len(valid)} 項可核對，其中 {sum(v > 0 for v in valid)} 項上漲、{sum(v < 0 for v in valid)} 項下跌。"
        for candidate in report["candidates"]:
            if len(valid) < 4 or any(v is None for v in indicators) or sum(v < 0 for v in valid) >= 3:
                candidate["watch"] += " 市場訊號偏弱或缺漏，先等開盤量價確認。"
        report["candidates"].sort(key=lambda x: (abs(x["above_ma20_pct"] - 3), -(x["volume_ratio"] or 0), x["code"]))
    else:
        report["candidates"].sort(key=lambda x: (-x["above_ma20_pct"], x["code"]))
    report["candidates"] = report["candidates"][:10]
    partial = report["errors"] or any(s["status"] != "可用" for s in report["sources"].values())
    report["status"] = "部分資料缺失" if partial else "完成"
    if mode == "pre" and len(report["candidates"]) < 3:
        report["status"] += "／可驗證候選不足 3 檔"
    if mode == "pre" and now.time() >= time(9):
        report["status"] = "開盤後補發／" + report["status"]
        report["analysis"] = "本報告在開盤後產生，市場與新聞資料以 08:15 為截止點；題材名冊以執行時取得者為準。 " + report["analysis"]
    if preview:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        save(mode, report)
    return 0


def timing_gate(mode, now):
    """Use Taipei wall time for the capture and publication deadline."""
    slot = time.fromisoformat(os.environ["REPORT_SLOT"])
    scheduled = datetime.combine(now.date(), slot, TZ)
    deadline = scheduled + timedelta(minutes=1)
    if mode == "budget":
        remaining = int((deadline - now).total_seconds())
        print(max(0, min(remaining, 60)))
        return 0
    start = scheduled - timedelta(minutes=10) if slot == time(8, 15) else scheduled
    if now >= deadline:
        print("已超過發布時段，略過本次報告")
        return 1
    delay = (start - now).total_seconds()
    if delay > 0:
        clock.sleep(delay)
    return 0 if datetime.now(TZ) < deadline else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("pre", "close", "calendar", "recover", "wait", "budget"))
    parser.add_argument("--preview", action="store_true", help="只顯示結果，不寫入看板")
    args = parser.parse_args()
    now = datetime.now(TZ)
    if args.mode in ("wait", "budget"):
        raise SystemExit(timing_gate(args.mode, now))
    if args.mode == "recover":
        recover(now)
        return
    if args.mode == "calendar":
        if not trading_day(now.date()):
            print("台股休市，保留上一份盤中報告。")
            return
        output = os.environ.get("GITHUB_OUTPUT")
        if output:
            with open(output, "a", encoding="utf-8") as stream:
                print("open=true", file=stream)
        return
    raise SystemExit(run(args.mode, now, args.preview))


if __name__ == "__main__":
    main()
