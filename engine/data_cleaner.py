# -*- coding: utf-8 -*-
"""本地数据去重清理：清除 .day / .lc1 / .lc15 内的重复记录。

原则：
- 只重写“存在重复键或尾部残片”的文件，内容完全一致的零改动。
- 以现有读取口径为准（.day 按日期、分钟线按时间戳，后者覆盖前者）。
- 写入走原子写（同目录 tmp + os.replace），失败只记录、不中断整体清理。
"""
import os


def _iter_data_files(data_dir):
    """返回 (path, kind)；kind: day / minute。"""
    specs = (
        (("vipdoc", "sh", "lday"), ".day", "day"),
        (("vipdoc", "sz", "lday"), ".day", "day"),
        (("vipdoc", "sh", "minline"), ".lc1", "minute"),
        (("vipdoc", "sz", "minline"), ".lc1", "minute"),
        (("vipdoc", "sh", "fzline"), ".lc15", "minute"),
        (("vipdoc", "sz", "fzline"), ".lc15", "minute"),
    )
    for parts, ext, kind in specs:
        base = os.path.join(data_dir, *parts)
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if name.endswith(ext):
                yield os.path.join(base, name), kind


def _read_records(path, kind):
    if kind == "day":
        from engine.downloader import _read_day_file
        return _read_day_file(path)
    from data.minute_store import read_minute_file
    return read_minute_file(path)


def _canonical_bytes(records):
    return b"".join(records[key] for key in sorted(records.keys()))


def _write_records(path, kind, records):
    if kind == "day":
        from engine.downloader import _write_day_file
        _write_day_file(path, records)
    else:
        from data.minute_store import write_minute_file
        write_minute_file(path, records)


def scan_duplicates(data_dir: str) -> dict:
    """只读扫描重复记录，不写盘。"""
    return _dedupe(data_dir, dry_run=True)


def clean_duplicates(data_dir: str, dry_run: bool = True) -> dict:
    """扫描并清理重复记录；dry_run=True 时只报告。"""
    return _dedupe(data_dir, dry_run=dry_run)


def _dedupe(data_dir, dry_run):
    result = {
        "scanned": 0,
        "rewritten": 0,
        "errors": 0,
        "duplicates_removed": 0,
        "details": [],
    }
    for path, kind in _iter_data_files(data_dir):
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        result["scanned"] += 1
        records = _read_records(path, kind)
        canonical = _canonical_bytes(records)
        if canonical == raw:
            continue
        raw_records = len(raw) // 32
        duplicates = max(0, raw_records - len(records))
        detail = {
            "path": os.path.relpath(path, data_dir).replace("\\", "/"),
            "kind": kind,
            "raw_records": raw_records,
            "unique_records": len(records),
            "duplicates": duplicates,
            "rewritten": False,
            "error": "",
        }
        if not dry_run:
            try:
                _write_records(path, kind, records)
                detail["rewritten"] = True
                result["rewritten"] += 1
            except Exception as exc:
                detail["error"] = str(exc)
                result["errors"] += 1
        result["duplicates_removed"] += duplicates
        result["details"].append(detail)
    return result