# -*- coding: utf-8 -*-
"""分钟 K 线 TDX 二进制存储：.lc1(1分)/.lc15(15分)，32 字节/根。"""
import os
import struct

import pandas as pd

from data.atomic_io import atomic_write_bytes

MINUTE_STRUCT = struct.Struct("<IfffffII")  # 32 bytes: ts,o,h,l,c,amount,vol,reserved
MINUTE_PERIODS = {1: ("minline", ".lc1"), 15: ("fzline", ".lc15")}


def _market_sub(code):
    return "sh" if code.startswith(("60", "68")) else "sz"


def minute_path(data_dir, code, period):
    subdir, ext = MINUTE_PERIODS[period]
    mkt = _market_sub(code)
    return os.path.join(data_dir, "vipdoc", mkt, subdir, f"{mkt}{code}{ext}")


def encode_minute_ts(dt):
    return int(f"{dt.year % 100:02d}{dt.month:02d}{dt.day:02d}{dt.hour:02d}{dt.minute:02d}")


def decode_minute_ts(ts):
    s = f"{ts:010d}"
    return f"20{s[0:2]}-{s[2:4]}-{s[4:6]} {s[6:8]}:{s[8:10]}"


def minute_ts_date(ts):
    s = f"{ts:010d}"
    return f"20{s[0:2]}{s[2:4]}{s[4:6]}"


def read_minute_file(path):
    records = {}
    if not os.path.exists(path):
        return records
    try:
        with open(path, "rb") as f:
            buf = f.read()
        for i in range(0, len(buf) - 31, 32):
            ts = MINUTE_STRUCT.unpack(buf[i:i + 32])[0]
            records[ts] = buf[i:i + 32]
    except Exception:
        pass
    return records


def write_minute_file(path, records):
    atomic_write_bytes(path, b"".join(records[ts] for ts in sorted(records.keys())))


def row_to_minute_record(row):
    return MINUTE_STRUCT.pack(
        encode_minute_ts(pd.to_datetime(row["datetime"])),
        float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]),
        float(row.get("amount", 0) or 0), int(row.get("volume", 0) or 0), 0,
    )


def read_minute_df(data_dir, code, period, date_str=""):
    records = read_minute_file(minute_path(data_dir, code, period))
    if not records:
        return None
    rows = []
    for ts in sorted(records.keys()):
        _, o, h, l, c, amount, vol, _ = MINUTE_STRUCT.unpack(records[ts])
        rows.append((decode_minute_ts(ts), minute_ts_date(ts), o, h, l, c, amount, vol))
    df = pd.DataFrame(rows, columns=["datetime", "date", "open", "high", "low",
                                     "close", "amount", "volume"])
    if date_str:
        df = df[df["date"] == date_str]
        if df.empty:
            return None
    return df.reset_index(drop=True)
