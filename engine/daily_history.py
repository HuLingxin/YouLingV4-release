# -*- coding: utf-8 -*-
"""日线文件历史深度与缺失区间计算（只读）。"""
import os
import struct
from datetime import datetime
from typing import List, Tuple

from domain.calendar import next_trade_day, previous_trade_day

HISTORY_FLOOR_DATE = "20200101"
MIN_DAILY_BARS = 20
SHORT_FILE_BYTES = 10 * 1024
_DAY_STRUCT = struct.Struct("IIIIIfII")


def read_day_dates(path: str) -> List[str]:
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return []
    n = len(raw) // 32
    out = []
    for i in range(n):
        try:
            out.append(str(_DAY_STRUCT.unpack(raw[i * 32:(i + 1) * 32])[0]))
        except struct.error:
            break
    return out


def day_file_stats(path: str) -> dict:
    """返回 size/bars/first/last/short/missing。"""
    exists = os.path.exists(path)
    size = os.path.getsize(path) if exists else 0
    dates = read_day_dates(path) if exists else []
    short = bool(exists and (size < SHORT_FILE_BYTES or len(dates) < MIN_DAILY_BARS))
    return {
        "path": path,
        "exists": exists,
        "size": size,
        "bars": len(dates),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
        "short": short,
        "missing": not exists,
    }


def _prev_trade(day: str) -> str:
    return previous_trade_day(datetime.strptime(day, "%Y%m%d")).strftime("%Y%m%d")


def _next_trade(day: str) -> str:
    return next_trade_day(datetime.strptime(day, "%Y%m%d")).strftime("%Y%m%d")


def missing_ranges(path: str, expect_first: str, expect_last: str
                   ) -> List[Tuple[str, str]]:
    """只返回缺失的日期段，已有区间不返回。

    - 文件不存在：整段；
    - 首日晚于区间首日：只补 [expect_first, 首日前一交易日]；
    - 末日早于区间末日：只补 [末日后一交易日, expect_last]；
    - 两者都有：返回两段。
    区间端点都用交易日对齐；单段为空时不返回。
    """
    stats = day_file_stats(path)
    if not stats["exists"] or stats["bars"] == 0:
        return [(expect_first, expect_last)]
    ranges = []
    first, last = stats["first"], stats["last"]
    if first > expect_first:
        end = _prev_trade(first)
        if end >= expect_first:
            ranges.append((expect_first, end))
    if last < expect_last:
        start = _next_trade(last)
        if start <= expect_last:
            ranges.append((start, expect_last))
    return ranges


def scan_short_files(data_dir: str) -> List[dict]:
    """扫描日线目录，返回短文件列表（不含指数）。"""
    out = []
    for mkt in ("sh", "sz"):
        d = os.path.join(data_dir, "vipdoc", mkt, "lday")
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".day"):
                continue
            code = fn[2:8] if fn[:2] in ("sh", "sz") else fn[:6]
            if mkt == "sh" and code[:3] in ("000", "999"):
                continue
            if mkt == "sz" and code.startswith("399"):
                continue
            st = day_file_stats(os.path.join(d, fn))
            if st["short"]:
                st["market"] = mkt
                st["code"] = code
                out.append(st)
    return out
