# -*- coding: utf-8 -*-
"""分钟线增量同步规划器。

以本地日线为交易基准，调用 IntegrityEngine.check_minute() 找出分钟线缺口，
把「全市场重复下载」改成「只修缺失股票/日期」，避免日线已最新时分钟线仍空转。
"""
from typing import Callable, Optional

from .data_integrity import IntegrityEngine
from .minute_ledger import order_periods, period_finished_today


def build_minute_repair_plan(
    data_dir: str,
    periods=(1, 15),
    depth_days: int = 22,
    repair_depth: int = 60,
    sample: Optional[int] = None,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    resume: bool = True,
):
    """扫描分钟线缺口，返回 (codes_by_period, summary)。

    codes_by_period 可直接传给 MinuteDownloader.repair()。
    summary 用于日志展示：{period: {"missing": n, "gap": n, "deep": n, "mismatch": n}}。
    周期顺序固定「1 分优先、15 分稍后」；resume=True 时跳过「同一天已补齐」的
    周期（断点续跑记账，省掉重复的全市场扫描）；on_progress 用于规划阶段心跳，
    避免全市场读盘期间被看门狗误判无活动。
    """
    log = on_log or (lambda _msg: None)
    # 周期设置为空时回退到 1 分钟，避免整个分钟线维护被空转
    periods = tuple(periods or (1,))
    ordered = order_periods(periods)
    if resume:
        skip = [p for p in ordered if period_finished_today(data_dir, p)]
        if skip:
            ordered = [p for p in ordered if p not in skip]
            log("[分钟] 断点续跑：" + "、".join(f"{p}分" for p in skip)
                + " 今日已补齐，跳过重复扫描")
    if not ordered:
        return {}, {}
    log("[分钟] 正在检查本地分钟线缺口...")
    engine = IntegrityEngine(data_dir, on_log=log,
                             on_progress=on_progress or (lambda c, t: None))
    report = engine.check_minute(
        periods=tuple(ordered), depth_days=depth_days, sample=sample,
        deep_days=repair_depth,
    )

    codes_by_period = {}
    summary = {}
    for period, state in (report.get("periods") or {}).items():
        period = int(period)
        missing_codes = set(state.get("missing_codes") or [])
        gap_codes = set((state.get("gap_days") or {}).keys())
        deep_codes = set((state.get("deep_gap_days") or {}).keys())
        mismatch_dates = dict(state.get("price_mismatch_days") or {})

        normal_codes = sorted(missing_codes | gap_codes)
        deep_only = sorted(deep_codes - set(normal_codes))
        codes_by_period[period] = {
            "codes": normal_codes,
            "deep_codes": deep_only,
            "mismatch_dates": mismatch_dates,
        }
        summary[period] = {
            "checked": state.get("checked", 0),
            "missing": len(missing_codes),
            "gap": len(gap_codes),
            "deep": len(deep_only),
            "mismatch": len(mismatch_dates),
        }

    return codes_by_period, summary


def plan_has_issues(summary) -> bool:
    """判断缺口规划是否存在需要下载的内容。"""
    if not summary:
        return False
    for period, state in summary.items():
        if (state.get("missing") or state.get("gap") or state.get("deep")
                or state.get("mismatch")):
            return True
    return False


def format_plan_summary(summary) -> str:
    """把规划摘要压缩成一行日志。"""
    parts = []
    for period in sorted(summary):
        state = summary[period]
        parts.append(
            f"{period}分: 缺文件{state.get('missing', 0)} "
            f"缺口{state.get('gap', 0)} 深缺口{state.get('deep', 0)} "
            f"价差{state.get('mismatch', 0)}"
        )
    return " | ".join(parts) if parts else "无缺口"
