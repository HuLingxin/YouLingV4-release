# -*- coding: utf-8 -*-
"""只读数据健康诊断：不下载、不写盘。"""
import json
import os
from datetime import datetime

from domain.calendar import previous_trade_day
from engine.daily_history import scan_short_files, read_day_dates


def _latest_date(data_dir: str) -> str:
    latest = ""
    for mkt in ("sh", "sz"):
        d = os.path.join(data_dir, "vipdoc", mkt, "lday")
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if not fn.endswith(".day"):
                continue
            dates = read_day_dates(os.path.join(d, fn))
            if dates and dates[-1] > latest:
                latest = dates[-1]
    return latest


def run(data_dir: str, provider=None) -> dict:
    short = scan_short_files(data_dir)
    latest = _latest_date(data_dir)
    try:
        expected = previous_trade_day(datetime.now()).strftime("%Y%m%d")
    except Exception:
        expected = ""
    source_ok = False
    source_error = "未检查（未注入 provider）"
    if provider is not None:
        try:
            df = provider.get_kline("600000", 2, adjust="none")
            source_ok = df is not None and len(df) > 0
            source_error = "" if source_ok else "K线返回空"
        except Exception as e:
            source_error = str(e)
    total = 0
    for mkt in ("sh", "sz"):
        d = os.path.join(data_dir, "vipdoc", mkt, "lday")
        if os.path.isdir(d):
            total += sum(1 for fn in os.listdir(d) if fn.endswith(".day"))
    return {
        "latest": latest,
        "expected": expected,
        "total_files": total,
        "short_files": len(short),
        "short_by_market": {m: sum(1 for s in short if s.get("market") == m)
                            for m in ("sh", "sz")},
        "source_ok": source_ok,
        "source_error": source_error,
    }


if __name__ == "__main__":
    import sys
    from config import ROOT_DIR
    print(json.dumps(run(str(ROOT_DIR / "market_data")), ensure_ascii=False, indent=2))
