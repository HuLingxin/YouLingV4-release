# -*- coding: utf-8 -*-
"""每日推送归档读取、合并与月度汇总（纯 Python）。"""
import json
import os
from typing import Iterable, List

from engine.history_archive import (_date_dir, list_dates_with_records,
                                    merge_push_dedup)

PUSH_TYPE_INTRADAY = "盘中"
PUSH_TYPE_POST = "盘后"


def _push_type(value) -> str:
    return str(value or PUSH_TYPE_INTRADAY).strip() or PUSH_TYPE_INTRADAY


def _merge_type(old, new) -> str:
    parts = []
    for value in (_push_type(old), _push_type(new)):
        for p in value.split("/"):
            p = p.strip()
            if p and p not in parts:
                parts.append(p)
    ordered = [p for p in ("盘中", "盘后") if p in parts]
    ordered += [p for p in parts if p not in ordered]
    return "/".join(ordered)


def normalize_record(rec: dict, strategy: str = "", date_str: str = "") -> dict:
    """补齐策略/日期/类型/评分字段，返回副本。"""
    out = dict(rec)
    if strategy:
        out["strategy"] = strategy
    out.setdefault("strategy", strategy)
    if date_str:
        out["date"] = date_str
    out["push_type"] = _push_type(out.get("push_type"))
    out.setdefault("score", None)
    return out


def _merge_display(old: dict, new: dict) -> dict:
    out = dict(old)
    out["push_type"] = _merge_type(old.get("push_type"), new.get("push_type"))
    if out.get("score") is None and new.get("score") is not None:
        out["score"] = new.get("score")
    for key in ("name", "pct_chg", "tag", "market"):
        if new.get(key) not in (None, ""):
            out[key] = new.get(key)
    return out


def load_push_day(base_dir: str, strategies: Iterable[str], date_str: str) -> List[dict]:
    """读取某日所有策略的 推送.json，按 (策略, 代码) 合并为一行。"""
    strategy_names = [str(s) for s in (strategies or ())]
    strategy_rank = {name: i for i, name in enumerate(dict.fromkeys(strategy_names))}
    records = []
    seen = {}
    for sname in strategy_names:
        path = os.path.join(_date_dir(base_dir, sname, date_str), "推送.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        for rec in data if isinstance(data, list) else []:
            if not isinstance(rec, dict) or not rec.get("code"):
                continue
            rec = normalize_record(rec, sname, date_str)
            key = (sname, str(rec.get("code", "")))
            if key in seen:
                pos = seen[key]
                records[pos] = _merge_display(records[pos], rec)
            else:
                seen[key] = len(records)
                records.append(rec)
    # 单日每日推送：策略之间按传入的 push_schedule 顺序分组；同策略内部保持
    # 推送.json 的原始顺序（即当日推送先后），不再按代码重排（稳定排序）。
    records.sort(key=lambda r: strategy_rank.get(str(r.get("strategy", "")),
                                                  len(strategy_rank)))
    return records


def list_push_dates(base_dir: str, strategy: str) -> List[str]:
    """策略有 推送.json 的日期列表（YYYYMMDD，升序）。"""
    out = []
    for ds in list_dates_with_records(base_dir, strategy):
        path = os.path.join(_date_dir(base_dir, strategy, ds), "推送.json")
        if os.path.exists(path):
            out.append(ds)
    return out


def has_push_day(base_dir: str, strategy: str, date_str: str) -> bool:
    return os.path.exists(os.path.join(_date_dir(base_dir, strategy, date_str), "推送.json"))


def load_analysis_records(base_dir: str, strategy: str, date_str: str) -> List[dict]:
    """读取某日 分析.json 的真实命中记录；缺失/损坏返回空。"""
    path = os.path.join(_date_dir(base_dir, strategy, date_str), "分析.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return [dict(r) for r in data if isinstance(r, dict) and r.get("code")]


def load_month(base_dir: str, strategies: Iterable[str],
               year: int, month: int) -> List[dict]:
    """读取某月全部策略推送记录；日期升序。"""
    prefix = f"{int(year):04d}{int(month):02d}"
    out = []
    for sname in strategies or ():
        for ds in list_push_dates(base_dir, sname):
            if not ds.startswith(prefix):
                continue
            out.extend(load_push_day(base_dir, [sname], ds))
    out.sort(key=lambda r: (str(r.get("date", "")), str(r.get("code", "")),
                            str(r.get("strategy", ""))))
    return out


def summarize_month(records: List[dict]) -> List[dict]:
    """按 (策略, 代码) 聚合本月推送；日期取最近一次。"""
    groups = {}
    for rec in records or ():
        if not isinstance(rec, dict) or not rec.get("code"):
            continue
        key = (str(rec.get("strategy", "")), str(rec.get("code", "")))
        if key not in groups:
            groups[key] = dict(rec, _count=0, _dates=[])
        g = groups[key]
        g["_count"] += 1
        ds = str(rec.get("date", "") or "")
        if ds and ds not in g["_dates"]:
            g["_dates"].append(ds)
        if ds >= str(g.get("date", "") or ""):
            old_dates = g["_dates"]
            old_count = g["_count"]
            old_score = g.get("score")
            g.update(rec)
            g["_dates"] = old_dates
            g["_count"] = old_count
            if g.get("score") is None and old_score is not None:
                g["score"] = old_score
    out = list(groups.values())
    for g in out:
        g["_dates"] = sorted(g.get("_dates") or [])
    out.sort(key=lambda r: (-int(r.get("_count", 0) or 0),
                            str(r.get("date", "")), str(r.get("code", ""))),
             reverse=False)
    return out


def archive_closing_result(base_dir: str, strategy: str,
                           records: list, date_str: str) -> str:
    """把收盘数据跑出的结果写入 推送.json（盘后类型，不发送）。"""
    normalized = []
    for rec in records or ():
        if isinstance(rec, dict):
            normalized.append(normalize_record(rec, strategy, date_str))
    return merge_push_dedup(base_dir, strategy, normalized, date_str)
