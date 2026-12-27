# -*- coding: utf-8 -*-
"""全市场名单归一与覆盖率计算（纯 Python，无 Qt / 网络依赖）。"""
from collections import Counter
from typing import Iterable, List, Sequence, Tuple

A_SHARE_PREFIXES = ("60", "00", "30", "68")
COVERAGE_MIN_PCT = 80.0
UNIVERSE_SANITY_MIN = 3000
LOCAL_QUEUE_SUSPECT_MAX = 4000


def market_of(code: str) -> str:
    """按代码前缀返回 sh / sz；非 A 股也按 60/68 归 sh，其余归 sz。"""
    return "sh" if str(code).startswith(("60", "68")) else "sz"


def is_a_share(code: str) -> bool:
    """是否为 6 位 A 股代码。"""
    text = str(code or "").strip()
    return len(text) == 6 and text.isdigit() and text.startswith(A_SHARE_PREFIXES)


def _codes(pairs: Iterable[Sequence[str]]) -> set:
    out = set()
    for item in pairs or ():
        try:
            code = str(item[0]).strip()
        except (TypeError, IndexError):
            continue
        if code:
            out.add(code)
    return out


def coverage_snapshot(local_pairs, remote_pairs,
                      sanity_min: int = UNIVERSE_SANITY_MIN,
                      min_pct: float = COVERAGE_MIN_PCT):
    """计算本地相对源端的覆盖率。

    返回 (coverage, missing_pairs)：
      - coverage 为空 dict 表示源端名单不可用，调用方不要覆盖旧快照；
      - missing_pairs 为 [(code, market), ...]，按代码升序。
    """
    local_codes = _codes(local_pairs)
    remote_codes = _codes(remote_pairs)
    if not remote_codes:
        return {}, []

    covered = local_codes & remote_codes
    missing = sorted(remote_codes - local_codes)
    pct = round(len(covered) * 100.0 / len(remote_codes), 1)
    source_complete = len(remote_codes) >= max(1, int(sanity_min))
    coverage = {
        "local_count": len(local_codes),
        "source_count": len(remote_codes),
        "covered_count": len(covered),
        "coverage_pct": pct,
        "missing_count": len(missing),
        "missing_by_market": dict(Counter(market_of(c) for c in missing)),
        "local_by_market": dict(Counter(market_of(c) for c in local_codes)),
        "source_by_market": dict(Counter(market_of(c) for c in remote_codes)),
        "source_complete": source_complete,
        "severe": bool(source_complete and pct < float(min_pct)),
    }
    return coverage, [(c, market_of(c)) for c in missing]


def merge_pairs(base, extra) -> List[Tuple[str, str]]:
    """按 base → extra 顺序合并；同一代码只保留第一次出现。"""
    out: List[Tuple[str, str]] = []
    seen = set()
    for item in list(base or ()) + list(extra or ()):
        try:
            code, market = str(item[0]).strip(), str(item[1]).strip()
        except (TypeError, IndexError):
            continue
        if not code or code in seen:
            continue
        seen.add(code)
        out.append((code, market or market_of(code)))
    return out
