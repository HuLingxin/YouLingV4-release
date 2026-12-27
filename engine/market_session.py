# -*- coding: utf-8 -*-
"""交易时段判据（纯函数）——盘中刷新簇共用。

两个概念刻意分开，别混用：

* ``in_intraday_session``：「盘中口径」是否成立（交易日 09:30~15:00，**闭区间、含午休**）。
  与 ``engine/emotion/intraday.py`` 旧实现的判据逐位一致：盘中快照、成交额折算、
  实时行情预热都用它，改口径要连 ``engine/emotion/config.py`` 一起看；
* ``intraday_phase``：「这一刻该不该刷新」的时段划分。11:30 归 ``LUNCH``——
  行情 11:30 之后不再变动，接着刷只会拿到重复值；这与概念页、主窗口原来的
  ``1130 <= hm < 1300`` 判据一致。

只依赖 ``domain.calendar``；不做 IO / 网络 / UI，可被 engine 与 ui 同时引用。
"""

from datetime import datetime

from domain.calendar import is_trade_day

# 时段常量（intraday_phase 的取值）
OFF_DAY = "off_day"        # 非交易日
PRE_OPEN = "pre_open"      # 交易日开盘前
AM = "am"                  # 上午连续竞价 09:30~11:30（11:30 整点归 LUNCH）
LUNCH = "lunch"            # 午休 11:30~13:00
PM = "pm"                  # 下午连续竞价 13:00~15:00
CLOSE_WAIT = "close_wait"  # 15:00 后、定稿时刻前（此时还要再取一次全天值）
POST_CLOSE = "post_close"  # 已过定稿时刻（15:05）

# 时间界（分钟数，含秒）；与 emotion/intraday 的 _OPEN_MIN/_AM_END_MIN/_PM_START_MIN/_CLOSE_MIN 同值
OPEN_MIN = 9 * 60 + 30      # 09:30
AM_END_MIN = 11 * 60 + 30   # 11:30
PM_START_MIN = 13 * 60      # 13:00
CLOSE_MIN = 15 * 60         # 15:00
FINALIZE_MIN = 15 * 60 + 5  # 15:05：盘后定稿判定的起算点


def minutes_of_day(now: datetime = None) -> int:
    """一天中的分钟数（只看时/分，与旧实现的 ``hm = hour*100+minute`` 同粒度）。"""
    now = now or datetime.now()
    return int(now.hour) * 60 + int(now.minute)


def intraday_phase(now: datetime = None) -> str:
    """这一刻处于哪个时段（见模块常量）。"""
    now = now or datetime.now()
    if not is_trade_day(now):
        return OFF_DAY
    m = minutes_of_day(now)
    if m < OPEN_MIN:
        return PRE_OPEN
    if m < AM_END_MIN:
        return AM
    if m < PM_START_MIN:
        return LUNCH
    if m <= CLOSE_MIN:
        return PM
    if m < FINALIZE_MIN:
        return CLOSE_WAIT
    return POST_CLOSE


def in_intraday_session(now: datetime = None) -> bool:
    """「盘中口径」是否成立：交易日 09:30~15:00（闭区间、含午休）。

    与旧 ``engine.emotion.intraday.in_session`` 判据逐位一致（那里改为调用本函数）。
    """
    now = now or datetime.now()
    if not is_trade_day(now):
        return False
    return OPEN_MIN <= minutes_of_day(now) <= CLOSE_MIN


def finalize_cutoff_reached(now: datetime = None) -> bool:
    """是否已到「盘后定稿」的起算时刻（交易日 15:05 及以后）。"""
    now = now or datetime.now()
    return bool(is_trade_day(now)) and minutes_of_day(now) >= FINALIZE_MIN