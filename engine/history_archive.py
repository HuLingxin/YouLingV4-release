# -*- coding: utf-8 -*-
"""每日预选/推送归档：写入 data_analysis/{策略}/{YYYY_MM_DD}/，供历史浏览读取合并。"""
import json
import os
import tempfile
from datetime import datetime
from typing import List


def _data_dir(base_dir: str, strategy_name: str) -> str:
    return os.path.join(base_dir, "data_analysis", strategy_name.replace(" ", "_"))


def _date_dir(base_dir: str, strategy_name: str, date_str: str) -> str:
    d = f"{date_str[:4]}_{date_str[4:6]}_{date_str[6:8]}"
    return os.path.join(_data_dir(base_dir, strategy_name), d)


def _atomic_write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── 公共 API ──

def archive_daily(base_dir: str, strategy_name: str, kind: str,
                  records: list, date_str: str) -> str:
    """归档当日记录（覆盖写）。kind: 预选|推送。返回写入的完整路径。"""
    path = os.path.join(_date_dir(base_dir, strategy_name, date_str),
                        f"{kind}.json")
    _atomic_write_json(path, records)
    return path


def archive_analysis_daily(base_dir: str, strategy_name: str, records: list,
                           date_str: str, strategy_hash: str,
                           data_date: str = "") -> str:
    """归档分析扫描结果，并写入策略指纹元数据（用于本月重扫时判断策略是否变更）。

    data_date 为扫描时本地数据最新交易日；若小于 date_str，说明归档是在
    “本地数据未覆盖该日”时写入的空档，日后数据补齐应重扫覆盖。
    """
    ddir = _date_dir(base_dir, strategy_name, date_str)
    analysis_path = os.path.join(ddir, "分析.json")
    _atomic_write_json(analysis_path, records)
    meta_path = os.path.join(ddir, "分析.meta.json")
    meta = {
        "strategy_hash": strategy_hash or "",
        "data_date": data_date or "",
        "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _atomic_write_json(meta_path, meta)
    return analysis_path


def load_analysis_meta(base_dir: str, strategy_name: str, date_str: str) -> dict:
    """读取某日分析归档的策略指纹元数据；无元数据返回空 dict。"""
    meta_path = os.path.join(_date_dir(base_dir, strategy_name, date_str),
                             "分析.meta.json")
    if not os.path.exists(meta_path):
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def list_dates_with_records(base_dir: str, strategy_name: str) -> List[str]:
    """返回有归档记录的日期列表(YYYYMMDD,升序)。"""
    root = _data_dir(base_dir, strategy_name)
    if not os.path.isdir(root):
        return []
    dates = []
    for name in os.listdir(root):
        d = os.path.join(root, name)
        if not os.path.isdir(d) or len(name) != 10 or name[4] != "_":
            continue
        try:
            datetime.strptime(name, "%Y_%m_%d")
        except ValueError:
            continue
        dates.append(name.replace("_", ""))
    return sorted(dates)


def list_dates_with_analysis_records(base_dir: str, strategy_name: str) -> List[str]:
    """Return dates that already have an analysis scan archive (YYYYMMDD)."""
    root = _data_dir(base_dir, strategy_name)
    if not os.path.isdir(root):
        return []
    dates = []
    for name in os.listdir(root):
        d = os.path.join(root, name)
        if not os.path.isdir(d) or len(name) != 10 or name[4] != "_":
            continue
        try:
            datetime.strptime(name, "%Y_%m_%d")
        except ValueError:
            continue
        if os.path.exists(os.path.join(d, "分析.json")):
            dates.append(name.replace("_", ""))
    return sorted(dates)


def analysis_records_count(base_dir: str, strategy_name: str, date_str: str):
    """该日「分析.json」记录数；无分析归档返回 None（区别于 0 条的空档归档）。"""
    path = os.path.join(_date_dir(base_dir, strategy_name, date_str), "分析.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return len(data) if isinstance(data, list) else 0
    except (OSError, ValueError):
        return 0


def load_day(base_dir: str, strategy_name: str, date_str: str) -> list:
    """Load one day's records for the analysis view.

    Priority:
    1. analysis scan archive (full-market final signals)
    2. intraday / push final signals
    3. legacy pre-scan archive (only for historical dates)
    Prescreen pool archives are never shown as analysis results.
    """
    ddir = _date_dir(base_dir, strategy_name, date_str)
    if not os.path.isdir(ddir):
        return []

    def _read_json(fpath: str) -> list:
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    files = [fname for fname in os.listdir(ddir) if fname.endswith(".json")]
    if not files:
        return []

    analysis_file = "分析.json"
    final_kinds = ("盘中", "推送")
    prescreen_file = "预筛.json"

    def _has_real(records):
        return any(isinstance(rec, dict) and rec.get("code") for rec in records)

    if analysis_file in files:
        analysis_records = _read_json(os.path.join(ddir, analysis_file))
        final_files = [fname for fname in files
                       if fname.rsplit(".", 1)[0] in final_kinds]
        final_has_real = any(
            _has_real(_read_json(os.path.join(ddir, fname)))
            for fname in final_files
        )
        if _has_real(analysis_records) or not final_has_real:
            selected = [analysis_file]
        else:
            selected = sorted(final_files)
    else:
        final_files = [fname for fname in files
                       if fname.rsplit(".", 1)[0] in final_kinds]
        if final_files:
            selected = sorted(final_files)
        elif prescreen_file in files:
            selected = []
        elif date_str == datetime.now().strftime("%Y%m%d"):
            # 当日仅有旧的「预选」时，通常是刚跑完的盘后预筛选候选池。
            selected = []
        else:
            selected = sorted(files)

    real_records = []
    empty_records = []
    seen = set()
    for fname in selected:
        for rec in _read_json(os.path.join(ddir, fname)):
            if not isinstance(rec, dict):
                continue
            if rec.get("code"):
                key = (rec.get("code"), rec.get("tag"))
                if key in seen:
                    continue
                seen.add(key)
                real_records.append(rec)
            else:
                empty_records.append(rec)

    return real_records or empty_records


def _merge_push_type(old, new) -> str:
    """合并盘中/盘后标记；两边都空时返回空，由调用方补默认。"""
    a = str(old or "").strip()
    b = str(new or "").strip()
    parts = []
    for value in (a, b):
        for p in value.split("/"):
            p = p.strip()
            if p and p not in parts:
                parts.append(p)
    ordered = [p for p in ("盘中", "盘后") if p in parts]
    ordered += [p for p in parts if p not in ordered]
    return "/".join(ordered)


def _merge_push_record(old: dict, new: dict) -> dict:
    """同一天同一策略同一代码再次推送：保留顺序，合并类型与缺失字段。"""
    out = dict(old)
    old_type = old.get("push_type") or "盘中"
    new_type = new.get("push_type") or ""
    out["push_type"] = _merge_push_type(old_type, new_type) or "盘中"
    if out.get("score") is None and new.get("score") is not None:
        out["score"] = new.get("score")
    for key in ("name", "pct_chg", "tag", "market"):
        if new.get(key) not in (None, ""):
            out[key] = new.get(key)
    return out


def merge_push_dedup(base_dir: str, strategy_name: str,
                     new_records: list, date_str: str) -> str:
    """当天多次推送合并（按 strategy+code+tag 去重），合并盘中/盘后标记。"""
    ddir = _date_dir(base_dir, strategy_name, date_str)
    push_path = os.path.join(ddir, "推送.json")
    existing = []
    if os.path.exists(push_path):
        try:
            with open(push_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, list):
                existing = []
        except (OSError, ValueError):
            existing = []
    new_real = [r for r in new_records
                if isinstance(r, dict) and r.get("code")]
    new_empty = [r for r in new_records
                 if isinstance(r, dict) and not r.get("code")]
    merged = []
    index = {}
    for r in list(existing) + list(new_real):
        if not isinstance(r, dict) or not r.get("code"):
            continue
        key = (strategy_name, str(r.get("code", "")), str(r.get("tag", "")))
        if key in index:
            pos = index[key]
            merged[pos] = _merge_push_record(merged[pos], r)
            continue
        index[key] = len(merged)
        item = dict(r)
        item["push_type"] = _merge_push_type(item.get("push_type"), "") or "盘中"
        merged.append(item)
    if new_empty:
        merged.append(dict(new_empty[-1]))
    _atomic_write_json(push_path, merged)
    return push_path


def load_latest_push_records(base_dir: str, strategy_name: str):
    """Return (date_str, records) from the latest 推送.json archive.

    Returns (None, []) when the strategy has no push archive yet.
    """
    dates = list_dates_with_records(base_dir, strategy_name)
    for date_str in reversed(dates):
        path = os.path.join(_date_dir(base_dir, strategy_name, date_str), "推送.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, list) and data:
            return date_str, data
    return None, []
