# -*- coding: utf-8 -*-
"""分钟线补缺台账：周期顺序、进度记账（断点续跑）与失败备案清理。

设计（见 docs/plan-data-selfheal.md §15）：
- 断点续跑的真相来源是本地分钟线文件：中途退出后重新规划只会算出剩余缺口，
  台账只负责「同一天内跳过已补齐的周期」，省掉一次全市场 ~10 分钟的重复扫描；
- 台账与失败备案都落在 data/download_manifest.json 的独立 section，体积极小；
- 某周期补齐（无失败且未被中断）后自动清掉 minute_fallback 失败代码备案，
  避免备案长期占用磁盘。
"""
import logging
from datetime import datetime

from engine.download_manifest import (clear_manifest_section, read_manifest,
                                      write_manifest)

MINUTE_PROGRESS_SECTION = "minute_progress"
MINUTE_FALLBACK_SECTION = "minute_fallback"

_logger = logging.getLogger(__name__)


def order_periods(periods) -> list:
    """周期顺序：1 分优先，其余按数值升序（15 分稍后）。

    1 分是分时/1 分页的数据源，数据量也最大，必须排在前面；15 分只在其后跑，
    被中断时留给下一次续跑（本地文件即断点）。
    """
    try:
        items = list(periods.keys()) if hasattr(periods, "keys") else list(periods or [])
    except TypeError:
        items = []

    def _key(p):
        try:
            value = int(p)
        except (TypeError, ValueError):
            return (1, 10 ** 6)
        return (0 if value == 1 else 1, value)

    return sorted(items, key=_key)


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def read_minute_progress(data_dir) -> dict:
    """读取分钟线进度台账；缺失/损坏返回 {}（不抛）。"""
    section = read_manifest(data_dir).get(MINUTE_PROGRESS_SECTION)
    return section if isinstance(section, dict) else {}


def period_finished_today(data_dir, period) -> bool:
    """该周期是否已在**今天**补齐完成——断点续跑时跳过重复扫描。

    只认当天：次日目标交易日已变化，必须重新扫描（历史记录只保留当天一条）。
    """
    section = read_minute_progress(data_dir)
    if str(section.get("date") or "") != _today():
        return False
    try:
        key = str(int(period))
    except (TypeError, ValueError):
        return False
    state = (section.get("periods") or {}).get(key) or {}
    return bool(state.get("finished"))


def record_minute_period(data_dir, period, ok=0, fail=0, unchanged=0,
                         date: str = "", aborted: bool = False) -> dict:
    """记账一个周期的补缺结果（按日覆盖合并）；返回写入后的该周期记录。

    finished 口径：本周期无失败**且**未被中断——只有它才允许下次跳过扫描。
    写台账失败只记日志，不影响补缺主流程。
    """
    day = str(date or _today())
    try:
        key = str(int(period))
    except (TypeError, ValueError):
        key = str(period)
    record = {
        "ok": int(ok or 0), "fail": int(fail or 0),
        "unchanged": int(unchanged or 0),
        "finished": (int(fail or 0) == 0 and not aborted),
    }
    try:
        prev = read_minute_progress(data_dir)
        periods = dict(prev.get("periods") or {}) if prev.get("date") == day else {}
        periods[key] = record
        write_manifest(data_dir, {
            "section": MINUTE_PROGRESS_SECTION,
            "date": day,
            "periods": periods,
        })
    except Exception as e:
        _logger.warning("分钟线进度台账写入失败（忽略）: %s", e)
    return record


def clear_minute_fallback(data_dir) -> bool:
    """清掉失败代码备案（补齐完成后调用，避免长期占用磁盘）；返回是否真的清了。"""
    return clear_manifest_section(data_dir, MINUTE_FALLBACK_SECTION)
