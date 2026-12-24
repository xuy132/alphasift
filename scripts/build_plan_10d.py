#!/usr/bin/env python3
"""Build and query ledger/jin_nang_plan_10d.json from ledger/jin_nang_ledger.json."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _extract_held_codes(ledger: dict[str, Any]) -> set[str]:
    held: set[str] = set()
    pos = ledger.get("position")
    if isinstance(pos, dict) and pos.get("code"):
        held.add(str(pos["code"]).strip())
    positions = ledger.get("positions")
    if isinstance(positions, list):
        for item in positions:
            if isinstance(item, dict) and item.get("code"):
                held.add(str(item["code"]).strip())
    return held


def build_plan_10d(
    ledger_path: Path,
    out_path: Path,
    window_days: int = 10,
) -> dict[str, Any]:
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    settled_dates = sorted(str(d) for d in ledger.get("settled_dates", []) if d)
    events = ledger.get("calendar_events") or {}
    held_codes = _extract_held_codes(ledger)

    as_of_date = settled_dates[-1] if settled_dates else ""
    window_dates = settled_dates[-window_days:] if window_days > 0 else settled_dates

    merged: dict[str, dict[str, Any]] = {}
    for day in window_dates:
        ev = events.get(day)
        if not isinstance(ev, dict):
            continue
        detail = ev.get("plan_detail")
        if not isinstance(detail, dict):
            continue

        code = str(detail.get("code") or "").strip()
        if not code:
            continue

        entry = merged.get(code)
        if entry is None:
            entry = {
                "code": code,
                "name": detail.get("name", ""),
                "industry": detail.get("industry", ""),
                "last_signal_date": day,
                "hit_dates": [day],
                "hit_count_10d": 1,
                "ref_close": detail.get("ref_close"),
                "avg_score": detail.get("avg_score"),
                "composite_score": detail.get("composite_score"),
                "buy_zone": detail.get("buy_zone"),
                "is_held": code in held_codes,
                "backup": detail.get("backup"),
            }
            merged[code] = entry
        else:
            if day not in entry["hit_dates"]:
                entry["hit_dates"].append(day)
                entry["hit_dates"].sort()
            entry["hit_count_10d"] = len(entry["hit_dates"])
            if day >= entry["last_signal_date"]:
                entry["last_signal_date"] = day
                for k in ("name", "industry", "ref_close", "avg_score", "buy_zone", "backup"):
                    if detail.get(k) is not None:
                        entry[k] = detail[k]
                if detail.get("composite_score") is not None:
                    entry["composite_score"] = detail["composite_score"]
                entry["is_held"] = code in held_codes

    items = sorted(
        merged.values(),
        key=lambda x: (
            x.get("last_signal_date", ""),
            x.get("composite_score") if x.get("composite_score") is not None else -1.0,
            x.get("avg_score") if x.get("avg_score") is not None else -1.0,
        ),
        reverse=True,
    )

    payload = {
        "title": "AlphaSift · 锦囊策 | 10交易日滚动计划本",
        "window_days": window_days,
        "as_of_date": as_of_date,
        "source_ledger": str(ledger_path.as_posix()),
        "items": items,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def pick_from_plan_10d(
    plan_path: Path,
    exclude_codes: set[str] | None = None,
    ref_prices: dict[str, float] | None = None,
    zone_tol: tuple[float, float] = (0.97, 1.04),
) -> dict[str, Any] | None:
    """Pick top non-held candidate optionally inside buy_zone (or tolerance band)."""
    if not plan_path.exists():
        return None
    data = json.loads(plan_path.read_text(encoding="utf-8"))
    excluded = {str(c).strip() for c in (exclude_codes or set())}
    prices = ref_prices or {}

    for item in data.get("items", []):
        code = str(item.get("code") or "").strip()
        if not code or item.get("is_held") or code in excluded:
            continue
        zone = item.get("buy_zone")
        px = prices.get(code)
        if px is not None and isinstance(zone, list) and len(zone) == 2:
            low, high = float(zone[0]), float(zone[1])
            if not (low * zone_tol[0] <= px <= high * zone_tol[1]):
                continue
        return item
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Build 10-day rolling plan ledger.")
    parser.add_argument("--ledger", default="ledger/jin_nang_ledger.json")
    parser.add_argument("--out", default="ledger/jin_nang_plan_10d.json")
    parser.add_argument("--window", type=int, default=10)
    args = parser.parse_args()

    payload = build_plan_10d(Path(args.ledger), Path(args.out), args.window)
    print(f"as_of_date={payload['as_of_date']} items={len(payload['items'])}")


if __name__ == "__main__":
    main()
