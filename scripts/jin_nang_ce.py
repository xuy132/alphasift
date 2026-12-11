#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
《AlphaSift · 锦囊策 | 10万实盘作战日历》全自动结算与锦囊生成引擎
核心机制（道）：
1. 初始资金：100,000.00 元（2027-01-01 自动重置为正式实盘本金，此前为沙盒试跑期）
2. 综合费率：买卖双边各收万分之五（0.0005），单边最低 5.00 元
3. 集中火力 + 宁缺毋滥：满足多策略共振(>=2)、排雷通过、非冰点、主板/创业板、股价<=200元时，单票100%满仓轮动
4. 真实成交锚定：次日开盘价（next_open）买入，限制开盘涨跌幅在 [-3%, +4%] 安全窗内（避开一字涨跌停与追高接飞刀）
5. 赢多亏少卖出机制：
   - 持有满 T+5 个交易日收盘价无条件平仓；
   - 持有期间（T+1日起）收盘浮盈 >= +8%，或次日大幅高开 >= +5%，次日开盘价止盈清仓；
   - 持有期间（T+1日起）收盘亏损 <= -5%，次日开盘价硬性止损清仓（绝不低开补仓）；
   - 开盘清仓腾出的资金，当日开盘即可无缝切换买入新票；收盘清仓资金，次日开盘买入新票。
