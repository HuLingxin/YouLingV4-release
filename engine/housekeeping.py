# -*- coding: utf-8 -*-
"""磁盘残留清理：分析重扫临时区 / 过期日志 / 过期健康报告 / 原子写残留 .tmp。

全部按“时间阈值”判断，幂等；由主窗口的定时器周期调用（启动时另有临时区清理）。
不碰 market_data、data_analysis 正式归档、data/ 业务数据、strategies 等。
"""
import os
import shutil
import time

# 分析重扫临时区（_start_analysis_month_scan / _on_analysis_scan_day 建在分析根目录）
STAGE_PREFIXES = (".analysis_rescan_", ".analysis_day_")
STAGE_MAX_AGE_S = 2 * 3600        # 定时清理时：超过 2 小时没动的临时区才删（避开正在扫描的）
LOG_KEEP_DAYS = 14                # 日志保留最近 14 天
HEALTH_KEEP_DAYS = 60             # 健康报告保留最近 60 天（health-YYYYMMDD.jsonl）
TMP_MAX_AGE_S = 24 * 3600         # 原子写残留 .tmp/.part 超过 1 天才删


def cleanup_analysis_stage_dirs(base_dir, active_roots=(), max_age_s=STAGE_MAX_AGE_S):
    """清理分析重扫临时区，返回删除个数。active_roots 里的活动临时区绝不删。"""
    n = 0
    try:
        names = os.listdir(base_dir)
    except OSError:
        return 0
    active = {os.path.normcase(os.path.abspath(p)) for p in (active_roots or ()) if p}
    for name in names:
        if not name.startswith(STAGE_PREFIXES):
            continue
        p = os.path.join(base_dir, name)
        try:
            if not os.path.isdir(p):
                continue
            if os.path.normcase(os.path.abspath(p)) in active:
                continue
            if max_age_s > 0 and (time.time() - os.path.getmtime(p)) < max_age_s:
                continue
            shutil.rmtree(p, ignore_errors=True)
            if not os.path.exists(p):
                n += 1
        except OSError:
            pass
    return n


def cleanup_old_logs(log_dir, keep_days=LOG_KEEP_DAYS):
    """删除超过保留期的 .log 文件，并删掉被清空的日期目录。返回 (个数, 字节数)。"""
    n = 0
    freed = 0
    cutoff = time.time() - float(keep_days) * 86400
    if not os.path.isdir(log_dir):
        return 0, 0
    for root, _dirs, files in os.walk(log_dir):
        for fn in files:
            if not fn.endswith(".log"):
                continue
            p = os.path.join(root, fn)
            try:
                st = os.stat(p)
                if st.st_mtime < cutoff:
                    os.remove(p)
                    n += 1
                    freed += st.st_size
            except OSError:
                pass
    # 删空目录（保留 log_dir 本身）
    base = os.path.normcase(os.path.abspath(log_dir))
    for root, _dirs, _files in os.walk(log_dir, topdown=False):
        if os.path.normcase(os.path.abspath(root)) == base:
            continue
        try:
            if not os.listdir(root):
                os.rmdir(root)
        except OSError:
            pass
    return n, freed


def cleanup_tmp_files(roots, max_age_s=TMP_MAX_AGE_S):
    """清理原子写/下载残留的 .tmp/.part（只删超龄的）。返回个数。"""
    n = 0
    cutoff = time.time() - float(max_age_s)
    for base in roots:
        if not base or not os.path.isdir(base):
            continue
        for root, _dirs, files in os.walk(base):
            for fn in files:
                if not (fn.endswith(".tmp") or fn.endswith(".part")):
                    continue
                p = os.path.join(root, fn)
                try:
                    if os.stat(p).st_mtime < cutoff:
                        os.remove(p)
                        n += 1
                except OSError:
                    pass
    return n


def cleanup_old_health_reports(log_dir, keep_days=HEALTH_KEEP_DAYS):
    """删除超过保留期的每日健康报告；latest.json 永不删。返回 (个数, 字节数)。"""
    n = 0
    freed = 0
    health_dir = os.path.join(log_dir, "health")
    if not os.path.isdir(health_dir):
        return 0, 0
    cutoff = time.time() - float(keep_days) * 86400
    try:
        names = os.listdir(health_dir)
    except OSError:
        return 0, 0
    for fn in names:
        if not (fn.startswith("health-") and fn.endswith(".jsonl")):
            continue
        p = os.path.join(health_dir, fn)
        try:
            if not os.path.isfile(p):
                continue
            st = os.stat(p)
            if st.st_mtime < cutoff:
                os.remove(p)
                n += 1
                freed += st.st_size
        except OSError:
            pass
    return n, freed


def run_housekeeping(analysis_base_dir, log_dir, data_dir, active_stage_roots=(),
                     stage_max_age_s=STAGE_MAX_AGE_S, keep_days=LOG_KEEP_DAYS,
                     tmp_max_age_s=TMP_MAX_AGE_S,
                     health_keep_days=HEALTH_KEEP_DAYS):
    """跑一轮清理，返回各计数（供日志）。"""
    res = {"staged": 0, "logs": 0, "log_bytes": 0, "health": 0,
           "health_bytes": 0, "tmp": 0}
    res["staged"] = cleanup_analysis_stage_dirs(
        analysis_base_dir, active_stage_roots, stage_max_age_s)
    res["logs"], res["log_bytes"] = cleanup_old_logs(log_dir, keep_days)
    res["health"], res["health_bytes"] = cleanup_old_health_reports(
        log_dir, health_keep_days)
    roots = [log_dir, data_dir,
             os.path.join(analysis_base_dir or "", "data_analysis")]
    res["tmp"] = cleanup_tmp_files([r for r in roots if r], tmp_max_age_s)
    return res
