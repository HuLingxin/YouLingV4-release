# -*- coding: utf-8 -*-
"""概念板块追踪的落盘层 ——【特殊备注：可回滚·概念追踪】。

产物与既有 data/emotion/ 并列、互不覆盖：

    data/concept/boards.json                 板块目录 + 成分（含来源与时间）
    data/concept/days/{YYYYMMDD}.json        单日全板块等权涨跌幅
    data/concept/intraday.json               当日盘中快照（半日口径，与 days/ 隔离）
    data/concept/constituent_changes.jsonl   成分变更流水
    data/concept/refreshed.json              各类刷新上一次完成时间

为什么「一天一个文件」而不是一个追加式 jsonl：一天一文件可以整份重算覆盖，
重跑、补算、修正都是幂等的；读某板块的历史只需读它涉及的那几天。
写入一律「先写临时文件再 os.replace」，避免界面读到半截文件。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from config import DATA_DIR

from engine import intraday_store

from . import config as ccfg


# ── 目录与路径 ───────────────────────────────────────────────────────────────
def concept_dir(root=None) -> str:
    """概念追踪的数据目录。

    ``root`` 是「数据根目录」（与 config.DATA_DIR 同层），concept 子目录在其下创建；
    不传则用正式目录 ``data/concept``。测试用 root 隔离产物。
    """
    base = os.path.join(str(root) if root else str(DATA_DIR), "concept")
    os.makedirs(base, exist_ok=True)
    return base


def boards_path(root=None) -> str:
    return os.path.join(concept_dir(root), os.path.basename(str(ccfg.BOARDS_FILE)))


def fallback_boards_path(root=None) -> str:
    """随包兜底快照路径。

    与其余产物不同：它**要进发布包**（异机无 QMT、无 Key 时的唯一板块目录），
    所以落在数据根目录（``data/concept_boards_fallback.json``）而不是 ``data/concept/``
    ——后者整目录在 .gitignore 里，随包快照放进去等于没随包。
    """
    base = str(root) if root else str(DATA_DIR)
    return os.path.join(base, os.path.basename(str(ccfg.BOARDS_FALLBACK_FILE)))


def days_dir(root=None) -> str:
    d = os.path.join(concept_dir(root), ccfg.DAYS_SUBDIR)
    os.makedirs(d, exist_ok=True)
    return d


def intraday_path(root=None) -> str:
    return os.path.join(concept_dir(root), ccfg.INTRADAY_FILENAME)


def changes_path(root=None) -> str:
    return os.path.join(concept_dir(root), os.path.basename(str(ccfg.CHANGES_FILE)))


def stamp_path(root=None) -> str:
    return os.path.join(concept_dir(root), os.path.basename(str(ccfg.STAMP_FILE)))


# ── 原子读写 ─────────────────────────────────────────────────────────────────
def _atomic_write_text(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def _read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ── 单日全板块 ───────────────────────────────────────────────────────────────
def day_path(date: str, root=None) -> str:
    return os.path.join(days_dir(root), "%s.json" % str(date))


def save_day(date: str, rows: Iterable[dict], source: str = "", root=None,
             ts: str = "") -> str:
    """整份写入某一天的板块涨跌幅（同一天重复写就是覆盖，天生幂等）。"""
    payload = {
        "date": str(date),
        "ts": ts or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(source or ""),
        "boards": list(rows or ()),
    }
    path = day_path(date, root)
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
    return path


def load_day(date: str, root=None) -> Optional[dict]:
    return _read_json(day_path(date, root))


def day_dates(root=None) -> List[str]:
    """已有交易日（升序）。文件名即日期，坏名字不参与。"""
    d = days_dir(root)
    out = []
    for name in os.listdir(d):
        if name.endswith(".json") and len(name) == 13:
            out.append(name[:-5])
    return sorted(out)


def load_days(dates: Optional[Sequence[str]] = None, root=None) -> Dict[str, dict]:
    """读若干天（默认读全部已有的）。返回 ``{date: payload}``，坏文件跳过。"""
    out: Dict[str, dict] = {}
    for date in (dates if dates is not None else day_dates(root)):
        payload = load_day(date, root)
        if isinstance(payload, dict) and payload.get("boards") is not None:
            out[str(date)] = payload
    return out


def latest_day(root=None) -> Optional[dict]:
    """最近一天的 payload（没有返回 None）。"""
    dates = day_dates(root)
    return load_day(dates[-1], root) if dates else None


# ── 盘中快照（与 days/ 隔离）──────────────────────────────────────────────────
def save_intraday(payload: dict, root=None) -> str:
    """落盘当日盘中快照。

    刻意单独一个文件：盘中值随时间变化（收盘前还是半日口径），写进 days/ 会污染
    历史序列——第二天回看会把 10:30 的值当成那天的收盘值。只留最后一份即可。
    """
    path = intraday_path(root)
    return intraday_store.save_snapshot(payload, path)


def load_intraday(root=None) -> Optional[dict]:
    return intraday_store.load_snapshot(intraday_path(root))


# ── 成分变更流水 ─────────────────────────────────────────────────────────────
def append_changes(changes: Iterable[dict], root=None) -> int:
    """追加成分变更记录（一行一条），返回写入条数。"""
    rows = [c for c in (changes or ()) if isinstance(c, dict)]
    if not rows:
        return 0
    with open(changes_path(root), "a", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(rows)


def load_changes(root=None) -> List[dict]:
    path = changes_path(root)
    out: List[dict] = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


# ── 刷新时间戳 ───────────────────────────────────────────────────────────────
def load_stamps(root=None) -> Dict[str, str]:
    payload = _read_json(stamp_path(root), {})
    return dict(payload) if isinstance(payload, dict) else {}


def save_stamp(key: str, when: str = "", root=None) -> str:
    """记下某类刷新的完成时间（每周成分校核的判定依据）。"""
    stamps = load_stamps(root)
    stamps[str(key)] = str(when or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    _atomic_write_text(stamp_path(root), json.dumps(stamps, ensure_ascii=False, indent=1))
    return stamps[str(key)]


# ── 取用 ─────────────────────────────────────────────────────────────────────
def series_of(thscode: str, dates: Optional[Sequence[str]] = None,
              root=None) -> List[Tuple[str, Optional[float]]]:
    """某板块的 ``[(date, pct)]`` 升序序列（缺当日值给 None，不插值）。"""
    tid = str(thscode or "").strip().upper()
    out: List[Tuple[str, Optional[float]]] = []
    for date, payload in sorted(load_days(dates, root).items()):
        row = None
        for item in payload.get("boards") or ():
            if str(item.get("thscode", "")).upper() == tid:
                row = item
                break
        if row is not None:
            out.append((date, row.get("pct")))
    return out


def series_matrix(thscodes: Sequence[str], dates: Optional[Sequence[str]] = None,
                  root=None) -> Dict[str, List[Tuple[str, Optional[float]]]]:
    """多个板块一次读盘拿全（避免逐板块重复读文件）。"""
    wanted = {str(t).strip().upper() for t in (thscodes or ()) if str(t).strip()}
    out: Dict[str, List[Tuple[str, Optional[float]]]] = {t: [] for t in wanted}
    for date, payload in sorted(load_days(dates, root).items()):
        for item in payload.get("boards") or ():
            tid = str(item.get("thscode", "")).upper()
            if tid in wanted:
                out[tid].append((date, item.get("pct")))
    return out