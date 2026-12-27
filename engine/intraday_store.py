# -*- coding: utf-8 -*-
"""盘中快照（intraday.json）的共用落盘与「当日的才算」判定。

贪恐 V2（``data/emotion/intraday.json``）与概念追踪（``data/concept/intraday.json``）
本是两份实现、同一条纪律：

* 盘中值是**半日口径**（成交额折算、指数缺失、随时刻变化），只能单独一份文件、
  只留最后一轮，**绝不能写进逐日序列**（`series.jsonl` / `days/`）——否则第二天回看
  会把 10:30 的值当成那天的收盘值；
* 读取端必须校验「是不是当日的」：隔夜残留 / 上一轮落盘不能贴到今天的图上；
* 写入一律「先写临时文件再 ``os.replace``」，避免界面读到半截文件。

本模块只管文件与判定，不碰口径：折算、缺失、定稿优先都在各自的 engine 里。
"""
import json
import os


def atomic_write_text(path: str, text: str) -> None:
    """写临时文件再原子替换（同目录，``os.replace`` 在 Windows 上也是原子的）。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def save_snapshot(payload: dict, path: str, indent=None) -> str:
    """落盘一份盘中快照，返回写入路径（目录必须已存在）。"""
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=indent))
    return path


def load_snapshot(path: str):
    """读盘中快照；不存在 / 坏文件 / 非 JSON 一律返回 None（绝不抛）。"""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def is_current_day(payload, day: str) -> bool:
    """这份快照是不是 ``day``（YYYYMMDD）当日的：非 dict / 缺 date / 日期不符都算否。"""
    if not isinstance(payload, dict):
        return False
    return str(payload.get("date") or "") == str(day or "")