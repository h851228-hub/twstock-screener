
import json
import math
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

TZ = ZoneInfo("Asia/Taipei")

STOCKS = {
    "2330": "台積電",
    "2308": "台達電",
    "2317": "鴻海",
    "2383": "台光電",
    "2368": "金像電",
    "3037": "欣興",
    "3044": "健鼎",
    "3189": "景碩",
    "3017": "奇鋐",
    "3324": "雙鴻",
    "3653": "健策",
    "6510": "精測",
    "3443": "創意",
    "3661": "世芯-KY",
    "6669": "緯穎",
    "3231": "緯創",
    "2376": "技嘉",
    "2356": "英業達",
    "2454": "聯發科",
    "3013": "晟銘電",
}

HEADERS = {"User-Agent": "Mozilla/5.0"}
MAX_DELAY_MINUTES = 10


def get_bars(code, interval, period):
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + code + ".TW"
    )

    response = requests.get(
        url,
        params={"interval": interval, "range": period},
        headers=HEADERS,
        timeout=20,
    )
    response.raise_for_status()

    data = response.json()["chart"]["result"]
    if not data:
        raise ValueError("沒有行情資料")

    data = data[0]
    quote = data["indicators"]["quote"][0]

    bars = []
    for timestamp, close, volume in zip(
        data.get("timestamp", []),
        quote["close"],
        quote["volume"],
    ):
        if close is None or not math.isfinite(close):
            continue

        bars.append({
            "time": datetime.fromtimestamp(timestamp, TZ),
            "close": float(close),
            "volume": int(volume or 0),
        })

    return bars


def scan(code, name, now):
    minute_bars = get_bars(code, "1m", "1d")

    today = [
        bar for bar in minute_bars
        if bar["time"].date() == now.date()
        and bar["time"] <= now
    ]

    if not today:
        raise ValueError("沒有今天的盤中報價")

    latest = today[-1]
    delay = (now - latest["time"]).total_seconds() / 60

    if delay < 0 or delay > MAX_DELAY_MINUTES:
        raise ValueError("報價延遲或過期")

    price = latest["close"]

    daily_bars = get_bars(code, "1d", "3mo")
    history = [
        bar["close"]
        for bar in daily_bars
        if bar["time"].date() < now.date()
    ]

    if len(history) < 20:
        raise ValueError("歷史日K不足")

    ma5 = (sum(history[-4:]) + price) / 5
    ma10 = (sum(history[-9:]) + price) / 10
    ma20 = (sum(history[-19:]) + price) / 20

    if not (price > ma5 and price > ma10 and price > ma20):
        return None

    return {
        "股票代號": code,
        "股票名稱": name,
        "最新價格": round(price, 2),
        "MA5": round(ma5, 2),
        "MA10": round(ma10, 2),
        "MA20": round(ma20, 2),
        "高於MA20百分比": round(
            (price / ma20 - 1) * 100, 2
        ),
        "報價時間": latest["time"].isoformat(),
        "盤中累計成交股數": sum(
            bar["volume"] for bar in today
        ),
        "資料來源": "Yahoo Finance",
    }


def main():
    now = datetime.now(TZ)

    result = {
        "執行時間": now.isoformat(),
        "選股條件": "股價 > MA5、MA10、MA20",
        "均線計算": "當日盤中價加上前N-1日收盤價",
        "符合股票": [],
        "資料錯誤": {},
    }

    if (
        now.weekday() >= 5
        or not time(9, 0) <= now.time() <= time(13, 35)
    ):
        result["狀態"] = "非一般交易時段"
    else:
        with ThreadPoolExecutor(max_workers=5) as pool:
            tasks = {
                pool.submit(scan, code, name, now): code
                for code, name in STOCKS.items()
            }

            for task in as_completed(tasks):
                code = tasks[task]
                try:
                    stock = task.result()
                    if stock:
                        result["符合股票"].append(stock)
                except Exception as error:
                    result["資料錯誤"][code] = str(error)

        result["符合股票"].sort(
            key=lambda x: x["高於MA20百分比"],
            reverse=True,
        )

        result["符合股票"] = result["符合股票"][:5]

        if len(result["資料錯誤"]) == len(STOCKS):
            result["狀態"] = "全部行情不可用"
        elif result["資料錯誤"]:
            result["狀態"] = "部分行情不可用"
        else:
            result["狀態"] = "篩選完成"

    Path("reports").mkdir(exist_ok=True)

    Path("reports/ai_intraday_latest.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
