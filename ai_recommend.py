import json, os, re, math
from pathlib import Path
from datetime import datetime, time
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

TZ=ZoneInfo("Asia/Taipei")
S=requests.Session()
S.headers.update({"User-Agent":"Mozilla/5.0"})
SEED={"2330":"AI晶片","2308":"電源","2317":"AI伺服器","2383":"PCB材料","2368":"PCB","3037":"PCB","3017":"散熱","3324":"散熱","3653":"散熱","6510":"半導體測試","3443":"ASIC","3661":"ASIC","6669":"AI伺服器","3231":"AI伺服器","2376":"AI伺服器","2356":"AI伺服器","2454":"AI晶片","3013":"機構件","8299":"網通","6274":"散熱"}
KEY=re.compile(r"人工智慧|生成式AI|AI伺服器|AI晶片|GPU|ASIC|HPC|高效能運算|CoWoS|HBM|液冷",re.I)

def api(url):
    r=S.get(url,timeout=25);r.raise_for_status()
    data=r.json()
    if not isinstance(data,list):raise ValueError("官方資料格式異常")
    return data

def discover(errors=None):
    allow_partial = errors is not None
    errors = {} if errors is None else errors
    markets=[("TW","https://openapi.twse.com.tw/v1/opendata/t187ap03_L","https://openapi.twse.com.tw/v1/opendata/t187ap04_L"),
             ("TWO","https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O","https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O")]
    universe={};themes={}
    for market,roster,announcements in markets:
        try:
            rows = api(roster)
        except Exception as exc:
            if not allow_partial:
                raise
            errors[market + " 名冊"] = str(exc)
            continue
        for row in rows:
            code=str(row.get("公司代號","")).strip()
            if re.fullmatch(r"[1-9][0-9]{3}",code):
                universe[code]={"code":code,"name":str(row.get("公司簡稱") or row.get("公司名稱") or ""),"market":market}
        try:
            for row in api(announcements):
                code=str(row.get("公司代號","")).strip()
                headline=str(row.get("主旨") or row.get("主旨 ") or "")
                if code in universe and universe[code]["market"]==market and KEY.search(headline):
                    themes[code]={"theme":"AI公告關鍵字","evidence":headline[:90],"confidence":"待人工核實"}
        except Exception as exc:
            errors[market + " 公告"] = str(exc)
    if len(universe)<1000:
        if not allow_partial:
            raise ValueError("上市櫃股票名冊不足")
        errors["名冊覆蓋"] = "上市櫃股票名冊不足"
    for code,category in SEED.items():
        if code in universe:themes[code]={"theme":category,"evidence":"人工初始主題名單","confidence":"待覆核"}
    return universe,themes

def bars(code,market,interval,period,timeout=18):
    r=S.get("https://query1.finance.yahoo.com/v8/finance/chart/"+code+"."+market,
        params={"interval":interval,"range":period},timeout=timeout)
    r.raise_for_status();data=r.json()["chart"]
    if not data.get("result"):raise ValueError("無行情")
    x=data["result"][0];q=x["indicators"]["quote"][0]
    return [(datetime.fromtimestamp(t,TZ),float(v),float(q["volume"][i] or 0))
        for i,t in enumerate(x.get("timestamp") or [])
        if (v:=q["close"][i]) is not None and math.isfinite(float(v)) and v>0]

def history(item, day):
    daily = [bar for bar in bars(item["code"], item["market"], "1d", "3mo")
             if bar[0].date() < day]
    if len(daily) < 20:
        raise ValueError("完整日K不足")
    closes = [bar[1] for bar in daily]
    return {str(n): sum(closes[-(n-1):]) for n in (5, 10, 20)}


def prepare(day):
    errors = {}
    universe, themes = discover(errors)
    codes = sorted(themes, key=lambda code: (code not in SEED, code))[:120]
    history_sums = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        jobs = {pool.submit(history, universe[code], day): code for code in codes}
        for job in as_completed(jobs):
            code = jobs[job]
            try:
                history_sums[code] = job.result()
            except Exception as exc:
                errors[code + " 歷史行情"] = str(exc)
    return {"trade_date": day.isoformat(), "universe": universe, "themes": themes,
            "codes": codes, "history_sums": history_sums, "errors": errors}


