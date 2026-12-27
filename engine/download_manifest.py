# -*- coding: utf-8 -*-
"""下载记录 manifest：记录上次下载摘要，供完整性检查对照本地落盘一致性。

设计：
- 只记摘要避免撑大文件：ok_codes 抽样（排序后每 50 个取 1）存 sha + 抽样列表
- 原子写 data/download_manifest.json（同目录 tmp + os.replace）
- 损坏/版本不符 → 降级返回 {"version": 0}，不阻塞下载流程
"""
import hashlib
import json
import logging
import os
from datetime import datetime

from data.atomic_io import atomic_write_bytes

_MANIFEST_NAME = "download_manifest.json"
_MANIFEST_VERSION = 1
_MAX_SAMPLE = 100

_logger = logging.getLogger(__name__)


def _manifest_path(data_dir: str) -> str:
    return os.path.join(data_dir, _MANIFEST_NAME)


def _sample_codes(codes) -> list:
    """自适应抽样：满市场约 100 只，小列表全保留（方便复查）。"""
    uniq = sorted(set(codes))
    step = max(1, len(uniq) // _MAX_SAMPLE)
    return uniq[::step]


def ok_codes_sha(codes) -> str:
    """对 ok_codes 抽样计算稳定摘要（与顺序无关）。"""
    sample = _sample_codes(codes)
    return hashlib.sha256(",".join(sample).encode("utf-8")).hexdigest()


def read_manifest(data_dir: str) -> dict:
    """读取 manifest；缺失/损坏返回 {"version": 0} 并记日志（不抛）。"""
    p = _manifest_path(data_dir)
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("manifest 内容不是 dict")
        return data
    except FileNotFoundError:
        return {"version": 0}
    except Exception as e:
        _logger.warning("读取下载记录失败（降级为空）: %s", e)
        return {"version": 0}


def write_manifest(data_dir: str, entry: dict) -> None:
    """原子写入一条下载记录（section: daily/minute/universe），失败抛错由调用方兜底。

    entry 至少含 section/date/mode/success/failed/skipped/write_errors；
    提供 ok_codes 时自动生成 ok_codes_sha + ok_codes_sample。
    """
    section = entry.get("section", "daily")
    now = datetime.now().strftime("%Y%m%d%H%M%S")
    out = read_manifest(data_dir)
    if out.get("version", 0) != _MANIFEST_VERSION:
        out = {"version": _MANIFEST_VERSION}
    record = dict(entry)
    record.pop("section", None)
    codes = record.pop("ok_codes", None)
    if codes:
        record["ok_codes_sha"] = ok_codes_sha(codes)
        record["ok_codes_sample"] = _sample_codes(codes)
    record.setdefault("started", now)
    record.setdefault("finished", now)
    out[section] = record
    out["updated"] = now
    data = json.dumps(out, ensure_ascii=False, indent=1).encode("utf-8")
    atomic_write_bytes(_manifest_path(data_dir), data)


def read_universe(data_dir: str) -> dict:
    """读取顶层 universe 快照；缺失/损坏/非 dict 返回 None。"""
    data = read_manifest(data_dir)
    value = data.get("universe")
    return value if isinstance(value, dict) else None


def write_universe(data_dir: str, coverage: dict, source: str = "") -> None:
    """写入顶层 universe 快照；复用 manifest 的原子写与损坏降级。"""
    if not coverage:
        return
    entry = dict(coverage)
    entry["section"] = "universe"
    if source:
        entry["source"] = str(source)
    entry.setdefault("checked_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    write_manifest(data_dir, entry)


def clear_manifest_section(data_dir: str, section: str) -> bool:
    """删除 manifest 中某个 section（原子写）；不存在或写入失败返回 False。

    供分钟线补齐后清理失败代码备案（避免长期占用磁盘）等场景使用；
    manifest 缺失/损坏时零动作，不影响主流程。
    """
    out = read_manifest(data_dir)
    if out.get("version", 0) != _MANIFEST_VERSION or section not in out:
        return False
    try:
        out.pop(section, None)
        out["updated"] = datetime.now().strftime("%Y%m%d%H%M%S")
        data = json.dumps(out, ensure_ascii=False, indent=1).encode("utf-8")
        atomic_write_bytes(_manifest_path(data_dir), data)
        return True
    except Exception as e:
        _logger.warning("清理下载记录失败（忽略）: %s", e)
        return False
