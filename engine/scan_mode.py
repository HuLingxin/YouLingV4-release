# -*- coding: utf-8 -*-
"""扫描模式判断：盘中实时 vs 收盘数据（纯逻辑，无 Qt 依赖）。

「开始扫描」合并「盘中实时」后，由本模块决定：
  - 所选日期 = 最新交易日 且 现在是盘中 → 盘中实时选股
  - 其它（历史某天 / 最新交易日盘后）→ 收盘数据选股
  - 最新交易日盘后且数据未齐 → 返回 warn 提示「需下载补全」（数据已收盘则不提示）
"""
from datetime import datetime

# 盘中时段（HHMM 闭区间），与 ui/main_window.py 的 _is_trading_time 口径一致
TRADING_START_HM = 925    # 09:25
TRADING_END_HM = 1505     # 15:05


def resolve_scan_mode(chosen_date: str, now: datetime, latest_trade_date: str,
                      data_ready: bool) -> dict:
    """判断扫描模式。

    Args:
        chosen_date: 选择日期 YYYYMMDD
        now: 当前时间
        latest_trade_date: 最新交易日 YYYYMMDD（可能为空串）
        data_ready: 本地数据是否已覆盖 chosen_date（收盘数据就绪）

    Returns:
        {"mode": "intraday"|"close", "warn": str}；warn 非空表示需弹提示。
    """
    hm = now.hour * 100 + now.minute
    is_trading = TRADING_START_HM <= hm <= TRADING_END_HM
    is_latest = bool(latest_trade_date) and chosen_date == latest_trade_date

    if is_latest and is_trading:
        return {"mode": "intraday", "warn": ""}

    if is_latest and not data_ready:
        return {"mode": "close",
                "warn": "本地数据未覆盖最新交易日（收盘数据未就绪），需下载补全后再选股"}

    return {"mode": "close", "warn": ""}
