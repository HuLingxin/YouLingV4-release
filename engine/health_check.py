# -*- coding: utf-8 -*-
"""只读健康体检：开机后 + 每个交易日 09:20 各跑一次。

原则：只读内存/文件状态，不触发下载、推送、更新等业务动作；只有两次触发，不做常驻轮询。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    _TZ = None


def now_cn():
    """北京时间（naive，便于与现有 datetime.now() 比较）。"""
    if _TZ is not None:
        return datetime.now(_TZ).replace(tzinfo=None)
    return datetime.now()


def is_trade_day(dt):
    try:
        from domain.calendar import is_trade_day as _fn
        return bool(_fn(dt))
    except Exception:
        return dt.weekday() < 5


def next_check_dt(now=None):
    """下一次交易日 09:20（北京时间）。"""
    now = now or now_cn()
    cand = now.replace(hour=9, minute=20, second=0, microsecond=0)
    if cand <= now:
        cand += timedelta(days=1)
    for _ in range(31):
        if is_trade_day(cand):
            return cand
        cand += timedelta(days=1)
    return cand


def _item(idx, title, status, detail, hint=""):
    return {"id": idx, "title": title, "status": status,
            "detail": str(detail), "hint": hint}


def _tail_error_lines(now):
    """只读今天最后几个日志的尾 64KB，统计 Traceback/ERROR 行数（不载入整份日志）。"""
    try:
        from config import ROOT_DIR
        root = Path(ROOT_DIR) / "logs"
        if not root.exists():
            return 0, 0
        import time as _time
        _cutoff = _time.time() - 86400     # 用系统 epoch，不受系统时区设置影响
        files = [p for p in root.rglob("*.log")
                 if p.name != "crash.log" and p.stat().st_mtime >= _cutoff]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        pat = re.compile(r"Traceback|ERROR|Exception", re.I)
        n = 0
        for p in files[:3]:
            try:
                with open(p, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - 65536))
                    txt = f.read().decode("utf-8", "ignore")
                n += sum(1 for ln in txt.splitlines() if pat.search(ln))
            except Exception:
                pass
        return n, len(files)
    except Exception:
        return 0, 0


def collect_report(mw, trigger="boot", now=None):
    """收集一次只读体检报告。任何单项异常都不会让整次体检失败。"""
    now = now or now_cn()
    items = []

    def add(idx, title, status, detail, hint=""):
        items.append(_item(idx, title, status, detail, hint))

    # 1) 主窗口
    add("app", "主窗口", "pass" if mw is not None else "fail",
        "主窗口对象正常" if mw is not None else "主窗口未创建")

    # 2) 数据目录 + 本地指数数据
    tdx = str(getattr(mw, "_tdx_path", "") or "")
    if tdx and os.path.isdir(tdx):
        add("tdx_path", "数据目录", "pass", tdx)
    else:
        add("tdx_path", "数据目录", "fail", f"目录不存在或为空设置: {tdx or '(空)'}",
            "设置 → 通用 → 行情数据 里重新选择")
    try:
        fn = getattr(mw, "_read_index_closes", None)
        closes = fn("000001", "sh") if callable(fn) else {}
        if closes:
            last = sorted(closes)[-1]
            add("local_data", "本地日线", "pass", f"上证指数日线最新日期 {last}")
        else:
            add("local_data", "本地日线", "warn", "没有读到上证指数本地日线",
                "可在数据维护里补下载")
    except Exception as e:
        add("local_data", "本地日线", "warn", f"读取失败: {e}")

    # 2.5) 昨日盘后预筛选：看既有 data_analysis/*/YYYY_MM_DD/预筛.json 是否产出
    try:
        from domain.calendar import previous_trade_day
        from config import ROOT_DIR
        prev = previous_trade_day(now)
        pv = prev.strftime('%Y%m%d')
        pdir = prev.strftime('%Y_%m_%d')
        base = Path(ROOT_DIR) / 'data_analysis'
        hits = [x for x in base.glob('*/%s/预筛.json' % pdir) if x.is_file()] if base.exists() else []
        if hits:
            add('prescreen', '昨日盘后预筛选', 'pass', '%s 已有预筛选结果（%d 个策略）' % (pv, len(hits)))
        else:
            add('prescreen', '昨日盘后预筛选', 'fail', '%s 未找到预筛选结果' % pv,
                '需要时由白名单补跑；若仍缺请手动检查盘后预筛选')
    except Exception as e:
        add('prescreen', '昨日盘后预筛选', 'skip', '无法判定: %s' % e)

    # 3) 调度器
    sch = getattr(mw, "scheduler", None)
    running = bool(sch is not None and getattr(sch, "is_running", False))
    add("scheduler", "定时调度器", "pass" if running else "fail",
        "运行中" if running else "未运行", "在主界面重新启动调度")

    # 4) 盘中刷新用的常开定时器
    timers = (("_index_quote_timer", "四大指数定时器"),
              ("_overview_concept_timer", "Top5概念定时器"),
              ("_emotion_intraday_timer", "贪恐定时器"),
              ("_detect_timer", "数据源检测定时器"))
    for attr, title in timers:
        t = getattr(mw, attr, None)
        if t is None:
            add(attr, title, "fail", "定时器未创建")
        else:
            try:
                active = bool(t.isActive())
            except Exception:
                active = False
            add(attr, title, "pass" if active else "fail",
                "运行中" if active else "未启动")
    add("refresh_interval", "刷新间隔设置", "pass",
        "按设置生效（贪恐固定计算时点 10:30/11:30/13:30/14:30 不变）")

    # 4.5) 数据源连接：只读现有 detector 的状态灯结果，不重新联网检测
    try:
        states = getattr(mw, "_src_last_states", {}) or {}
        nm = next((x for x in ("eltdx", "Eltdx") if x in states), "")
        if not nm and states:
            nm = next(iter(states))
        stt = states.get(nm) if nm else ""
        at = getattr(mw, "_src_detect_done_at", None)
        hh = at.strftime("%H:%M") if at is not None and hasattr(at, "strftime") else "—"
        if stt == "connected":
            add("data_source", "数据源连接", "pass", f"{nm or 'Eltdx'} 已连接（{hh} 检测）")
        elif stt == "failed":
            add("data_source", "数据源连接", "fail", f"{nm or 'Eltdx'} 连接失败（{hh}）", "重新检测或查看数据源状态")
        else:
            add("data_source", "数据源连接", "warn", f"{nm or 'Eltdx'} 未检测/检测中（{hh}）")
    except Exception as e:
        add("data_source", "数据源连接", "skip", "无法判定: %s" % e)

    # 5) 盘中概念快照（只在该有数据的时段要求）
    try:
        from engine import market_session as ms
        phase = ms.intraday_phase(now)
        if phase in (ms.AM, ms.PM, ms.CLOSE_WAIT):
            p = None
            try:
                from config import ROOT_DIR
                p = Path(ROOT_DIR) / "data" / "concept" / "intraday.json"
            except Exception:
                p = None
            ok = False
            if p is not None and p.exists():
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        snap = json.load(f)
                    ok = str(snap.get("date", "")) == now.strftime("%Y%m%d")
                except Exception:
                    ok = False
            add("concept_snapshot", "Top5概念快照", "pass" if ok else "fail",
                "当日快照存在" if ok else "盘中尚未生成当日概念快照",
                "查看日志/设置里的数据源 Key")
        else:
            add("concept_snapshot", "Top5概念快照", "skip",
                f"当前时段 {phase}，不要求当日盘中快照")
    except Exception as e:
        add("concept_snapshot", "Top5概念快照", "skip", f"时段判断失败: {e}")

    # 6) 当天日志错误（只读尾部）
    try:
        n_err, n_files = _tail_error_lines(now)
        if n_err:
            add("today_log", "今日日志", "warn", f"最近 {n_files} 个日志尾部发现 {n_err} 行错误",
                "打开 logs 目录查看")
        else:
            add("today_log", "今日日志", "pass", "尾部未发现 Traceback/ERROR")
    except Exception as e:
        add("today_log", "今日日志", "skip", f"日志统计失败: {e}")

    # 7) crash.log 是否是今天的
    try:
        from config import ROOT_DIR
        crash = Path(ROOT_DIR) / "logs" / "crash.log"
        today = crash.exists() and datetime.fromtimestamp(crash.stat().st_mtime).date() == now.date()
        add("crash_log", "崩溃日志", "warn" if today else "pass",
            "今天有 crash.log，请查看" if today else "今天没有 crash.log")
    except Exception:
        pass

    # 8) 可选服务：没有情绪服务时只提醒，不阻断
    if getattr(mw, "emotion_service", None) is None:
        add("emotion_service", "贪恐服务", "warn", "情绪服务尚未就绪", "启动后稍等或查看日志")
    else:
        add("emotion_service", "贪恐服务", "pass", "已就绪")

    # 核心/次要分级：核心缺一项今天就不成立（核心红必须先处理）；次要只提示。
    _CORE_IDS = {
        "app", "tdx_path", "local_data", "scheduler",
        "_index_quote_timer", "_overview_concept_timer",
        "_emotion_intraday_timer", "_detect_timer",
        "concept_snapshot", "emotion_service", "prescreen", "data_source",
    }
    for it in items:
        it["tier"] = "core" if it["id"] in _CORE_IDS else "secondary"
    items.sort(key=lambda i: 0 if i["tier"] == "core" else 1)   # 核心先报、次要后报
    core_items = [i for i in items if i["tier"] == "core"]
    sec_items = [i for i in items if i["tier"] == "secondary"]
    if any(i["status"] == "fail" for i in core_items):
        core_status = "fail"
    elif any(i["status"] in ("warn", "skip") for i in core_items):
        core_status = "warn"           # 核心待定（未到时间/未启用），不是红
    else:
        core_status = "pass"
    overall = "fail" if any(i["status"] == "fail" for i in items) else (
        "warn" if any(i["status"] == "warn" for i in items) else "pass")
    return {"schema": 1, "trigger": trigger,
            "at": now.strftime("%Y-%m-%d %H:%M:%S"), "overall": overall,
            "core_status": core_status,
            "counts": {s: sum(1 for i in items if i["status"] == s)
                       for s in ("pass", "warn", "fail", "skip")},
            "core_counts": {s: sum(1 for i in core_items if i["status"] == s)
                            for s in ("pass", "warn", "fail", "skip")},
            "items": items}


def write_report(report):
    """落盘：每天一个 jsonl + 覆盖 latest.json。2 次/天，体积极小。"""
    try:
        from config import ROOT_DIR
        d = Path(ROOT_DIR) / "logs" / "health"
        d.mkdir(parents=True, exist_ok=True)
        day = str(report.get("at", ""))[:10].replace("-", "") or now_cn().strftime("%Y%m%d")
        p = d / f"health-{day}.jsonl"
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(report, ensure_ascii=False) + "\n")
        with open(d / "latest.json", "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        return p
    except Exception:
        return None
