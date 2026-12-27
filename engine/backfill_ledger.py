# -*- coding: utf-8 -*-
"""日线区间补全失败备案：记录上一轮补失败的代码，补完即清。

设计（见 docs/plan-backfill-history-impl.md Task 3）：
- 区间补全的断点续跑真相来源是本地 .day 文件（重跑只算剩余缺口），
  备案只是给用户看的辅助信息，补齐后立即删除，避免长期占用磁盘；
- 备案落在 data/download_manifest.json 的独立 section，体积极小；
- 读写失败只记日志，不影响补全主流程。
"""
import logging
from datetime import datetime

from engine.download_manifest import (clear_manifest_section, read_manifest,
                                      write_manifest)

BACKFILL_FAILED_SECTION = "backfill_failed"

_logger = logging.getLogger(__name__)


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def read_backfill_failed(data_dir) -> set:
    """读取失败代码备案；缺失/损坏/类型不符返回空集合（不抛）。"""
    section = read_manifest(data_dir).get(BACKFILL_FAILED_SECTION)
    if not isinstance(section, dict):
        return set()
    codes = section.get("codes")
    if not isinstance(codes, (list, tuple, set)):
        return set()
    return {str(c).strip() for c in codes if str(c).strip()}


def record_backfill_failed(data_dir, codes) -> set:
    """把本轮失败代码并入备案（与既有备案取并集）；返回并集后的集合。"""
    out = read_backfill_failed(data_dir)
    out |= {str(c).strip() for c in (codes or []) if str(c).strip()}
    if not out:
        return out
    try:
        write_manifest(data_dir, {
            "section": BACKFILL_FAILED_SECTION,
            "date": _today(),
            "codes": sorted(out),
            "count": len(out),
        })
    except Exception as e:
        _logger.warning("区间补全失败备案写入失败（忽略）: %s", e)
    return out


def clear_backfill_failed(data_dir) -> bool:
    """清掉失败备案（补齐完成且无失败时调用）；返回是否真的清了。"""
    return clear_manifest_section(data_dir, BACKFILL_FAILED_SECTION)


BACKFILL_EXHAUSTED_SECTION = "backfill_exhausted"


def read_backfill_exhausted(data_dir) -> dict:
    """读取「已探到源端尽头」备案：{code: 当时使用的区间起点}。

    含义：以该起点补过一轮，源端自然截止（exhausted）且无新数据，即该股
    最早数据不早于本地首日。缺失/损坏/类型不符返回空 dict（不抛）。
    """
    section = read_manifest(data_dir).get(BACKFILL_EXHAUSTED_SECTION)
    if not isinstance(section, dict):
        return {}
    codes = section.get("codes")
    if not isinstance(codes, dict):
        return {}
    out = {}
    for code, start in codes.items():
        code = str(code).strip()
        start = str(start or "").strip()
        if code and len(start) == 8 and start.isdigit():
            out[code] = start
    return out


def record_backfill_exhausted(data_dir, items) -> dict:
    """并入尽头备案（与既有备案取并集）；返回并集后的 dict。

    items 为 {code: 起点} 或 (code, 起点) 序列。同一代码保留更早的起点：
    更早的起点探得更深；用户把区间起点再提前时备案自然失配、重新探测。
    """
    out = read_backfill_exhausted(data_dir)
    pairs = items.items() if isinstance(items, dict) else (items or [])
    for code, start in pairs:
        code = str(code).strip()
        start = str(start or "").strip()
        if not code or len(start) != 8 or not start.isdigit():
            continue
        old = out.get(code)
        out[code] = start if not old else min(old, start)
    if not out:
        return out
    try:
        write_manifest(data_dir, {
            "section": BACKFILL_EXHAUSTED_SECTION,
            "date": _today(),
            "codes": dict(sorted(out.items())),
            "count": len(out),
        })
    except Exception as e:
        _logger.warning("区间补全尽头备案写入失败（忽略）: %s", e)
    return out


def clear_backfill_exhausted(data_dir) -> bool:
    """清掉尽头备案（一般不需要：区间起点改早时按条目自然失效）。"""
    return clear_manifest_section(data_dir, BACKFILL_EXHAUSTED_SECTION)