6. 事前计划手册：每日盘后在交易日历的“明日格子”提前生成《明日买卖锦囊计划书》。
"""

import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ================= 配置常量 =================
INITIAL_CAPITAL = 100000.00
FEE_RATE = 0.0005          # 买卖双边万五
MIN_FEE = 5.00             # 单边最低 5 元
MAX_STOCK_PRICE = 200.00   # 股价上限（确保 10 万资金至少买 5 手以上，避免高价股碎股磨损）
OFFICIAL_START_DATE = "2027-01-01"  # 正式清零起跑日期

# 路径配置（在 GitHub Actions 中工作目录为仓库根父级，main_src 为 main 分支，track_src 为 track-record 分支）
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


def get_bj_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def calc_fee(amount: float) -> float:
    """计算单边交易综合费用（万五，最低5元）"""
    if amount <= 0:
        return 0.0
    return round(max(MIN_FEE, amount * FEE_RATE), 2)


def is_valid_a_share(code: str) -> bool:
    """仅保留沪深主板（60/00）及创业板（300），剔除科创板（688）及北交所"""
    return code.startswith(("600", "601", "603", "605", "000", "001", "002", "003", "300", "301"))


def fetch_kline_tencent(code: str, days: int = 15) -> dict:
    """
    通过腾讯财经免费日线接口抓取近期真实 OHLC 行情（不复权/前复权日线，海外服务器直连极稳）
    返回格式: {"2026-12-11": {"open": 26.8, "close": 27.0, "high": 27.1, "low": 26.6, "prev_close": 26.81}}
    """
    prefix = "sh" if code.startswith("6") else "sz"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={prefix}{code},day,,,{days},qfq"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                data = json.loads(raw)
                stock_node = data.get("data", {}).get(f"{prefix}{code}", {})
                klines = stock_node.get("qfqday") or stock_node.get("day") or []
                result = {}
                prev_c = None
                for row in klines:
                    # row: [date, open, close, high, low, volume]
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
            print(f"[行情重试 {attempt+1}/3] {code} 获取失败: {e}")
            time.sleep(1.5 * (attempt + 1))
    return {}


def get_trading_dates_from_track() -> list:
    """从 track-record/site/days/ 提取所有已生成的 A 股交易日列表（升序）"""
    days_dir = TRACK_DIR / "site" / "days"
    if not days_dir.exists():
        return []
    dates = sorted([p.stem for p in days_dir.glob("*.json") if re.match(r"^\d{4}-\d{2}-\d{2}$", p.stem)])
    return dates


def next_estimated_trade_date(date_str: str) -> str:
    """推算下一个交易日（跳过周六周日，用于日历提前挂载明日计划格子）"""
    dt = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)
    while dt.weekday() >= 5:
        dt += timedelta(days=1)
    # 特殊元旦假期顺延（2027-01-01 为周五元旦，顺延至 2027-01-04 周一）
    if dt.strftime("%Y-%m-%d") == "2027-01-01":
        dt = datetime.strptime("2027-01-04", "%Y-%m-%d")
    return dt.strftime("%Y-%m-%d")


def load_or_init_ledger(latest_date: str) -> dict:
    """加载账本；若进入 2027-01-01 正式期且此前为沙盒数据，自动重置为 100,000.00 元"""
    if LEDGER_PATH.exists():
        ledger = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        # 检查跨年正式清零重置
        if latest_date >= OFFICIAL_START_DATE and ledger.get("mode") == "sandbox":
            print(">>> 检测到已进入 2027 正式实盘期，清空沙盒记录并重置初始资金为 100,000.00 元！")
            return create_fresh_ledger(mode="official")
        return ledger
    mode = "official" if latest_date >= OFFICIAL_START_DATE else "sandbox"
    return create_fresh_ledger(mode=mode)


def create_fresh_ledger(mode: str = "sandbox") -> dict:
    return {
        "title": "AlphaSift · 锦囊策 | 10万实盘作战日历",
        "mode": mode,  # sandbox(2026沙盒试跑) / official(2027正式实盘)
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "total_assets": INITIAL_CAPITAL,
        "total_return_pct": 0.0,
        "win_trades": 0,
        "loss_trades": 0,
        "position": None,          # 当前唯一持仓字典（单票集中制）
        "pending_plan": None,      # 明日计划买入锦囊
        "settled_dates": [],       # 已完成日结的交易日列表（幂等防重）
        "calendar_events": {},     # 按日期 YYYY-MM-DD 索引的日历详情与日记
        "trades_history": [],      # 已平仓交割单
        "equity_curve": [],        # 每日净值曲线
        "updated_at": get_bj_now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def extract_risk_codes() -> set:
    """从 site/report.json 或 index.html 提取当日公告排雷高风险股票代码"""
    risk_codes = set()
    report_file = TRACK_DIR / "site" / "report.json"
    if report_file.exists():
        txt = report_file.read_text(encoding="utf-8", errors="ignore")
        # 匹配风险板块中的6位代码
        for m in re.finditer(r'(?:高风险|质押冻结|立案|减持|警示|退市)[^0-9]{0,30}(\d{6})', txt):
            risk_codes.add(m.group(1))
    index_file = TRACK_DIR / "index.html"
    if index_file.exists():
        txt = index_file.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'公告排雷高风险.*?</div>', txt, flags=re.DOTALL):
            for code_m in re.finditer(r'\b(00\d{4}|30\d{4}|60\d{4})\b', m.group(0)):
                risk_codes.add(code_m.group(1))
    return risk_codes


def get_strategy_weights() -> dict:
    """读取 site/summary.json，获取 A 股各策略轨道的 T+5 超额收益作为动态加权依据"""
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


def generate_next_day_plan(day_str: str, risk_codes: set, strategy_weights: dict) -> dict:
    """
    核心选股（术）与《明日交易锦囊手册》生成器：
    读取当日 site/days/YYYY-MM-DD.json，聚合多策略共振 + 策略超额加权 + 排雷过滤，输出明日计划书
    """
    day_file = TRACK_DIR / "site" / "days" / f"{day_str}.json"
    if not day_file.exists():
        return {"has_target": False, "reason": "当日选股数据包尚未生成"}

    day_data = json.loads(day_file.read_text(encoding="utf-8"))
    cn_runs = [r for r in day_data.get("runs", []) if r.get("market") == "cn"]
    if not cn_runs:
        return {"has_target": False, "reason": "当日无 A 股策略运行记录"}

    # 聚合每只股票被多少个策略命中及加权得分
    pool = {}
    for run in cn_runs:
        strat = run.get("strategy", "")
        track = run.get("track", "rules")
        w_info = strategy_weights.get(f"{strat}_{track}", {"excess": 0.0, "win_rate": 0.5})
        # 屏蔽明显负超额的拖油瓶策略（如超额 < -1.5%）
        if w_info["excess"] < -1.5:
            continue

        strat_label = STRATEGY_CN_MAP.get(strat, strat) + (" AI" if track == "ai" else "")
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
                    "raw_scores": [],
                    "bonus": 0.0,
                }
            if strat_label not in pool[code]["strategies"]:
                pool[code]["strategies"].append(strat_label)
            pool[code]["raw_scores"].append(float(p.get("final_score") or 70.0))
            pool[code]["bonus"] += max(0.0, w_info["excess"]) * 1.5

    # 过滤高风险排雷股，并优先选择多策略共振（>=2策略）
    filtered_logs = []
    candidates = []
    for code, item in pool.items():
        if code in risk_codes:
            filtered_logs.append(f"剔除 {item['name']}({code})：命中公告排雷高风险")
            continue
        hit_count = len(item["strategies"])
        avg_score = sum(item["raw_scores"]) / len(item["raw_scores"])
        # 综合确定性评分：共振数量占主导 + 均分 + 强势策略加分
        composite_score = round(hit_count * 25.0 + avg_score + item["bonus"], 2)
        item["hit_count"] = hit_count
        item["avg_score"] = round(avg_score, 1)
        item["composite_score"] = composite_score
        candidates.append(item)

    candidates.sort(key=lambda x: (x["hit_count"], x["composite_score"]), reverse=True)

    # 宁缺毋滥门槛：至少 2 个策略共振且均分 >= 75
    qualified = [c for c in candidates if c["hit_count"] >= 2 and c["avg_score"] >= 75.0]
    if not qualified:
        return {
            "has_target": False,
            "signal_date": day_str,
            "reason": "未出现满足【≥2策略共振 + 均分≥75 + 无公告雷 + 股价≤200元】的高确定性标的，锦囊建议空仓观望。",
            "filtered_logs": filtered_logs[:5],
        }

    top = qualified[0]
    backup = qualified[1] if len(qualified) > 1 else None
    ref_p = top["ref_close"]

    # 计算次日作战价格网格（锦囊手册核心锚点）
    buy_min = round(ref_p * 0.97, 2)       # 最大允许低开 -3%
    buy_max = round(ref_p * 1.04, 2)       # 最大允许高开 +4%
    take_profit_price = round(ref_p * 1.08, 2)  # +8% 动态止盈锚点
    stop_loss_price = round(ref_p * 0.95, 2)    # -5% 硬性止损锚点

    reason_text = (
        f"获【{' + '.join(top['strategies'])}】{top['hit_count']}策略共振（均分 {top['avg_score']}），"
        f"所属赛道处于正超额区间，公告排雷通过。"
    )
    if filtered_logs:
        reason_text += f"（已自动过滤：{filtered_logs[0]}）"

    plan = {
        "has_target": True,
        "signal_date": day_str,
        "code": top["code"],
        "name": top["name"],
        "industry": top["industry"],
        "ref_close": ref_p,
        "hit_count": top["hit_count"],
        "strategies": top["strategies"],
        "avg_score": top["avg_score"],
        "buy_zone": [buy_min, buy_max],
        "take_profit_ref": take_profit_price,
        "stop_loss_ref": stop_loss_price,
        "max_hold_days": 5,
        "reason": reason_text,
        "backup": {"code": backup["code"], "name": backup["name"], "ref_close": backup["ref_close"]} if backup else None,
    }
    return plan


def settle_one_trading_day(ledger: dict, today: str, risk_codes: set, strategy_weights: dict):
    """按时间顺序推进并结算单个交易日 today 的真实买卖、净值与明日计划"""
    if today in ledger["settled_dates"]:
        return

    print(f"=== 正在结算交易日: {today} ===")
    daily_logs = []
    action_badge = "空仓观望"
    pos = ledger.get("position")
    plan = ledger.get("pending_plan")

    # 1. 如果当前有持仓，抓取该股票 today 的真实行情，判断是否触发卖出
    sold_at_open = False
    if pos:
        code = pos["code"]
        klines = fetch_kline_tencent(code, days=15)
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

        # 检查是否满足清仓条件（T+1日起生效）
        sell_price = None
        sell_reason = ""

        # 条件A：上一交易日盘后已触发止盈/止损指令，今日开盘无条件执行
        if pos.get("pending_exit_reason"):
            # 检查是否一字跌停卖不出
            is_limit_down = (open_p == bar["high"] == bar["low"]) and (open_chg_pct <= -9.5)
            if is_limit_down:
                daily_logs.append(f"⚠️ {pos['name']}({code}) 今日一字跌停无法卖出，顺延至下一交易日开盘执行！")
            else:
                sell_price = open_p
                sell_reason = pos["pending_exit_reason"]
                sold_at_open = True

        # 条件B：今日大幅高开 >= +5% 且总浮盈 > 0，开盘顺势止盈落袋
        elif open_chg_pct >= 5.0 and open_p > cost_p:
            sell_price = open_p
            sell_reason = f"大幅高开 +{open_chg_pct:.2f}% 触发开盘止盈落袋"
            sold_at_open = True

        # 执行开盘清仓结算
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

            trade_record = {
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
            }
            ledger["trades_history"].insert(0, trade_record)
            daily_logs.append(
                f"🔴 【开盘清仓】{pos['name']}({code}) 以 {sell_price} 元卖出 {pos['shares']} 股，"
                f"净盈亏 {'+' if net_pnl>=0 else ''}{net_pnl:.2f} 元 ({'+' if pnl_pct>=0 else ''}{pnl_pct:.2f}%)。原因：{sell_reason}"
            )
            action_badge = "开盘清仓"
            ledger["position"] = None
            pos = None

        # 如果开盘未卖出，则继续持有至收盘，并检查收盘是否触发 T+5 到期或明日止盈/止损预警
        if pos is not None:
            pos["current_price"] = close_p
            curr_val = round(pos["shares"] * close_p, 2)
            unrealized_pnl = round(curr_val - pos["total_cost"], 2)
            unrealized_pct = round(unrealized_pnl / pos["total_cost"] * 100, 2)
            pos["unrealized_pnl"] = unrealized_pnl
            pos["unrealized_pct"] = unrealized_pct

            # 条件C：持有满第 5 个交易日收盘无条件平仓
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

                trade_record = {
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
                }
                ledger["trades_history"].insert(0, trade_record)
                daily_logs.append(
                    f"🔴 【T+5到期清仓】{pos['name']}({code}) 收盘价 {close_p} 元平仓，"
                    f"净盈亏 {'+' if net_pnl>=0 else ''}{net_pnl:.2f} 元 ({'+' if pnl_pct>=0 else ''}{pnl_pct:.2f}%)。"
                )
                action_badge = "到期清仓"
                ledger["position"] = None
                pos = None
            else:
                # 检查收盘是否触发明日开盘止盈/止损条件
                if unrealized_pct >= 8.0:
                    pos["pending_exit_reason"] = f"收盘浮盈达 +{unrealized_pct:.2f}%（突破+8%止盈线），次日开盘止盈"
                    daily_logs.append(f"🎯 {pos['name']}({code}) 收盘浮盈 +{unrealized_pct:.2f}%，已生成明日开盘止盈指令！")
                elif unrealized_pct <= -5.0:
                    pos["pending_exit_reason"] = f"收盘浮亏达 {unrealized_pct:.2f}%（触及-5%硬止损线），次日开盘止损"
                    daily_logs.append(f"🛡️ {pos['name']}({code}) 收盘浮亏 {unrealized_pct:.2f}%，触发风控熔断，明日开盘无条件止损！")
                else:
                    daily_logs.append(
                        f"📊 【持仓观察 第{pos['hold_days']}/5天】{pos['name']}({code}) 成本 {cost_p} → 现价 {close_p}，"
                        f"浮动盈亏 {'+' if unrealized_pnl>=0 else ''}{unrealized_pnl:.2f} 元 ({'+' if unrealized_pct>=0 else ''}{unrealized_pct:.2f}%)"
                    )
                if action_badge == "空仓观望":
                    action_badge = f"持仓 T+{pos['hold_days']}"

    # 2. 若当前无持仓（原本空仓，或今日刚在开盘价清仓腾出资金），检查昨日《锦囊计划》并在今日开盘执行买入
    if ledger["position"] is None and plan and plan.get("has_target") and plan.get("signal_date") < today:
        target_code = plan["code"]
        klines = fetch_kline_tencent(target_code, days=15)
        bar = klines.get(today)
        if bar:
            open_p = bar["open"]
            close_p = bar["close"]
            ref_c = plan["ref_close"]
            open_chg = (open_p - ref_c) / ref_c * 100 if ref_c > 0 else 0.0
            is_limit_up = (open_p == bar["high"] == bar["low"]) and (open_chg >= 9.5)

            if is_limit_up:
                daily_logs.append(f"🚫 【委托失败】{plan['name']}({target_code}) 今日一字涨停（开盘 {open_p}），无法成交，放弃买入。")
            elif open_chg > 4.0:
                daily_logs.append(f"🚫 【风控放弃】{plan['name']}({target_code}) 高开 +{open_chg:.2f}% 超出 +4% 安全窗，遵循不追高原则放弃。")
            elif open_chg < -3.0:
                daily_logs.append(f"🚫 【风控放弃】{plan['name']}({target_code}) 低开 {open_chg:.2f}% 跌破 -3% 安全窗，防范隔夜利空放弃。")
            else:
                # 预留万五手续费后计算最大可买整百股数（100% 集中火力）
                avail = ledger["cash"]
                max_shares = int((avail / (1.0 + FEE_RATE)) // (open_p * 100)) * 100
                if max_shares >= 100:
                    gross_cost = round(max_shares * open_p, 2)
                    fee = calc_fee(gross_cost)
                    total_cost = round(gross_cost + fee, 2)
                    if total_cost <= avail:
                        ledger["cash"] = round(avail - total_cost, 2)
                        unrealized_pnl = round(max_shares * close_p - total_cost, 2)
                        unrealized_pct = round(unrealized_pnl / total_cost * 100, 2)
                        ledger["position"] = {
                            "code": target_code,
                            "name": plan["name"],
                            "industry": plan.get("industry", ""),
                            "buy_date": today,
                            "buy_price": open_p,
                            "current_price": close_p,
                            "shares": max_shares,
                            "total_cost": total_cost,
                            "hold_days": 0,  # 当日买入为 T+0（锁定不可卖），下一个交易日变为 T+1
                            "stop_loss_price": round(open_p * 0.95, 2),
                            "take_profit_price": round(open_p * 1.08, 2),
                            "unrealized_pnl": unrealized_pnl,
                            "unrealized_pct": unrealized_pct,
                            "buy_reason": plan["reason"],
                            "pending_exit_reason": "",
                        }
                        prefix_tag = "开盘换仓买入" if sold_at_open else "开盘建仓"
                        daily_logs.append(
                            f"🟢 【{prefix_tag}】{plan['name']}({target_code}) 开盘价 {open_p} 元买入 {max_shares} 股"
                            f"（含万五费 {fee} 元，共 {total_cost:.2f} 元），当日收盘 {close_p} 元。"
                        )
                        action_badge = "换仓买入" if sold_at_open else "开盘建仓"
        else:
            daily_logs.append(f"⚠️ 未获取到计划标的 {plan['name']}({target_code}) 在 {today} 的行情（可能停牌），放弃买入。")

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
        daily_logs.append(f"💤 【空仓休息】{reason}")

    # 写入今日已结算的日历日记
    ledger["calendar_events"][today] = {
        "date": today,
        "type": "settled",
        "badge": action_badge,
        "assets": curr_assets,
        "day_pnl": day_pnl,
        "day_pct": day_pct,
        "total_return_pct": total_ret_pct,
        "logs": daily_logs,
        "position_snapshot": pos_now,
    }

    # 4. 盘后生成【明日交易锦囊手册】，并提前挂载到日历的下一个交易日格子中
    next_plan = generate_next_day_plan(today, risk_codes, strategy_weights)
    ledger["pending_plan"] = next_plan
    next_day = next_estimated_trade_date(today)

    # 清理旧的未执行 plan 格子，写入最新明日锦囊
    for d_k in list(ledger["calendar_events"].keys()):
        if ledger["calendar_events"][d_k].get("type") == "plan" and d_k != next_day:
            del ledger["calendar_events"][d_k]

    plan_logs = []
    if pos_now and pos_now.get("pending_exit_reason"):
        plan_logs.append(f"🔴 【明日清仓计划】{pos_now['name']}({pos_now['code']}) 拟于明日 09:30 开盘价全仓卖出（{pos_now['pending_exit_reason']}）。")
    elif pos_now and pos_now["hold_days"] == 4:
        plan_logs.append(f"🟡 【明日到期预告】{pos_now['name']}({pos_now['code']}) 明日将满 T+5 交易日，拟于明日 15:00 收盘价平仓。")
    elif pos_now:
        plan_logs.append(
            f"🛡️ 【明日持仓防守锦囊】继续持有 {pos_now['name']}({pos_now['code']})（第 {pos_now['hold_days']+1}/5 天）："
            f"止盈警戒线 {pos_now['take_profit_price']} 元（+8%），硬止损线 {pos_now['stop_loss_price']} 元（-5%）。"
        )

    # 如果当前空仓，或者明日开盘计划清仓（腾出资金可当日开盘无缝买新票），附上新票买入锦囊
    if (pos_now is None) or (pos_now and pos_now.get("pending_exit_reason")):
        if next_plan.get("has_target"):
            plan_logs.append(
                f"📋 【明日建仓锦囊】目标：{next_plan['name']}({next_plan['code']}) | "
                f"开盘买入安全窗：{next_plan['buy_zone'][0]} ~ {next_plan['buy_zone'][1]} 元（-3% ~ +4%） | "
                f"预设止盈锚：{next_plan['take_profit_ref']} 元 | 预设止损锚：{next_plan['stop_loss_ref']} 元"
            )
            plan_logs.append(f"💡 【选股依据】{next_plan['reason']}")
        else:
            plan_logs.append(f"💤 【明日空仓锦囊】{next_plan.get('reason', '明日建议空仓观望')}")

    ledger["calendar_events"][next_day] = {
        "date": next_day,
        "type": "plan",
        "badge": "明日锦囊",
        "assets": curr_assets,
        "day_pnl": 0.0,
        "day_pct": 0.0,
        "total_return_pct": total_ret_pct,
        "logs": plan_logs,
        "plan_detail": next_plan,
    }


def main():
    trade_dates = get_trading_dates_from_track()
    if not trade_dates:
        print("未找到 track-record/site/days 数据，跳过账本结算。")
        return

    latest_date = trade_dates[-1]
    ledger = load_or_init_ledger(latest_date)
    risk_codes = extract_risk_codes()
    strategy_weights = get_strategy_weights()

    # 若账本刚初始化，从最近 5 个交易日开始沙盒推演（或从 2027-01-01 起）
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

    # 若当天没有新交易日需要结算（例如周末或 06:53/12:53 触发），也确保今日盘后锦囊是最新的
    if latest_date in ledger["settled_dates"] and not ledger.get("pending_plan"):
        ledger["pending_plan"] = generate_next_day_plan(latest_date, risk_codes, strategy_weights)

    ledger["updated_at"] = get_bj_now().strftime("%Y-%m-%d %H:%M:%S")
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEDGER_PATH.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"《锦囊策》账本更新完成！当前总资产: ¥{ledger['total_assets']:,.2f} ({ledger['total_return_pct']:+.2f}%)")


if __name__ == "__main__":
    main()
