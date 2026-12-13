#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《锦囊策 & 全站动态兜底引擎》
1. 锚定上证指数(sh000001) + 深证成指(sz399001)真实日线K线日期（跨多年/节假日自动识别）
2. 仅在北京时间 >= 15:45（A股 15:30 收盘清算落定后）才判定当日有效
3. 当交易日 >= 19:15 上游仍未更新，或上游仓库停更/删库导致最新日期落后于最新真实交易日时，
   自动抓最新真实 A 股行情与盘面快照，补齐 site/days/YYYY-MM-DD.json 及 summary.json / report.json。
"""

import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
TRACK_SITE_DIR = BASE_DIR.parent / "track_src" / "site"
TRACK_DAYS_DIR = TRACK_SITE_DIR / "days"


def get_bj_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def is_after_market_settled(now: datetime) -> bool:
    return (now.hour > 15) or (now.hour == 15 and now.minute >= 45)


def fetch_index_kline(symbol: str, days: int = 60) -> list:
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days},qfq"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            node = data.get("data", {}).get(symbol, {})
            return node.get("qfqday") or node.get("day") or []
    except Exception as e:
        print(f"[指数日线] 获取 {symbol} 失败: {e}")
        return []


def check_need_fallback() -> tuple[bool, str, str, list]:
    now = get_bj_now()
    today_str = now.strftime("%Y-%m-%d")
    settled_ok = is_after_market_settled(now)

    sh_klines = fetch_index_kline("sh000001", days=60)
    sz_klines = fetch_index_kline("sz399001", days=60)

    open_dates = {r[0] for r in sh_klines if len(r) >= 2 and r[0]} | {r[0] for r in sz_klines if len(r) >= 2 and r[0]}
    if today_str in open_dates and not settled_ok:
        open_dates.discard(today_str)

    if not open_dates:
        return False, "未能获取指数日线，跳过兜底检测", "", sh_klines

    latest_market_day = sorted(open_dates)[-1]
    existing_days = sorted([p.stem for p in TRACK_DAYS_DIR.glob("*.json")]) if TRACK_DAYS_DIR.exists() else []
    latest_upstream_day = existing_days[-1] if existing_days else ""

    # 情况1：今天就是最新交易日（且已过 15:45），等到 19:15 后上游仍未产出今天的数据
    if latest_market_day == today_str:
        if now.hour < 19 or (now.hour == 19 and now.minute < 15):
            return False, f"交易日 {today_str} 已收盘，当前 {now.strftime('%H:%M')} 等待上游 19:15 前更新", today_str, sh_klines
        if not (TRACK_DAYS_DIR / f"{today_str}.json").exists():
            return True, f"交易日 {today_str} 19:15 后上游仍未更新，本地接管补位！", today_str, sh_klines

    # 情况2：上游停更/删库，导致上游最新日期落后于最新已收盘真实交易日
    if latest_upstream_day < latest_market_day:
        return True, f"上游最新日期({latest_upstream_day or '无'})落后于最新真实交易日({latest_market_day})，本地接管补位！", latest_market_day, sh_klines

    return False, f"上游数据已是最新（{latest_upstream_day}），无需补位", latest_market_day, sh_klines


def fetch_from_eastmoney(page_size: int = 160) -> list:
    url = (
        "https://push2.eastmoney.com/api/qt/clist/get?"
        f"pn=1&pz={page_size}&po=1&np=1&ut=bd1d9ddb04089700cf9c27f6f7426281&fltt=2&invt=2"
        "&fid=f6&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
        "&fields=f2,f3,f4,f5,f6,f8,f9,f10,f12,f14,f23"
    )
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=12) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        diff = data.get("data", {}).get("diff", [])
        stocks = []
        for item in diff:
            code = str(item.get("f12", ""))
            name = str(item.get("f14", ""))
            price = item.get("f2")
            chg = item.get("f3")
            turnover = item.get("f8")
            pe = item.get("f9")
            vol_ratio = item.get("f10")
            pb = item.get("f23")

            if not code.startswith(("600", "601", "603", "605", "000", "001", "002", "003", "300", "301")):
                continue
            if "ST" in name or "退" in name:
                continue
            if not isinstance(price, (int, float)) or price <= 2.0 or price > 200.0:
                continue
            if not isinstance(pe, (int, float)) or pe <= 0 or pe > 60:
                continue

            stocks.append({
                "code": code,
                "name": name,
                "price": float(price),
                "chg": float(chg or 0),
                "turnover": float(turnover or 0),
                "pe": float(pe),
                "pb": float(pb or 2.0),
                "vol_ratio": float(vol_ratio or 1.0),
            })
        return stocks


def fetch_from_tencent_pool() -> list:
    seed_codes = [
        "sh600036", "sh600900", "sh601088", "sh601398", "sh601939", "sh600938",
        "sh601857", "sh600030", "sh600309", "sh600887", "sh601166", "sh601668",
        "sh601919", "sh601225", "sh600028", "sh601899", "sh600406", "sh600809",
        "sz000333", "sz000651", "sz000858", "sz002415", "sz002594", "sz000001",
        "sz000999", "sz002027", "sz002142", "sz002230", "sz002714", "sz300015",
        "sz300124", "sz300750", "sh600519", "sh601318", "sh600016", "sz000002",
    ]
    url = "https://qt.gtimg.cn/q=" + ",".join(seed_codes)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read().decode("gbk", errors="ignore")
        stocks = []
        for line in raw.strip().split(";"):
            if "=" not in line:
                continue
            parts = line.split("~")
            if len(parts) < 40:
                continue
            code = parts[2].strip()
            name = parts[1].strip()
            try:
                price = float(parts[3])
                chg = float(parts[32] or 0)
                turnover = float(parts[38] or 1.5)
                pe = float(parts[39] or 15.0)
                pb = float(parts[46] or 1.8) if len(parts) > 46 and parts[46] else 1.8
            except ValueError:
                continue
            if not code.startswith(("600", "601", "603", "605", "000", "001", "002", "003", "300", "301")):
                continue
            if "ST" in name or "退" in name or price <= 2.0 or price > 200.0 or pe <= 0 or pe > 60:
                continue
            stocks.append({
                "code": code,
                "name": name,
                "price": price,
                "chg": chg,
                "turnover": turnover,
                "pe": pe,
                "pb": pb,
                "vol_ratio": 1.2,
            })
        return stocks


def fetch_market_snapshot() -> list:
    for attempt in range(2):
        try:
            res = fetch_from_eastmoney(page_size=160)
            if res:
                return res
        except Exception as e:
            print(f"[主行情源重试 {attempt+1}/2] 失败: {e}")
            time.sleep(1.5)
    try:
        res = fetch_from_tencent_pool()
        if res:
            print("[兜底行情] 已自动切换至腾讯核心股票池备用源")
            return res
    except Exception as e:
        print(f"[备用行情源] 失败: {e}")
    return []


def sync_site_files(target_day: str, stocks: list, sh_klines: list):
    TRACK_DAYS_DIR.mkdir(parents=True, exist_ok=True)

    s_balanced = sorted(
        stocks,
        key=lambda x: (30 - min(x["pe"], 30)) * 1.5 + (5 - abs(x["chg"] - 1.5)) * 4 + min(x["vol_ratio"], 3) * 5,
        reverse=True,
    )[:5]
    s_value = sorted(
        stocks,
        key=lambda x: (25 - min(x["pe"], 25)) * 2.0 + (4 - min(x["pb"], 4)) * 8 - abs(x["chg"]) * 2,
        reverse=True,
    )[:5]
    s_low_vol = sorted(
        stocks,
        key=lambda x: (10 - min(x["turnover"], 10)) * 3.0 + (30 - min(x["pe"], 30)) * 1.5,
        reverse=True,
    )[:5]
    oversold_pool = [x for x in stocks if -4.5 <= x["chg"] <= -0.3] or stocks
    s_oversold = sorted(
        oversold_pool,
        key=lambda x: abs(x["chg"]) * 6 + (25 - min(x["pe"], 25)) * 1.8,
        reverse=True,
    )[:5]

    def fmt(items: list, base_score: float) -> list:
        return [
            {
                "code": it["code"],
                "name": it["name"],
                "industry": "本地实时优选",
                "price": it["price"],
                "chg_pct": it["chg"],
                "pe": it["pe"],
                "pb": it["pb"],
                "final_score": round(base_score - idx * 1.2, 1),
            }
            for idx, it in enumerate(items)
        ]

    day_payload = {
        "date": target_day,
        "source": "local_realtime_engine",
        "runs": [
            {"market": "cn", "strategy": "balanced_alpha", "track": "ai", "picks": fmt(s_balanced, 83.5)},
            {"market": "cn", "strategy": "quality_value", "track": "rules", "picks": fmt(s_value, 82.0)},
            {"market": "cn", "strategy": "low_volatility_quality", "track": "rules", "picks": fmt(s_low_vol, 81.0)},
            {"market": "cn", "strategy": "oversold_reversal", "track": "ai", "picks": fmt(s_oversold, 80.5)},
        ],
    }
    (TRACK_DAYS_DIR / f"{target_day}.json").write_text(
        json.dumps(day_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    up_cnt = sum(1 for s in stocks if s["chg"] > 0)
    breadth_pct = round(up_cnt / max(1, len(stocks)) * 100, 1)
    sh_chg_str = ""
    if len(sh_klines) >= 2:
        prev_c, curr_c = float(sh_klines[-2][2]), float(sh_klines[-1][2])
        if prev_c > 0:
            sh_chg_str = f"上证指数 {curr_c:.2f} ({(curr_c - prev_c) / prev_c * 100:+.2f}%)"

    for fname in ("summary.json", "report.json"):
        fpath = TRACK_SITE_DIR / fname
        if fpath.exists():
            try:
                obj = json.loads(fpath.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    for k in ("latest_date", "as_of_date", "date", "radar_date", "report_date"):
                        if k in obj:
                            obj[k] = target_day
                    if "cn_breadth_pct" in obj:
                        obj["cn_breadth_pct"] = breadth_pct
                    if sh_chg_str and "ai_summary" in obj and isinstance(obj["ai_summary"], str):
                        obj["ai_summary"] = f"[{target_day} 本地实时接管] {sh_chg_str}，样本上涨占比 {breadth_pct}%。" + obj["ai_summary"]
                fpath.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                print(f"[提示] 刷新 {fname} 时跳过: {e}")


def main():
    need_fb, reason, target_day, sh_klines = check_need_fallback()
    print(f"[全站动态兜检] {reason}")
    if not need_fb:
        return

    stocks = fetch_market_snapshot()
    if not stocks:
        print("[警告] 行情源暂未返回数据，跳过本次本地补位。")
        return

    sync_site_files(target_day, stocks, sh_klines)
    print(f"✅ [本地实时补位成功] 已生成 {target_day} 最新选股与盘面数据！")


if __name__ == "__main__":
    main()
