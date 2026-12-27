# -*- coding: utf-8 -*-
"""本地数据健康台账：状态指纹 + 审查快照。

设计：
- 状态指纹只做 stat（相对路径/大小/mtime_ns），O(文件数)，不读文件内容；
  避免每次下载都全量扫描历史数据。
- 台账落盘 data_dir/download_health.json（原子写），缺失/损坏时降级为“需全量审查”。
- 指纹未变时可复用上次审查结论（历史断档/损坏/深缺口）；
  目标交易日是否滞后仍需每次轻量查尾部。
"""
import hashlib
import json
import os
from datetime import datetime

from data.atomic_io import atomic_write_bytes

_HEALTH_NAME = "download_health.json"
_VERSION = 1

# (父目录, 市场, 子目录, 扩展名)；市场/子目录为 None 时跳过。
_FINGERPRINT_DIRS = (
    ("vipdoc", "sh", "lday", ".day"),
    ("vipdoc", "sz", "lday", ".day"),
    ("vipdoc", "sh", "minline", ".lc1"),
    ("vipdoc", "sz", "minline", ".lc1"),
    ("vipdoc", "sh", "fzline", ".lc15"),
    ("vipdoc", "sz", "fzline", ".lc15"),
    ("xdxr", None, None, ".json"),
)


def health_path(data_dir: str) -> str:
    return os.path.join(data_dir, _HEALTH_NAME)


def compute_state_fingerprint(data_dir: str) -> str:
    """基于 stat 的轻量指纹；目录缺失/无文件也返回稳定值。"""
    entries = []
    for parent, market, sub, ext in _FINGERPRINT_DIRS:
        parts = [p for p in (parent, market, sub) if p]
        base = os.path.join(data_dir, *parts)
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if ext and not name.endswith(ext):
                continue
            fpath = os.path.join(base, name)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            rel = os.path.relpath(fpath, data_dir).replace("\\", "/")
            entries.append((rel, st.st_size, st.st_mtime_ns))
    payload = "\n".join(f"{rel}|{size}|{mtime}" for rel, size, mtime in entries)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def new_ledger() -> dict:
    return {
        "version": _VERSION,
        "updated": "",
        "target_date": "",
        "state_fingerprint": "",
        "audit": None,
        "download": None,
        "dedupe": None,
    }


def load_ledger(data_dir: str) -> dict:
    """读取台账；缺失/损坏返回空台账（version 有效），不抛。"""
    path = health_path(data_dir)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("ledger 内容不是 dict")
        if data.get("version") != _VERSION:
            raise ValueError("ledger 版本不符")
        return data
    except Exception:
        return new_ledger()


def save_ledger(data_dir: str, ledger: dict) -> None:
    """原子写台账；写入失败抛错，由调用方决定降级。"""
    out = dict(ledger)
    out["version"] = _VERSION
    out["updated"] = datetime.now().strftime("%Y%m%d%H%M%S")
    data = json.dumps(out, ensure_ascii=False, indent=1).encode("utf-8")
    atomic_write_bytes(health_path(data_dir), data)


def state_changed(data_dir: str, ledger: dict = None):
    """返回 (是否变化, 当前指纹, ledger)。指纹为空/不一致视为变化。"""
    if ledger is None:
        ledger = load_ledger(data_dir)
    fp = compute_state_fingerprint(data_dir)
    cached = ledger.get("state_fingerprint") or ""
    return cached != fp, fp, ledger


def cached_audit_report(data_dir: str, require_full: bool = False):
    """指纹未变且快照存在时恢复 IntegrityReport；否则返回 None。"""
    ledger = load_ledger(data_dir)
    changed, _fp, _ledger = state_changed(data_dir, ledger)
    audit = ledger.get("audit") or {}
    report_data = audit.get("report")
    if changed or not report_data:
        return None
    if require_full and audit.get("mode") != "full":
        return None
    try:
        from engine.data_integrity import report_from_dict
        return report_from_dict(report_data)
    except Exception:
        return None


def _dedupe_snapshot(dedupe: dict) -> dict:
    """去重结果落台账前瘦身：只留计数与明细条数。

    全市场去重可能重写上千个文件，details 全量落盘会撑大台账并拖慢每次读取；
    封存判定只需要“0 重复、0 错误”这几个计数。
    """
    if not isinstance(dedupe, dict):
        return {}
    snap = {k: dedupe.get(k, 0) for k in
            ("scanned", "rewritten", "duplicates_removed", "errors")}
    details = dedupe.get("details")
    snap["details_count"] = len(details) if isinstance(details, list) else 0
    return snap


def save_audit(data_dir: str, report, mode: str = "full", dedupe: dict = None) -> None:
    """把一次审查结果写入台账，并同步当前状态指纹。

    dedupe 不为 None 时把去重结果一并落盘（去重先于审查执行，指纹与去重后的
    数据状态一致，快照不会自我失效）；不传时保留台账里已有的去重快照——
    状态指纹未变即数据未变，旧结论仍然成立。
    """
    try:
        from engine.data_integrity import report_to_dict
    except Exception:
        return
    ledger = load_ledger(data_dir)
    ledger["state_fingerprint"] = compute_state_fingerprint(data_dir)
    ledger["audit"] = {
        "mode": mode,
        "target_date": getattr(report, "latest", "") or "",
        "report": report_to_dict(report),
    }
    if dedupe is not None:
        ledger["dedupe"] = _dedupe_snapshot(dedupe)
    save_ledger(data_dir, ledger)


def cached_health_snapshot(data_dir: str, require_full: bool = True):
    """指纹未变时一次返回「审查 + 去重」快照；否则返回 None。

    封存判定要同时看“无缺失”和“无重复”，合并到同一次 stat 指纹 gate 下，
    避免两次独立读取读到不同数据状态。返回 dict：
    {"target_date", "report", "dedupe", "fingerprint"}。
    """
    ledger = load_ledger(data_dir)
    changed, fp, _ledger = state_changed(data_dir, ledger)
    if changed:
        return None
    audit = ledger.get("audit") or {}
    report_data = audit.get("report")
    if not report_data:
        return None
    if require_full and audit.get("mode") != "full":
        return None
    try:
        from engine.data_integrity import report_from_dict
        report = report_from_dict(report_data)
    except Exception:
        return None
    return {
        "target_date": audit.get("target_date", "") or "",
        "report": report,
        "dedupe": ledger.get("dedupe"),
        "fingerprint": fp,
    }


def run_post_download_audit(data_dir: str, on_log=None,
                            minute_depth_days: int = 22,
                            minute_repair_depth: int = 60,
                            minute_periods=(1, 15)) -> dict:
    """下载后审查：去重 → 全量完整性检查 → 分钟线检查 → 写入台账。"""
    log = on_log or (lambda m: None)
    from engine.data_cleaner import clean_duplicates
    from engine.data_integrity import IntegrityEngine
    dedupe = clean_duplicates(data_dir, dry_run=False)
    ie = IntegrityEngine(data_dir, on_log=log)
    report = ie.check(mode="full")
    report.minute_depth_days = minute_depth_days
    report.minute_repair_depth = minute_repair_depth
    report.minute = ie.check_minute(
        periods=tuple(minute_periods or (1,)), depth_days=minute_depth_days,
        sample=200, deep_days=minute_repair_depth)
    save_audit(data_dir, report, mode="full", dedupe=dedupe)
    return {"report": report, "dedupe": dedupe}
