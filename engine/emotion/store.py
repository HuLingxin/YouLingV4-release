# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""贪恐指数 V2 的落盘层（目录与文件约定见 docs/plan-emotion-index.md §4.8）。

产物与既有 data/fear_greed/ 完全并列、互不覆盖：
  data/emotion/features/{YYYYMMDD}.json   单日全市场因子原始量
  data/emotion/series.jsonl               逐日一行（回放输入）
  data/emotion/latest.json                最近一次 snapshot
  data/emotion/cache.json                 {缓存键: snapshot}

写入一律「先写临时文件再 os.replace」，避免界面/回放读到半截文件。
"""

import hashlib
import json
import os

from config import DATA_DIR

from engine import intraday_store

from . import config


# ── 目录 ────────────────────────────────────────────────────────────────────
def data_dir(root=None) -> str:
    """贪恐 V2 的数据目录。

    root 是「数据根目录」（与 config.DATA_DIR 同层级），emotion 子目录在其下创建；
    不传则用正式目录 data/emotion。测试/多实例通过传 root 隔离产物。
    """
    parent = str(root) if root else str(DATA_DIR)
    base = os.path.join(parent, config.DATA_SUBDIR)
    os.makedirs(base, exist_ok=True)
    return base


def features_dir(root=None) -> str:
    d = os.path.join(data_dir(root), config.FEATURES_SUBDIR)
    os.makedirs(d, exist_ok=True)
    return d


# ── 原子写入 ────────────────────────────────────────────────────────────────
def _atomic_write_text(path: str, text: str):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ── 单日特征 ────────────────────────────────────────────────────────────────
def save_features(date: str, payload: dict, root=None) -> str:
    path = os.path.join(features_dir(root), f"{date}.json")
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
    return path


def load_features(date: str, root=None):
    return _read_json(os.path.join(features_dir(root), f"{date}.json"))


# ── 逐日序列（回放输入）────────────────────────────────────────────────────
def series_path(root=None) -> str:
    return os.path.join(data_dir(root), config.SERIES_FILENAME)


def _valid_date(text) -> bool:
    """序列行日期必须是 8 位数字（YYYYMMDD）；'nan'/空/脏值一律视为无效行。"""
    s = str(text or "")
    return len(s) == 8 and s.isdigit()


def load_series(root=None) -> list:
    """读取整条序列，按日期升序。坏行/无效日期行跳过，不让单行损坏拖垮回放。"""
    path = series_path(root)
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if not _valid_date(row.get("date")):
                continue
            rows.append(row)
    rows.sort(key=lambda r: str(r.get("date", "")))
    return rows


def series_dates(root=None) -> set:
    return {str(r.get("date")) for r in load_series(root)}


def append_series(rows: list, root=None) -> int:
    """追加逐日行（按 date 去重：同一天只保留最后写入的一条）。返回写入条数。"""
    if not rows:
        return 0
    path = series_path(root)
    incoming = {str(r.get("date")): r for r in rows if _valid_date(r.get("date"))}
    keep = [r for r in load_series(root) if str(r.get("date")) not in incoming]
    keep.extend(incoming.values())
    keep.sort(key=lambda r: str(r.get("date", "")))
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep)
    _atomic_write_text(path, text)
    return len(incoming)


# ── 快照与缓存 ──────────────────────────────────────────────────────────────
def save_latest(snapshot: dict, root=None) -> str:
    path = os.path.join(data_dir(root), config.LATEST_FILENAME)
    _atomic_write_text(path, json.dumps(snapshot, ensure_ascii=False, indent=2))
    return path


def load_latest(root=None):
    return _read_json(os.path.join(data_dir(root), config.LATEST_FILENAME))


# ── 盘中当日快照（与 series.jsonl 完全隔离）─────────────────────────────────
def save_intraday(snapshot: dict, root=None) -> str:
    """落盘「当日盘中快照」。

    刻意单独一个文件：盘中值是**半日口径**（成交额折算、指数缺失），写进 series.jsonl
    会污染回放序列，让第二天的盘后回放把半日值当成历史。只留最后一份即可。
    """
    path = os.path.join(data_dir(root), config.INTRADAY_FILENAME)
    return intraday_store.save_snapshot(snapshot, path, indent=2)


def load_intraday(root=None):
    return intraday_store.load_snapshot(
        os.path.join(data_dir(root), config.INTRADAY_FILENAME))


def cache_key(date: str, universe: str, timeframe: str, fingerprint: str) -> str:
    """缓存键 = date + universe + timeframe + 算法指纹（见 §4.8）。"""
    return "|".join([str(date), str(universe), str(timeframe), str(fingerprint)])


def load_cache(root=None) -> dict:
    return _read_json(os.path.join(data_dir(root), config.CACHE_FILENAME), default={}) or {}


def save_cache(key: str, value, root=None) -> str:
    path = os.path.join(data_dir(root), config.CACHE_FILENAME)
    cache = load_cache(root)
    cache[str(key)] = value
    _atomic_write_text(path, json.dumps(cache, ensure_ascii=False, indent=2))
    return path


# ── 算法指纹 ────────────────────────────────────────────────────────────────
def _norm_source_bytes(path: str) -> bytes:
    """源码规范化（去 BOM / 统一换行 / 去行尾空白），口径同 engine/strategy_manager.py。"""
    try:
        raw = open(path, "rb").read()
    except OSError:
        return b""
    try:
        text = raw.decode("utf-8-sig", errors="surrogateescape")
    except Exception:
        return raw
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(ln.rstrip() for ln in text.split("\n")).strip().encode(
        "utf-8", errors="surrogateescape")


def source_fingerprint() -> str:
    """本包全部源码的规范化 sha256 前 16 位。

    为什么：算法一改，缓存键自动失效，避免回放结果出现「新旧算法混算」的历史。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    h = hashlib.sha256()
    for name in sorted(os.listdir(here)):
        if not name.endswith(".py"):
            continue
        h.update(name.encode("utf-8"))
        h.update(_norm_source_bytes(os.path.join(here, name)))
    return h.hexdigest()[:16]
