# -*- coding: utf-8 -*-
"""概念板块涨跌幅计算（纯逻辑，不依赖 Qt/网络，便于单测）——【特殊备注：可回滚·概念追踪】。

口径（docs/plan-concept-tracker.md 第 2 节，已实测）：

- 板块当日涨跌幅 = 成分股当日涨跌幅的**算术平均**；
- 停牌 / 新股 / 取不到行情的成分按 0 计入**分母**——官方指数就是这个口径：
  6 个概念实测里 5 个能对齐到小数点后 4 位，剩下那个差 0.0017pp 正是自算漏了
  几只有成分无行情的股票。
- 历史序列同理：逐日按当日成分股涨跌幅等权平均，取不到当日行情的按 0 计入。
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engine.turnover_ranking import normalize_code

from . import config as ccfg

# 行情表里 pct 的常见字段名（官方快照 / 本地日线口径不同，统一在这里认）
PCT_FIELDS = ("price_change_ratio_pct", "pct", "pct_chg", "change_pct")
# 判「上市首日」要用的开/昨收字段（官方快照与本地实时行情的叫法不一样）
OPEN_FIELDS = ("open_price", "open")
PREV_FIELDS = ("prev_price", "prev_close", "pre_close", "last_close")


def norm_code(raw) -> str:
    """统一为 6 位代码；识别不出返回空串。"""
    return normalize_code(raw) or ""


def pct_between(cur, prev) -> Optional[float]:
    """(cur / prev - 1) * 100；任一侧缺失或 prev <= 0 返回 None。"""
    try:
        c = float(cur)
        p = float(prev)
    except (TypeError, ValueError):
        return None
    if p <= 0:
        return None
    return (c / p - 1.0) * 100.0


def pick_pct(row: Mapping) -> Optional[float]:
    """从行情行里取当日涨跌幅（百分点），取不到返回 None。"""
    for field in PCT_FIELDS:
        if field in (row or {}):
            try:
                return float(row[field])
            except (TypeError, ValueError):
                return None
    return None


def _field(row: Mapping, names: Sequence[str]) -> Optional[float]:
    for name in names:
        if name in (row or {}):
            try:
                return float(row[name])
            except (TypeError, ValueError):
                return None
    return None


def is_listing_day(row: Mapping, gap_pct: float = ccfg.LISTING_DAY_GAP_PCT) -> bool:
    """这一行是不是「上市首日」的行情（它的「前收」其实是发行价）→ 必须剔除。

    判据：开盘相对前收的跳空超过任何涨跌幅限制（见 ``config.LISTING_DAY_GAP_PCT``）。
    取不到开/前收就返回 False（宁可按老口径算，也不乱剔）。
    """
    op = _field(row, OPEN_FIELDS)
    prev = _field(row, PREV_FIELDS)
    if op is None or prev is None or op <= 0 or prev <= 0:
        return False
    return abs(op / prev - 1.0) * 100.0 > float(gap_pct)


def listing_day_codes(rows: Iterable[Mapping]) -> set:
    """一批行情行里属于「上市首日」的 6 位代码集合。"""
    out = set()
    for row in (rows or ()):
        if is_listing_day(row):
            code = norm_code((row or {}).get("thscode") or (row or {}).get("ticker"))
            if code:
                out.add(code)
    return out


def equal_weight_stats(members: Iterable[str],
                       pct_by_code: Mapping[str, float],
                       skip_codes: Optional[Iterable[str]] = None
                       ) -> Tuple[Optional[float], int, int]:
    """``(等权涨跌幅, 成分数, 有行情的成分数)``——同时把覆盖率交出去。

    缺行情的成分按 0 计入分母（对齐官方指数，见模块头）。
    ``skip_codes`` 里的成分**连分母都不进**：上市首日新股（涨跌幅是对发行价算的，
    见 ``is_listing_day``）官方指数同样不计，实测剔除后自算与官方逐位吻合。
    **一个成分都没行情时返回 None 而不是 0**：像 883981 可转债指数这种成分是债券的
    板块，行情表里一条都对不上，若按 0 计入分母就会稳定输出「+0.00%」这种假数据。
    """
    codes = [c for c in (norm_code(m) for m in (members or ())) if c]
    if not codes:
        return None, 0, 0
    skip = {c for c in (norm_code(s) for s in (skip_codes or ())) if c}
    counted = [c for c in codes if c not in skip]
    if not counted:
        return None, len(codes), 0
    total = 0.0
    quoted = 0
    for code in counted:
        v = (pct_by_code or {}).get(code)
        if v is None:
            continue
        total += float(v)
        quoted += 1
    if not quoted:
        return None, len(codes), 0
    return total / len(counted), len(codes), quoted


def equal_weight_pct(members: Iterable[str], pct_by_code: Mapping[str, float],
                     skip_codes: Optional[Iterable[str]] = None) -> Optional[float]:
    """成分股当日涨跌幅等权平均；没有成分或一个都没行情时返回 None。"""
    return equal_weight_stats(members, pct_by_code, skip_codes)[0]


def equal_weight_series(members: Iterable[str],
                        closes_by_code: Mapping[str, Mapping[str, float]],
                        dates: Sequence[str]) -> List[dict]:
    """逐日等权涨跌幅序列（dates 升序；首个交易日只作基准，不出行）。

    ``closes_by_code``：``{6 位代码: {交易日: 收盘价}}``。
    返回 ``[{"date", "pct", "members", "quoted"}]``；``pct=None`` 表示该日
    一个有效基准都没有（如板块整体停牌），调用方应跳过而不是当 0 画。
    """
    codes = [c for c in (norm_code(m) for m in (members or ())) if c]
    days = [str(d) for d in (dates or ())]
    rows: List[dict] = []
    for i in range(1, len(days)):
        cur, prev = days[i], days[i - 1]
        total = 0.0
        quoted = 0
        for code in codes:
            bars = (closes_by_code or {}).get(code) or {}
            p = pct_between(bars.get(cur), bars.get(prev))
            if p is None:
                continue
            total += p
            quoted += 1
        rows.append({
            "date": cur,
            # 一天全都没行情（如整板停牌）时给 None 而不是 0：与当日口径一致，
            # 避免把「没有数据」画成一条 0% 的直线。
            "pct": (total / len(codes)) if (codes and quoted) else None,
            "members": len(codes),
            "quoted": quoted,
        })
    return rows


def build_rows(boards: Iterable[Mapping], pct_by_code: Mapping[str, float],
               official_pct_by_code: Optional[Mapping[str, float]] = None,
               mismatch_pp: float = ccfg.MISMATCH_ALERT_PP,
               skip_codes: Optional[Iterable[str]] = None) -> List[dict]:
    """板块当日明细行（界面表格 / 校核共用）。

    boards 每项形如 ``{"thscode", "name", "family", "members"}``（registry.Board.to_dict()）。
    ``pct_by_code`` 是**全市场个股**当日涨跌幅，用来算等权自算值；只跑官方口径的那一轮
    给空表，此时 ``equal_pct`` 为 None（盘中快路径就是这样：省掉一次全市场个股快照）。

    返回行里三个口径字段：

    - ``pct``：**展示与排序用值** = 官方板块指数优先，官方没有才用等权自算
      （界面折线与排行表都读它，见 service.snapshot 的 rank / with_equal 参数）；
    - ``official_pct`` / ``equal_pct``：两个口径各自的值（界面两列都展示）；
    - ``diff_pp`` = 等权 − 官方；``stale`` 在差值绝对值超过 ``mismatch_pp`` 时为 True，
      表示该板块的成分表很可能过期了。两个口径都要有值才算得出，所以只跑官方口径的
      那一轮不产出过期标记（盘后定稿会两个都算）。

    ``config.MISMATCH_SKIP_FAMILIES``（883 特色族的动态选股型指数）只展示差值、
    不打过期标记——它们与当日成分本就不是等权关系，见 config 里的实测说明。
    """
    official = dict(official_pct_by_code or {})
    skip = {c for c in (norm_code(s) for s in (skip_codes or ())) if c}
    out: List[dict] = []
    for b in boards or ():
        tid = str((b or {}).get("thscode") or "").strip().upper()
        members = (b or {}).get("members") or ()
        n_skip = sum(1 for m in members if norm_code(m) in skip) if skip else 0
        eq, n_members, n_quoted = equal_weight_stats(members, pct_by_code, skip)
        family = str((b or {}).get("family") or ccfg.family_of(tid))
        off = official.get(tid)
        val = off if off is not None else eq
        diff = (eq - off) if (eq is not None and off is not None) else None
        out.append({
            "thscode": tid,
            "name": str((b or {}).get("name") or ""),
            "family": family,
            "members": n_members,
            "quoted": n_quoted,
            # 该板块里被剔掉的上市首日新股数（界面/日志用；不参与等权分母）
            "listing_day": n_skip,
            "coverage": (n_quoted / n_members) if n_members else 0.0,
            "pct": val,
            "official_pct": off,
            "equal_pct": eq,
            "diff_pp": diff,
            "stale": bool(diff is not None and abs(diff) > float(mismatch_pp)
                          and family not in ccfg.MISMATCH_SKIP_FAMILIES),
        })
    return out


def top_movers(rows: Iterable[Mapping], n: int = 5) -> Dict[str, List[dict]]:
    """涨幅前 n / 跌幅前 n，两榜**互斥**（无值的不参与）。

    互斥是给界面用的：涨、跌两组各画一条不同颜色的线，同一个板块同时出现在两组里
    就成了重复曲线。板块数充足（默认 854 个）时与「各自独立取前 n」等价；板块数少于
    2n 时跌幅榜只从涨幅榜之外取，不足就不凑数。
    """
    vals = [r for r in (rows or ()) if (r or {}).get("pct") is not None]
    k = max(0, int(n))
    up = sorted(vals, key=lambda r: r["pct"], reverse=True)[:k]
    picked = {id(r) for r in up}
    rest = [r for r in vals if id(r) not in picked]
    down = sorted(rest, key=lambda r: r["pct"])[:k]
    return {"up": up, "down": down}


def mismatches(rows: Iterable[Mapping], mismatch_pp: float = ccfg.MISMATCH_ALERT_PP) -> List[dict]:
    """自算与官方指数差值超阈值的板块（成分表疑似过期），按差值绝对值降序。

    与 ``build_rows`` 的 stale 标记保持同一套判断：``MISMATCH_SKIP_FAMILIES``
    （883 特色族的动态选股型指数）不参与，否则这些板块天天误报。
    """
    bad = []
    for r in (rows or ()):
        r = r or {}
        if r.get("family") in ccfg.MISMATCH_SKIP_FAMILIES:
            continue
        if r.get("diff_pp") is None or abs(float(r["diff_pp"])) <= float(mismatch_pp):
            continue
        bad.append(r)
    return sorted(bad, key=lambda r: abs(float(r["diff_pp"])), reverse=True)