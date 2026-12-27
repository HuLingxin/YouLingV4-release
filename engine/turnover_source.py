# -*- coding: utf-8 -*-
"""成交排行数据源接入（仅 Mootdx + 本地行业缓存）。

- 实时行情只使用 Mootdx；不可用时返回空，由界面明确提示。
- 行业成分只读本地随包缓存/兜底表；不再联网拉取 QMT 板块。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from config import DATA_DIR
from .industry_fallback import FALLBACK_FILE, IndustryFallbackStore
from .turnover_ranking import normalize_code, keep_a_share

_INDUSTRY_HINTS = ("申万", "行业")
_INDUSTRY_BLOCKLIST = (
    "概念", "板块", "地域", "指数", "基金", "债券", "风格", "融资",
    "次新", "活跃", "预增", "高送转", "举牌", "壳资源", "破净", "ST", "北交所",
)
_SW_BOARD_RE = re.compile(r"^SW\d+[^\d]")
_SW_LEVEL_RE = re.compile(r"^SW(\d)[^\d]")
_SW_PREFIX_RE = re.compile(r"^SW\d+")

INDUSTRY_LEVELS = ("SW1", "SW2", "SW3")
DEFAULT_INDUSTRY_LEVEL = "SW2"


def _sw_level(name: str) -> str:
    """'SW2半导体' -> 'SW2'；非 SW 板块返回 ''。"""
    m = _SW_LEVEL_RE.match(name or "")
    return f"SW{m.group(1)}" if m else ""


def pick_industry_sectors(names, level: str = "SW1") -> List[str]:
    """从板块清单中启发式挑选“行业”板块（只取 level 指定层级）。"""
    out = []
    for n in names or []:
        if not isinstance(n, str):
            continue
        if any(h in n for h in _INDUSTRY_HINTS) and not any(b in n for b in _INDUSTRY_BLOCKLIST):
            out.append(n)
    if out:
        return out
    sw = [n for n in (names or [])
          if isinstance(n, str) and _SW_BOARD_RE.match(n) and not n.endswith("加权")]
    if not sw:
        return []
    same = [n for n in sw if _sw_level(n) == level]
    return same if same else sw


def industry_display(name: str) -> str:
    """'SW1交通运输' -> '交通运输'；其余原样返回。"""
    if name and _SW_PREFIX_RE.match(name):
        return _SW_PREFIX_RE.sub("", name, count=1)
    return name


class TurnoverSource:
    """排行榜行情源：仅 Mootdx；不可用时返回空。"""

    def __init__(self, tdx_path: str = "",
                 mootdx_factory: Optional[Callable] = None):
        self._tdx_path = tdx_path or ""
        self._mootdx_factory = mootdx_factory
        self._mootdx = None
        self.last_error = ""

    def mode(self) -> str:
        return "mootdx"

    def _mootdx_provider(self):
        if self._mootdx is None:
            if self._mootdx_factory is not None:
                self._mootdx = self._mootdx_factory()
            else:
                from data.mootdx_provider import MootdxProvider
                self._mootdx = MootdxProvider(self._tdx_path)
        return self._mootdx

    def realtime(self, codes: List[str], force: bool = False) -> Dict[str, dict]:
        codes = [c for c in codes if keep_a_share(c)]
        if not codes:
            return {}
        try:
            res = self._mootdx_provider().get_realtime_quotes(codes, force=force)
            if res:
                return res
            self.last_error = "Mootdx 实时行情返回为空"
        except Exception as e:
            self.last_error = f"Mootdx 实时行情失败：{e}"
        return {}


class IndustryStore:
    """行业成分缓存：只读随包缓存 + F10 兜底；不再联网拉取 QMT。"""

    def __init__(self, path: Optional[Path] = None, level: Optional[str] = None):
        self._path = Path(path) if path else DATA_DIR / "turnover_industry.json"
        self._level_arg = level
        self.level = level or DEFAULT_INDUSTRY_LEVEL
        self._fallback = IndustryFallbackStore(self._path.with_name(FALLBACK_FILE))
        self._industries: Dict[str, List[str]] = {}
        self._code2ind: Dict[str, str] = {}
        self.updated = ""
        self.last_error = ""
        self._load()

    def _load(self):
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            industries = raw.get("industries", {})
            self._industries = {k: [c for c in v if keep_a_share(c)]
                                for k, v in industries.items() if v}
            self.updated = str(raw.get("updated", ""))
            lvl = str(raw.get("level", "") or "")
            if self._level_arg is None and lvl in INDUSTRY_LEVELS:
                self.level = lvl
            elif self._level_arg is None and not lvl and self._industries:
                self.level = "SW1"
            self._rebuild_reverse()
        except Exception as e:
            self.last_error = f"行业缓存读取失败：{e}"

    def _rebuild_reverse(self):
        self._code2ind = {}
        for ind, codes in self._industries.items():
            for c in codes:
                self._code2ind.setdefault(c, ind)
        for c, name in self._fallback.mapping().items():
            if name:
                self._code2ind.setdefault(c, name)

    def is_empty(self) -> bool:
        return not self._industries

    def is_stale(self, max_age_days: int = 1) -> bool:
        if self.is_empty():
            return True
        if not self.updated:
            return True
        try:
            last = datetime.strptime(str(self.updated), "%Y%m%d").date()
            return (datetime.now().date() - last).days >= max_age_days
        except Exception:
            return True

    def refresh(self) -> bool:
        """在线行业源已移除，保留接口但只沿用本地缓存。"""
        self.last_error = "行业在线源已移除，沿用本地缓存"
        return False

    def topup_missing(self, codes, fetcher=None, force: bool = False) -> int:
        """用通达信 F10 补齐主缓存里没有的股票，返回新增条数。"""
        miss = [c for c in codes or [] if c and c not in self._code2ind]
        if not miss:
            return 0
        if not force and not self._fallback.is_stale():
            return 0
        added = self._fallback.topup(miss, fetcher=fetcher)
        if added:
            self._rebuild_reverse()
        return added

    def industry_of(self, code: str) -> str:
        return self._code2ind.get(code, "")

    def stocks_of(self, industry: str) -> List[str]:
        return list(self._industries.get(industry, []))

    def mapping(self) -> Dict[str, str]:
        return dict(self._code2ind)