def scan(item, theme, now, history_sums=None, observed=None):
    code=item["code"];market=item["market"]
    minute=[b for b in bars(code,market,"1m","1d",timeout=3) if b[0].date()==now.date() and b[0]<=now]
    if not minute:raise ValueError("無當日盤中報價")
    stamp,price,_=minute[-1];age=(now-stamp).total_seconds()/60
    if not 0<=age<=10:raise ValueError(f"報價過期（最新 {stamp:%H:%M:%S}）")
    volume = int(sum(b[2] for b in minute))
    if observed is not None:
        observed[code] = {**item, "price": price, "intraday_volume": volume,
                          "quote_time": stamp.isoformat(), "source": "Yahoo Finance chart API"}
    sums = history(item, now.date()) if history_sums is None else history_sums
    if not sums:
        return None
    ma={int(n):(total+price)/int(n) for n,total in sums.items()}
    if not all(price>ma[n] for n in ma):return None
    return {**item,**theme,"price":round(price,2),
        **{"ma"+str(n):round(ma[n],2) for n in ma},
        "above_ma20_pct":round((price/ma[20]-1)*100,2),
        "intraday_volume":int(sum(b[2] for b in minute)),
        "quote_time":stamp.isoformat(),"source":"Yahoo Finance chart API",
        "note":"技術觀察候選，非買進建議"}

def run(now, scheduled, prepared=None):
    from ai_sessions import archive_path, save

    if archive_path("recommend", scheduled).exists():
        return
    cutoff = min(now, scheduled)
    report_day = scheduled.date()
    report={"generated_at":now.isoformat(),"scheduled_at":scheduled.isoformat(),"trade_date":report_day.isoformat(),"scope":"上市櫃全市場公司名冊",
            "selection":"AI人工主題清單及官方公告關鍵字，需核實供應鏈",
            "rule":"盤中價格分別高於MA5、MA10、MA20",
            "candidates":[],"errors":{}}
    try:
        snapshot = prepared if prepared is not None else prepare(report_day)
        if snapshot["trade_date"] != report_day.isoformat():
            raise ValueError("盤前準備資料日期不符")
        universe, themes = snapshot["universe"], snapshot["themes"]
        codes = snapshot["codes"]
        report["errors"].update(snapshot["errors"])
        observed = {}
        report.update(universe_count=len(universe),theme_candidates=len(themes),
            scanned_count=len(codes),coverage="最多120檔AI題材候選，不是全部股票逐檔抓盤中行情")
        with ThreadPoolExecutor(max_workers=24) as pool:
            jobs={pool.submit(scan,universe[c],themes[c],cutoff,
                              snapshot["history_sums"].get(c, {}),observed):c for c in codes}
            for job in as_completed(jobs):
                try:
                    item=job.result()
                    if item:report["candidates"].append(item)
                except Exception as exc:report["errors"][jobs[job]]=str(exc)
        report["candidates"].sort(key=lambda x:x["above_ma20_pct"],reverse=True)
        report["candidates"]=report["candidates"][:10]
        report["available_quotes"] = [observed[c] for c in codes if c in observed]
        report["status"] = "部分資料缺失" if report["errors"] else "完成"
    except Exception as exc:report["status"]="資料來源失敗";report["fatal_error"]=str(exc)
    if (now - scheduled).total_seconds() > 600:
        report["status"] = "延遲補發／" + report["status"]
        report["analysis"] = "分鐘行情以原定時段為準；題材名冊為執行時取得。"
    save("recommend", report)


def main():
    now = datetime.now(TZ)
    slot = os.environ.get("REPORT_SLOT")
    if not slot and not time(9) <= now.time() <= time(13, 35):
        print("請在盤中手動執行，或使用補發流程。")
        return
    scheduled = datetime.combine(now.date(), time.fromisoformat(slot), TZ) if slot else now
    snapshot_path = os.environ.get("AI_PREPARED_PATH")
    if snapshot_path and os.environ.get("AI_PREPARE") == "1":
        Path(snapshot_path).write_text(json.dumps(prepare(scheduled.date())), encoding="utf-8")
        return
    snapshot = None
    if snapshot_path:
        try:
            snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            snapshot = {"trade_date": scheduled.date().isoformat(), "universe": {},
                        "themes": {}, "codes": [], "history_sums": {},
                        "errors": {"開報前準備": "名冊與歷史行情未準備完成"}}
    run(now, scheduled, snapshot)


if __name__ == "__main__":
    main()
