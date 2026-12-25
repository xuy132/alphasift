#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《AlphaSift · 锦囊策 | 10万实盘作战日历》全自动结算与锦囊生成引擎（最终定稿版）
核心规则：
1. 初始资金：100,000.00 元（2027-01-01 自动清零重置为正式实盘本金，此前为沙盒试跑期）
2. 综合费率：买卖双边各收万分之五（0.0005），单边最低 5.00 元
3. 交易日判定：锚定上证指数(sh000001) + 深证成指(sz399001)真实日线K线日期（跨多年/节假日免手改）
4. 收盘时间锁：仅在北京时间 >= 15:45（A股 15:30 盘后交易彻底清算落定后）才结算当日行情
5. 明日计划归属：直接写入当日收盘后的日记底部，不再单独预占未来日期格，彻底免疫长假日期偏移
6. 买卖与风控：次日开盘 [-3%, +4%] 安全窗买入 / 浮盈>=+8%或高开>=+5%止盈 / 浮亏<=-5%硬止损 / 满T+5收盘平仓；尾盘平仓资金顺延下一交易日建仓
7. 选股打分：同策略族孪生去重（剔除AI数据回退假协同） + 10日计划本冷却扣分 + 策略超额/胜率加权 + 防接盘硬门槛（宁缺毋滥、允许空仓）
8. 情绪切片与年度归档：旁路写入 calendar_events[today].sentiment 供日历格极简定调与详情切片；每次落盘旁路写入 ledger/archive/jin_nang_ledger_{year}.json
"""

import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ================= 配置常量 =================
INITIAL_CAPITAL = 100000.00
FEE_RATE = 0.0005          # 买卖双边万五
MIN_FEE = 5.00             # 单边最低 5 元
MAX_STOCK_PRICE = 200.00   # 股价上限
OFFICIAL_START_DATE = "2027-01-01"
ENABLE_BACKUP_ON_SKIP = False  # 默认关闭：主计划废单时保持原口径空仓；开启仅做同日 backup 验算

BASE_DIR = Path(__file__).resolve().parent.parent
TRACK_DIR = BASE_DIR.parent / "track_src"
LEDGER_PATH = BASE_DIR / "ledger" / "jin_nang_ledger.json"

STRATEGY_CN_MAP = {
    "balanced_alpha": "均衡多因子",
    "blue_chip_income": "蓝筹高股息",
    "capital_heat": "资金热度",
    "dual_low": "双低选股",
    "global_value": "全球低估值",
    "low_volatility_quality": "低波质量",
    "momentum_quality": "趋势质量",
    "oversold_reversal": "超跌反转",
    "quality_value": "稳健价值",
    "shrink_pullback": "缩量回踩",
    "volume_breakout": "放量突破",
}

# 同质化策略族映射（rules 与 ai 孪生合并，避免同一套逻辑算两遍共振）
STRATEGY_FAMILY_MAP = {
    "均衡多因子": "multi_factor",
    "蓝筹高股息": "dividend",
    "蓝筹收益质量": "dividend",
    "资金热度": "flow_heat",
    "双低选股": "low_dual",
    "全球低估值": "global_val",
    "低波质量": "low_vol_q",
    "趋势质量": "trend_q",
    "超跌反转": "reversal",
    "稳健价值": "quality_val",
    "缩量回踩": "pullback",
    "放量突破": "breakout",
}


def get_bj_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def is_after_market_settled(now: datetime) -> bool:
    """严格时间锁：仅北京时间 >= 15:45（A股 15:30 收盘清算落定后）才允许结算当日"""
    return (now.hour > 15) or (now.hour == 15 and now.minute >= 45)


def calc_fee(amount: float) -> float:
    if amount <= 0:
        return 0.0
    return round(max(MIN_FEE, amount * FEE_RATE), 2)


def is_valid_a_share(code: str) -> bool:
    return code.startswith(("600", "601", "603", "605", "000", "001", "002", "003", "300", "301"))


def fetch_kline_tencent(symbol: str, days: int = 20) -> dict:
    """
    通过腾讯财经免费日线接口抓取真实 OHLC 行情（支持个股如 600398 或指数如 sh000001 / sz399001）
    """
    if symbol.startswith(("sh", "sz")):
        full_code = symbol
    else:
        prefix = "sh" if symbol.startswith("6") else "sz"
        full_code = f"{prefix}{symbol}"

    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={full_code},day,,,{days},qfq"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                data = json.loads(raw)
                stock_node = data.get("data", {}).get(full_code, {})
                klines = stock_node.get("qfqday") or stock_node.get("day") or []
                result = {}
                prev_c = None
                for row in klines:
                    if len(row) >= 5:
                        d_str = row[0]
                        o, c, h, l = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                        result[d_str] = {
                            "open": o,
                            "close": c,
                            "high": h,
                            "low": l,
                            "prev_close": prev_c if prev_c else o,
                        }
                        prev_c = c
                if result:
                    return result
        except Exception as e:
            print(f"[行情重试 {attempt+1}/3] {full_code} 获取失败: {e}")
            time.sleep(1.5 * (attempt + 1))
    return {}


def get_confirmed_market_dates() -> set:
    """
    双指数互验：同时拉取上证指数(sh000001)与深证成指(sz399001)日线日期，
    结合 15:45 收盘时间锁，返回所有已彻底收盘定稿的真实 A 股交易日集合。
    """
    now = get_bj_now()
    today_str = now.strftime("%Y-%m-%d")
    settled_ok = is_after_market_settled(now)

    sh_dates = set(fetch_kline_tencent("sh000001", days=60).keys())
    sz_dates = set(fetch_kline_tencent("sz399001", days=60).keys())
    all_open = sh_dates | sz_dates

    # 若当前是今天且尚未到 15:45，剔除今天的未收盘K线，防止午休(12:53)误算
    if today_str in all_open and not settled_ok:
        all_open.discard(today_str)

    return all_open


def get_trading_dates_from_track(confirmed_open: set) -> list:
    """从 track-record/site/days/ 提取所有有效 A 股交易日（与指数真实开市日取交集，防休市日脏数据）"""
    days_dir = TRACK_DIR / "site" / "days"
    if not days_dir.exists():
        return []
    raw_dates = sorted([p.stem for p in days_dir.glob("*.json") if re.match(r"^\d{4}-\d{2}-\d{2}$", p.stem)])
    if confirmed_open:
        return [d for d in raw_dates if d in confirmed_open]
    return raw_dates


def write_yearly_snapshot(ledger: dict, year: str) -> None:
    """旁路按年写入账本快照，避免单文件无限膨胀；失败不影响主账本。"""
    if not year or not re.match(r"^\d{4}$", year):
        return
    try:
        archive_dir = LEDGER_PATH.parent / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        snap_path = archive_dir / f"jin_nang_ledger_{year}.json"
        snap_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[警告] 写入年度快照 {year} 失败: {e}")


def load_or_init_ledger(latest_date: str) -> dict:
    if LEDGER_PATH.exists():
        ledger = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        if latest_date >= OFFICIAL_START_DATE and ledger.get("mode") == "sandbox":
            settled = ledger.get("settled_dates") or []
            if settled:
                write_yearly_snapshot(ledger, str(settled[-1])[:4])
            print(">>> 检测到已进入 2027 正式实盘期，已归档沙盒快照并重置初始资金为 100,000.00 元！")
            return create_fresh_ledger(mode="official")
        # 清理旧版本遗留的未来日期 type=='plan' 预占格（统一收拢进当日盘后日记）
        cal = ledger.get("calendar_events", {})
        if isinstance(cal, dict):
            for k in list(cal.keys()):
                ev = cal.get(k)
                if isinstance(ev, dict) and ev.get("type") == "plan":
                    del cal[k]
        return ledger
    mode = "official" if latest_date >= OFFICIAL_START_DATE else "sandbox"
    return create_fresh_ledger(mode=mode)


def create_fresh_ledger(mode: str = "sandbox") -> dict:
    return {
        "title": "AlphaSift · 锦囊策 | 10万实盘作战日历",
        "mode": mode,
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "total_assets": INITIAL_CAPITAL,
        "total_return_pct": 0.0,
        "win_trades": 0,
        "loss_trades": 0,
        "position": None,
        "pending_plan": None,
        "settled_dates": [],
        "calendar_events": {},
        "trades_history": [],
        "equity_curve": [],
        "updated_at": get_bj_now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def extract_risk_codes() -> set:
    risk_codes = set()
    report_file = TRACK_DIR / "site" / "report.json"
    if report_file.exists():
        txt = report_file.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'(?:高风险|质押冻结|立案|减持|警示|退市)[^0-9]{0,30}(\d{6})', txt):
            risk_codes.add(m.group(1))
    index_file = TRACK_DIR / "index.html"
    if index_file.exists():
        txt = index_file.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'公告排雷高风险.*?</div>', txt, flags=re.DOTALL):
            for code_m in re.finditer(r'\b(00\d{4}|30\d{4}|60\d{4})\b', m.group(0)):
                risk_codes.add(code_m.group(1))
    return risk_codes


def _infer_regime(advance_pct: float | None, median_pct: float | None, limit_down: int | None) -> str:
    if (advance_pct is not None and advance_pct < 20.0) or (limit_down is not None and limit_down >= 50):
        return "冰点"
    if median_pct is not None and median_pct <= -1.5:
        return "退潮"
    if median_pct is not None and median_pct >= 2.0:
        return "回暖"
    return "震荡"


def extract_market_sentiment(day_str: str) -> dict | None:
    """
    从 track-record 提取当日 A 股盘面情绪切片，供日历小框框“极简定调”与详情“完整切片”使用。
    缺失或解析失败时返回 None，不影响主账本。
    """
    sentiment = {
        "date": day_str,
        "regime": None,
        "label": None,          # 框内极简定调（1词，如 冰点/退潮/震荡/回暖）
        "tone": "neutral",      # cold | cool | neutral | warm
        "advance_pct": None,
        "median_pct": None,
        "limit_up": None,
        "limit_down": None,
        "turnover_yi": None,
    }

    day_file = TRACK_DIR / "site" / "days" / f"{day_str}.json"
    if day_file.exists():
        try:
            data = json.loads(day_file.read_text(encoding="utf-8"))
            pan = data.get("panorama") or data.get("market_overview") or data.get("sentiment") or {}
            if isinstance(pan, dict):
                if pan.get("regime"):
                    sentiment["regime"] = str(pan["regime"]).strip()
                if pan.get("advance_pct") is not None:
                    sentiment["advance_pct"] = round(float(pan["advance_pct"]), 2)
                if pan.get("median_pct") is not None:
                    sentiment["median_pct"] = round(float(pan["median_pct"]), 2)
                if pan.get("limit_up") is not None:
                    sentiment["limit_up"] = int(pan["limit_up"])
                if pan.get("limit_down") is not None:
                    sentiment["limit_down"] = int(pan["limit_down"])
                if pan.get("turnover_yi") is not None:
                    sentiment["turnover_yi"] = round(float(pan["turnover_yi"]), 1)
        except Exception:
            pass

    report_file = TRACK_DIR / "site" / "report.json"
    if report_file.exists() and (sentiment["regime"] is None or sentiment["median_pct"] is None):
        try:
            txt = report_file.read_text(encoding="utf-8", errors="ignore")
            if f'"trade_date": "{day_str}"' in txt or day_str in txt:
                if not sentiment["regime"]:
                    m = re.search(r'盘面\s*[·•]\s*(冰点|退潮|震荡|回暖|狂热)', txt)
                    if m:
                        sentiment["regime"] = m.group(1)
                if sentiment["advance_pct"] is None:
                    m = re.search(r'上涨(?:个股)?占比[^0-9\-]*([\d.]+)%', txt)
                    if m:
                        sentiment["advance_pct"] = float(m.group(1))
                if sentiment["median_pct"] is None:
                    m = re.search(r'中位数(?:收益率)?[^0-9\-]*(-?[\d.]+)%', txt)
                    if m:
                        sentiment["median_pct"] = float(m.group(1))
                if sentiment["limit_up"] is None or sentiment["limit_down"] is None:
                    m = re.search(r'非ST涨停\s*/\s*跌停[^0-9]*(\d+)\s*/\s*(\d+)', txt)
                    if m:
                        sentiment["limit_up"] = int(m.group(1))
                        sentiment["limit_down"] = int(m.group(2))
                if sentiment["turnover_yi"] is None:
                    m = re.search(r'成交额[^0-9]*([\d.]+)\s*亿元', txt)
                    if m:
                        sentiment["turnover_yi"] = round(float(m.group(1)), 1)
        except Exception:
            pass

    if not sentiment["regime"]:
        sentiment["regime"] = _infer_regime(
            sentiment["advance_pct"], sentiment["median_pct"], sentiment["limit_down"]
        )

    regime = sentiment["regime"]
    if regime in ("冰点",):
        sentiment["label"] = "冰点"
        sentiment["tone"] = "cold"
    elif regime in ("退潮",):
        sentiment["label"] = "退潮"
        sentiment["tone"] = "cool"
    elif regime in ("回暖", "狂热"):
        sentiment["label"] = "回暖" if regime == "回暖" else "狂热"
        sentiment["tone"] = "warm"
    else:
        sentiment["label"] = "震荡"
        sentiment["tone"] = "neutral"

    if all(sentiment[k] is None for k in ("advance_pct", "median_pct", "limit_up", "limit_down", "turnover_yi")):
        return None
    return sentiment


def get_strategy_weights() -> dict:
    weights = {}
    summary_file = TRACK_DIR / "site" / "summary.json"
    if not summary_file.exists():
        return weights
    try:
        summary = json.loads(summary_file.read_text(encoding="utf-8"))
        for item in summary.get("scorecard", []):
            if item.get("market") == "cn":
                key = f"{item.get('strategy')}_{item.get('track')}"
                w5 = item.get("windows", {}).get("5", {})
                excess = w5.get("average_excess_return_pct")
                win_rate = w5.get("win_rate")
                if excess is not None:
                    weights[key] = {
                        "excess": float(excess),
                        "win_rate": float(win_rate or 0.5),
                    }
    except Exception as e:
        print(f"[警告] 读取 summary.json 策略权重失败: {e}")
    return weights


def _is_ai_fallback_run(run: dict) -> bool:
    if bool(run.get("fallback") or run.get("is_fallback") or run.get("degraded")):
        return True
    meta = str(run.get("track_note") or run.get("status") or run.get("source") or "").lower()
    return any(k in meta for k in ("fallback", "回退", "降级", "cache"))


def _load_plan_10d_fatigue(day_str: str) -> dict[str, float]:
    """旁路读取 10 日计划本，返回 {code: 疲劳度扣分(<=0)}；缺失或异常静默降级。"""
    plan_10d_path = LEDGER_PATH.parent / "jin_nang_plan_10d.json"
    if not plan_10d_path.exists():
        return {}
    try:
        data = json.loads(plan_10d_path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    penalties: dict[str, float] = {}
    day_dt = datetime.strptime(day_str, "%Y-%m-%d")
    for it in data.get("items", []):
        code = str(it.get("code") or "").strip()
        if not code:
            continue
        pen = 0.0
        last_d = str(it.get("last_signal_date") or "").strip()
        if last_d and last_d < day_str:
            try:
                gap = (day_dt - datetime.strptime(last_d, "%Y-%m-%d")).days
                if 0 < gap <= 4:
                    pen -= 4.0
            except Exception:
                pass
        if int(it.get("hit_count_10d") or 1) >= 2:
            pen -= 3.0
        if pen < 0:
            penalties[code] = max(-8.0, pen)
    return penalties


def calc_light_tech_score(code: str, ref_price: float) -> tuple[float, str]:
    """
    轻量防接盘数值打分（基于腾讯日线）：
    1. 近5日累计涨幅（防连涨追高接盘）
    2. 相对20日均线位置（防明显破位走弱）
    返回: (tech_score, 数值摘要说明)
    """
    klines = fetch_kline_tencent(code, days=30)
    if not klines:
        return 0.0, "无日线数据(中性0分)"

    ordered_dates = sorted(klines.keys())
    closes = [float(klines[d]["close"]) for d in ordered_dates if float(klines[d]["close"]) > 0]
    if len(closes) < 6:
        return 0.0, "K线不足(中性0分)"

    base_now = ref_price if ref_price > 0 else closes[-1]
    score = 0.0
    notes = []

    # 1. 近5日涨幅防追高
    p_5d_ago = closes[-6] if len(closes) >= 6 else closes[0]
    chg_5d = ((base_now - p_5d_ago) / p_5d_ago * 100.0) if p_5d_ago > 0 else 0.0
    if chg_5d > 20.0:
        score -= 12.0
        notes.append(f"5日涨+{chg_5d:.1f}%防过热(-12)")
    elif chg_5d > 12.0:
        score -= 6.0
        notes.append(f"5日涨+{chg_5d:.1f}%偏高(-6)")
    elif -4.0 <= chg_5d <= 6.0:
        score += 3.0
        notes.append(f"5日涨{chg_5d:+.1f}%节奏稳(+3)")
    else:
        notes.append(f"5日涨{chg_5d:+.1f}%(0)")

    # 2. 相对20日均线位置防破位
    ma20_slice = closes[-20:] if len(closes) >= 20 else closes
    ma20 = sum(ma20_slice) / len(ma20_slice)
    bias_ma20 = ((base_now - ma20) / ma20 * 100.0) if ma20 > 0 else 0.0
    if bias_ma20 < -6.0:
        score -= 5.0
        notes.append(f"低于MA20 {bias_ma20:.1f}%防弱势(-5)")
    elif 0.0 <= bias_ma20 <= 8.0:
        score += 4.0
        notes.append(f"站稳MA20({bias_ma20:+.1f}%)(+4)")
    elif bias_ma20 > 15.0:
        score -= 3.0
        notes.append(f"乖离MA20 +{bias_ma20:.1f}%防冲高回落(-3)")
    else:
        notes.append(f"距MA20 {bias_ma20:+.1f}%(0)")

    score = round(max(-15.0, min(8.0, score)), 1)
    return score, "；".join(notes)


def generate_next_day_plan(day_str: str, risk_codes: set, strategy_weights: dict) -> dict:
    """盘后生成《下一交易日作战计划》（同策略族去重 + AI回退去假协同 + 10日冷却扣分 + 防接盘硬门槛）"""
    day_file = TRACK_DIR / "site" / "days" / f"{day_str}.json"
    if not day_file.exists():
        return {"has_target": False, "signal_date": day_str, "reason": "当日选股数据包尚未生成"}

    day_data = json.loads(day_file.read_text(encoding="utf-8"))
    cn_runs = [r for r in day_data.get("runs", []) if r.get("market") == "cn"]
    if not cn_runs:
        return {"has_target": False, "signal_date": day_str, "reason": "当日无 A 股策略运行记录"}

    pool = {}
    for run in cn_runs:
        strat = run.get("strategy", "")
        track = run.get("track", "rules")
        w_info = strategy_weights.get(f"{strat}_{track}", {"excess": 0.0, "win_rate": 0.5})
        if w_info["excess"] < -1.0:
            continue

        base_cn = STRATEGY_CN_MAP.get(strat, strat)
        family_key = STRATEGY_FAMILY_MAP.get(base_cn, base_cn)
        is_ai_fallback = (track == "ai") and _is_ai_fallback_run(run)
        suffix = " AI(回退)" if is_ai_fallback else (" AI" if track == "ai" else "")
        strat_label = base_cn + suffix

        effective_excess = w_info["excess"] * (0.6 if is_ai_fallback else 1.0)
        strat_weight = 1.0 + max(-0.4, min(1.2, effective_excess * 0.25)) + (w_info["win_rate"] - 0.5) * 0.5
        strat_weight = round(max(0.4, strat_weight), 2)

        for p in run.get("picks", []):
            code = str(p.get("code", ""))
            if not code or not is_valid_a_share(code):
                continue
            price = float(p.get("price") or 0)
            if price <= 1.0 or price > MAX_STOCK_PRICE:
                continue

            if code not in pool:
                pool[code] = {
                    "code": code,
                    "name": p.get("name", code),
                    "industry": p.get("industry", ""),
                    "ref_close": price,
                    "strategies": [],
                    "families": set(),
                    "has_rules": False,
                    "has_ai_live": False,
                    "has_ai_fallback": False,
                    "raw_scores": [],
                    "weighted_hits": 0.0,
                    "bonus": 0.0,
                }
            entry = pool[code]
            if strat_label not in entry["strategies"]:
                entry["strategies"].append(strat_label)
            if track == "ai":
                if is_ai_fallback:
                    entry["has_ai_fallback"] = True
                else:
                    entry["has_ai_live"] = True
            else:
                entry["has_rules"] = True

            is_new_family = family_key not in entry["families"]
            entry["families"].add(family_key)
            # 同策略族孪生合并：只计 1 个主权重，避免 rules + ai 算两遍共振
            entry["weighted_hits"] += strat_weight if is_new_family else strat_weight * 0.25
            entry["raw_scores"].append(float(p.get("final_score") or 70.0))
            entry["bonus"] += max(0.0, effective_excess) * (2.0 if is_new_family else 0.5)

    fatigue_map = _load_plan_10d_fatigue(day_str)
    filtered_logs = []
    candidates = []
    for code, item in pool.items():
        if code in risk_codes:
            filtered_logs.append(f"剔除 {item['name']}({code})：命中公告排雷高风险")
            continue
        family_hit_count = len(item["families"])
        avg_score = sum(item["raw_scores"]) / len(item["raw_scores"])
        # 仅真实 AI 重排与规则同日共振才加 3.0 分，数据回退不计假协同
        twin_synergy = 3.0 if (item["has_rules"] and item["has_ai_live"]) else 0.0
        fatigue_pen = fatigue_map.get(code, 0.0)
        base_score = round(item["weighted_hits"] * 24.0 + avg_score + item["bonus"] + twin_synergy + fatigue_pen, 2)
        item["hit_count"] = family_hit_count
        item["raw_hit_count"] = len(item["strategies"])
        item["fatigue_penalty"] = fatigue_pen
        item["avg_score"] = round(avg_score, 1)
        item["base_score"] = base_score
        item["tech_score"] = 0.0
        item["tech_note"] = ""
        item["composite_score"] = base_score
        candidates.append(item)

    candidates.sort(key=lambda x: (x["hit_count"], x["base_score"]), reverse=True)
    for item in candidates[:6]:
        t_score, t_note = calc_light_tech_score(item["code"], item["ref_close"])
        item["tech_score"] = t_score
        item["tech_note"] = t_note
        item["composite_score"] = round(item["base_score"] + t_score, 2)

    candidates.sort(key=lambda x: (x["hit_count"], x["composite_score"]), reverse=True)

    # 赢多亏少硬门槛：去重后 >=2 策略族共振 + 均分 >=75 + 防接盘下限 >= -6.0
    qualified = [
        c for c in candidates
        if c["hit_count"] >= 2 and c["avg_score"] >= 75.0 and c["tech_score"] >= -6.0
    ]
    if not qualified:
        return {
            "has_target": False,
            "signal_date": day_str,
            "reason": "未出现满足【去重≥2策略族 + 均分≥75 + 防接盘≥-6 + 无公告雷 + 股价≤200元】标的，下一交易日空仓观望。",
            "filtered_logs": filtered_logs[:5],
        }

    top = qualified[0]
    backup = qualified[1] if len(qualified) > 1 else None
    ref_p = top["ref_close"]

    buy_min = round(ref_p * 0.97, 2)
    buy_max = round(ref_p * 1.04, 2)
    take_profit_price = round(ref_p * 1.08, 2)
    stop_loss_price = round(ref_p * 0.95, 2)

    fallback_note = "（含AI回退降权）" if (top["has_ai_fallback"] and not top["has_ai_live"]) else ""
    reason_text = (
        f"获【{' + '.join(top['strategies'])}】去重{top['hit_count']}族共振{fallback_note}（均分 {top['avg_score']}，综合分 {top['composite_score']}，"
        f"冷却扣分 {top['fatigue_penalty']:+.1f}），风控修正 {top['tech_score']:+.1f} 分（{top['tech_note']}），公告排雷通过。"
    )
    if filtered_logs:
        reason_text += f"（已自动过滤：{filtered_logs[0]}）"

    return {
        "has_target": True,
        "signal_date": day_str,
        "code": top["code"],
        "name": top["name"],
        "industry": top["industry"],
        "ref_close": ref_p,
        "hit_count": top["hit_count"],
        "raw_hit_count": top["raw_hit_count"],
        "strategies": top["strategies"],
        "avg_score": top["avg_score"],
        "composite_score": top["composite_score"],
        "tech_score": top["tech_score"],
        "buy_zone": [buy_min, buy_max],
        "take_profit_ref": take_profit_price,
        "stop_loss_ref": stop_loss_price,
        "max_hold_days": 5,
        "reason": reason_text,
        "backup": {"code": backup["code"], "name": backup["name"], "ref_close": backup["ref_close"]} if backup else None,
    }


def append_post_market_plan_to_today(daily_logs: list, today: str, pos_now: dict | None, next_plan: dict):
    """直接将《下一交易日作战计划》写入当日收盘日记末尾，不占用未来日历格，完美免疫节假日偏移"""
    daily_logs.append(f"━━━ 📌 {today} 盘后定调 · 下一交易日作战计划（节假日自动顺延至首个开市日） ━━━")

    if pos_now and pos_now.get("pending_exit_reason"):
        daily_logs.append(
            f"🔴 【下一交易日开盘清仓】{pos_now['name']}({pos_now['code']}) 拟于下一开市日 09:30 开盘价全仓卖出（{pos_now['pending_exit_reason']}）。"
        )
    elif pos_now and pos_now["hold_days"] == 4:
        daily_logs.append(
            f"🟡 【下一交易日到期预告】{pos_now['name']}({pos_now['code']}) 下一开市日将满 T+5 交易日，拟于 15:00 收盘价平仓。"
        )
    elif pos_now:
        daily_logs.append(
            f"🛡️ 【下一交易日持仓防守】继续持有 {pos_now['name']}({pos_now['code']})（将进入第 {pos_now['hold_days']+1}/5 个交易日）："
            f"止盈警戒线 {pos_now['take_profit_price']} 元（+8%），硬止损线 {pos_now['stop_loss_price']} 元（-5%）。"
        )

    if (pos_now is None) or (pos_now and pos_now.get("pending_exit_reason")):
        if next_plan.get("has_target"):
            daily_logs.append(
                f"📋 【下一交易日建仓计划】目标：{next_plan['name']}({next_plan['code']}) | "
                f"开盘安全窗：{next_plan['buy_zone'][0]} ~ {next_plan['buy_zone'][1]} 元（-3% ~ +4%） | "
                f"预设止盈锚：{next_plan['take_profit_ref']} 元 | 预设止损锚：{next_plan['stop_loss_ref']} 元"
            )
            daily_logs.append(f"💡 【选股依据】{next_plan['reason']}")
        else:
            daily_logs.append(f"💤 【下一交易日空仓计划】{next_plan.get('reason', '下一开市日建议空仓观望')}")


def _try_buy_candidate(ledger: dict, today: str, code: str, name: str, industry: str, ref_c: float, reason: str, sold_at_open: bool, daily_logs: list) -> str | None:
    klines = fetch_kline_tencent(code, days=20)
    bar = klines.get(today)
    if not bar:
        daily_logs.append(f"⚠️ 未获取到计划标的 {name}({code}) 在 {today} 的行情（可能停牌），放弃买入。")
        return None

    open_p = bar["open"]
    close_p = bar["close"]
    open_chg = (open_p - ref_c) / ref_c * 100 if ref_c > 0 else 0.0
    is_limit_up = (open_p == bar["high"] == bar["low"]) and (open_chg >= 9.5)

    if is_limit_up:
        daily_logs.append(f"🚫 【委托失败】{name}({code}) 今日一字涨停（开盘 {open_p}），无法成交，放弃买入。")
        return None
    if open_chg > 4.0:
        daily_logs.append(f"🚫 【风控放弃】{name}({code}) 高开 +{open_chg:.2f}% 超出 +4% 安全窗，遵循不追高原则放弃。")
        return None
    if open_chg < -3.0:
        daily_logs.append(f"🚫 【风控放弃】{name}({code}) 低开 {open_chg:.2f}% 跌破 -3% 安全窗，防范隔夜利空放弃。")
        return None

    avail = ledger["cash"]
    max_shares = int((avail / (1.0 + FEE_RATE)) // (open_p * 100)) * 100
    if max_shares < 100:
        daily_logs.append(f"💤 【资金不足】可用资金 {avail:.2f} 元不足买入 1 手 {name}({code})（开盘 {open_p}），放弃建仓。")
        return None

    gross_cost = round(max_shares * open_p, 2)
    fee = calc_fee(gross_cost)
    total_cost = round(gross_cost + fee, 2)
    if total_cost > avail:
        return None

    ledger["cash"] = round(avail - total_cost, 2)
    unrealized_pnl = round(max_shares * close_p - total_cost, 2)
    unrealized_pct = round(unrealized_pnl / total_cost * 100, 2)
    stop_p = round(open_p * 0.95, 2)
    tp_p = round(open_p * 1.08, 2)
    ledger["position"] = {
        "code": code,
        "name": name,
        "industry": industry,
        "buy_date": today,
        "buy_price": open_p,
        "current_price": close_p,
        "shares": max_shares,
        "total_cost": total_cost,
        "hold_days": 0,
        "stop_loss_price": stop_p,
        "take_profit_price": tp_p,
        "unrealized_pnl": unrealized_pnl,
        "unrealized_pct": unrealized_pct,
        "buy_reason": reason,
        "pending_exit_reason": "",
    }
    prefix_tag = "开盘换仓买入" if sold_at_open else "开盘建仓"
    daily_logs.append(
        f"🟢 【{prefix_tag}】{name}({code}) 开盘价 {open_p} 元买入 {max_shares} 股"
        f"（含万五费 {fee} 元，共 {total_cost:.2f} 元），当日收盘 {close_p} 元。"
    )
    daily_logs.append(
        f"↳ 风控锚定：止盈警戒线 {tp_p} 元（+8%）/ 硬止损线 {stop_p} 元（-5%）/ 最迟第 5 个交易日收盘平仓。"
    )
    return "换仓买入" if sold_at_open else "开盘建仓"


def settle_one_trading_day(ledger: dict, today: str, risk_codes: set, strategy_weights: dict):
    if today in ledger["settled_dates"]:
        return

    print(f"=== 正在结算交易日: {today} ===")
    daily_logs = []
    action_badge = "空仓观望"
    pos = ledger.get("position")
    plan = ledger.get("pending_plan")

    # 1. 持仓卖出判定（区分开盘卖出与尾盘/T+5到期卖出，防同日串账）
    sold_at_open = False
    sold_at_close_today = False
    if pos:
        code = pos["code"]
        klines = fetch_kline_tencent(code, days=20)
        bar = klines.get(today)
        if not bar:
            print(f"[跳过] 暂未获取到 {code} 在 {today} 的收盘K线，等待盘后数据就绪。")
            return

        pos["hold_days"] += 1
        open_p = bar["open"]
        close_p = bar["close"]
        prev_c = bar["prev_close"]
        open_chg_pct = (open_p - prev_c) / prev_c * 100 if prev_c > 0 else 0.0
        cost_p = pos["buy_price"]

        sell_price = None
        sell_reason = ""

        if pos.get("pending_exit_reason"):
            is_limit_down = (open_p == bar["high"] == bar["low"]) and (open_chg_pct <= -9.5)
            if is_limit_down:
                daily_logs.append(f"⚠️ {pos['name']}({code}) 今日一字跌停无法卖出，顺延至下一交易日开盘执行！")
            else:
                sell_price = open_p
                sell_reason = pos["pending_exit_reason"]
                sold_at_open = True
        elif open_chg_pct >= 5.0 and open_p > cost_p:
            sell_price = open_p
            sell_reason = f"大幅高开 +{open_chg_pct:.2f}% 触发开盘止盈落袋"
            sold_at_open = True

        if sell_price is not None:
            gross_amt = round(pos["shares"] * sell_price, 2)
            fee = calc_fee(gross_amt)
            net_cash_in = round(gross_amt - fee, 2)
            net_pnl = round(net_cash_in - pos["total_cost"], 2)
            pnl_pct = round(net_pnl / pos["total_cost"] * 100, 2)

            ledger["cash"] = round(ledger["cash"] + net_cash_in, 2)
            if net_pnl >= 0:
                ledger["win_trades"] += 1
            else:
                ledger["loss_trades"] += 1

            ledger["trades_history"].insert(0, {
                "code": code,
                "name": pos["name"],
                "buy_date": pos["buy_date"],
                "buy_price": cost_p,
                "sell_date": today,
                "sell_price": sell_price,
                "shares": pos["shares"],
                "hold_days": pos["hold_days"],
                "net_pnl": net_pnl,
                "pnl_pct": pnl_pct,
                "reason": sell_reason,
                "buy_reason": pos.get("buy_reason", ""),
            })
            daily_logs.append(
                f"🔴 【开盘清仓】{pos['name']}({code}) 以 {sell_price} 元卖出 {pos['shares']} 股，"
                f"净盈亏 {'+' if net_pnl>=0 else ''}{net_pnl:.2f} 元 ({'+' if pnl_pct>=0 else ''}{pnl_pct:.2f}%)。原因：{sell_reason}"
            )
            action_badge = "开盘清仓"
            ledger["position"] = None
            pos = None

        if pos is not None:
            pos["current_price"] = close_p
            curr_val = round(pos["shares"] * close_p, 2)
            unrealized_pnl = round(curr_val - pos["total_cost"], 2)
            unrealized_pct = round(unrealized_pnl / pos["total_cost"] * 100, 2)
            pos["unrealized_pnl"] = unrealized_pnl
            pos["unrealized_pct"] = unrealized_pct

            if pos["hold_days"] >= 5:
                gross_amt = curr_val
                fee = calc_fee(gross_amt)
                net_cash_in = round(gross_amt - fee, 2)
                net_pnl = round(net_cash_in - pos["total_cost"], 2)
                pnl_pct = round(net_pnl / pos["total_cost"] * 100, 2)

                ledger["cash"] = round(ledger["cash"] + net_cash_in, 2)
                if net_pnl >= 0:
                    ledger["win_trades"] += 1
                else:
                    ledger["loss_trades"] += 1

                ledger["trades_history"].insert(0, {
                    "code": code,
                    "name": pos["name"],
                    "buy_date": pos["buy_date"],
                    "buy_price": cost_p,
                    "sell_date": today,
                    "sell_price": close_p,
                    "shares": pos["shares"],
                    "hold_days": pos["hold_days"],
                    "net_pnl": net_pnl,
                    "pnl_pct": pnl_pct,
                    "reason": "持有满 T+5 交易日收盘按规则平仓",
                    "buy_reason": pos.get("buy_reason", ""),
                })
                daily_logs.append(
                    f"🔴 【T+5到期清仓】{pos['name']}({code}) 收盘价 {close_p} 元平仓，"
                    f"净盈亏 {'+' if net_pnl>=0 else ''}{net_pnl:.2f} 元 ({'+' if pnl_pct>=0 else ''}{pnl_pct:.2f}%)。"
                )
                action_badge = "到期清仓"
                sold_at_close_today = True
                ledger["position"] = None
                pos = None
            else:
                if unrealized_pct >= 8.0:
                    pos["pending_exit_reason"] = f"收盘浮盈达 +{unrealized_pct:.2f}%（突破+8%止盈线），下一交易日开盘止盈"
                    daily_logs.append(f"🎯 {pos['name']}({code}) 收盘浮盈 +{unrealized_pct:.2f}%，已生成下一交易日开盘止盈指令！")
                elif unrealized_pct <= -5.0:
                    pos["pending_exit_reason"] = f"收盘浮亏达 {unrealized_pct:.2f}%（触及-5%硬止损线），下一交易日开盘止损"
                    daily_logs.append(f"🛡️ {pos['name']}({code}) 收盘浮亏 {unrealized_pct:.2f}%，触发风控熔断，下一交易日开盘无条件止损！")
                else:
                    daily_logs.append(
                        f"📊 【持仓观察 第{pos['hold_days']}/5天】{pos['name']}({code}) 成本 {cost_p} → 现价 {close_p}，"
                        f"浮动盈亏 {'+' if unrealized_pnl>=0 else ''}{unrealized_pnl:.2f} 元 ({'+' if unrealized_pct>=0 else ''}{unrealized_pct:.2f}%)"
                    )
                if action_badge == "空仓观望":
                    action_badge = f"持仓 T+{pos['hold_days']}"

    # 2. 开盘执行上一交易日盘后留下的《作战计划》买入（尾盘到期平仓同日禁止开盘建仓）
    if sold_at_close_today and plan and plan.get("has_target"):
        daily_logs.append(
            f"⏸️ 今日尾盘已平仓释放资金，按单仓时序顺延至下一交易日再执行 {plan['name']}({plan['code']}) 建仓。"
        )
    elif ledger["position"] is None and plan and plan.get("has_target") and plan.get("signal_date") < today:
        bought_badge = _try_buy_candidate(
            ledger=ledger,
            today=today,
            code=plan["code"],
            name=plan["name"],
            industry=plan.get("industry", ""),
            ref_c=float(plan["ref_close"]),
            reason=plan["reason"],
            sold_at_open=sold_at_open,
            daily_logs=daily_logs,
        )
        if bought_badge:
            action_badge = bought_badge
        elif ENABLE_BACKUP_ON_SKIP and isinstance(plan.get("backup"), dict):
            bk = plan["backup"]
            bk_badge = _try_buy_candidate(
                ledger=ledger,
                today=today,
                code=str(bk.get("code", "")),
                name=str(bk.get("name", bk.get("code", ""))),
                industry="",
                ref_c=float(bk.get("ref_close") or 0.0),
                reason=f"同日备选替补（主计划 {plan['name']}({plan['code']}) 废单）：{plan['reason']}",
                sold_at_open=sold_at_open,
                daily_logs=daily_logs,
            )
            if bk_badge:
                action_badge = bk_badge

    # 3. 结算当日总资产与净值
    pos_now = ledger.get("position")
    pos_market_val = round(pos_now["shares"] * pos_now["current_price"], 2) if pos_now else 0.0
    prev_assets = ledger["total_assets"]
    curr_assets = round(ledger["cash"] + pos_market_val, 2)
    day_pnl = round(curr_assets - prev_assets, 2)
    day_pct = round(day_pnl / prev_assets * 100, 2) if prev_assets > 0 else 0.0
    total_ret_pct = round((curr_assets - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100, 2)

    ledger["total_assets"] = curr_assets
    ledger["total_return_pct"] = total_ret_pct
    ledger["settled_dates"].append(today)

    ledger["equity_curve"].append({
        "date": today,
        "assets": curr_assets,
        "return_pct": total_ret_pct,
        "day_pct": day_pct,
    })

    if not daily_logs:
        reason = plan.get("reason", "无符合高确定性门槛标的") if plan else "空仓等待信号"
        daily_logs.append(f"💤 【今日空仓休息】{reason}")

    # 4. 盘后生成《下一交易日作战计划》，并直接写入当日（today）日记末尾
    next_plan = generate_next_day_plan(today, risk_codes, strategy_weights)
    ledger["pending_plan"] = next_plan
    append_post_market_plan_to_today(daily_logs, today, pos_now, next_plan)

    sentiment = extract_market_sentiment(today)
    event_payload = {
        "date": today,
        "type": "settled",
        "badge": action_badge,
        "assets": curr_assets,
        "day_pnl": day_pnl,
        "day_pct": day_pct,
        "total_return_pct": total_ret_pct,
        "logs": daily_logs,
        "position_snapshot": pos_now,
        "plan_detail": next_plan,
    }
    if sentiment is not None:
        event_payload["sentiment"] = sentiment

    ledger["calendar_events"][today] = event_payload


def main():
    confirmed_open = get_confirmed_market_dates()
    trade_dates = get_trading_dates_from_track(confirmed_open)
    if not trade_dates:
        print("未找到已收盘定稿的 A 股交易日数据，跳过账本结算。")
        return

    latest_date = trade_dates[-1]
    ledger = load_or_init_ledger(latest_date)
    risk_codes = extract_risk_codes()
    strategy_weights = get_strategy_weights()

    if not ledger["settled_dates"]:
        if ledger["mode"] == "official":
            start_dates = [d for d in trade_dates if d >= OFFICIAL_START_DATE]
        else:
            start_dates = trade_dates[-5:]
    else:
        last_settled = ledger["settled_dates"][-1]
        start_dates = [d for d in trade_dates if d > last_settled]

    for d in start_dates:
        settle_one_trading_day(ledger, d, risk_codes, strategy_weights)

    ledger["updated_at"] = get_bj_now().strftime("%Y-%m-%d %H:%M:%S")
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEDGER_PATH.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")

    # 旁路按年归档快照（幂等覆盖当年度最新态，跨年后自然多出新文件）
    snap_year = (ledger["settled_dates"][-1][:4] if ledger.get("settled_dates") else latest_date[:4])
    write_yearly_snapshot(ledger, snap_year)

    print(f"《锦囊策》账本更新完成！当前总资产: ¥{ledger['total_assets']:,.2f} ({ledger['total_return_pct']:+.2f}%)")


if __name__ == "__main__":
    main()
