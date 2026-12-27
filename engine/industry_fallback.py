# -*- coding: utf-8 -*-
"""行业缺失股兜底：用通达信 F10「行业类别」补齐行业缓存里没有的股票。

为什么需要：QMT 的申万板块成分不覆盖近年新上市股票（实测缺 440+ 只，占沪深 A
股约 8%）。而通达信 F10「公司概况」里的「行业类别」写的就是申万路径
（如“医药生物-医疗器械-医疗设备”，新股的“食品饮料-白酒Ⅱ-白酒Ⅲ”同样有），
实测 20/20 命中、0.12 秒/只。

因此这里只补“主缓存缺失”的股票，结果落盘复用：
- 首次全量补齐约 1 分钟；
- 之后每天只会多出当天新上市的那几只，几乎零成本；
- 完全没有网络/通达信服务器不可用时，保持旧兜底表不动，界面照旧。

注意：本模块会联网，**不要**放进启动自检或一键维护等无条件路径。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from config import DATA_DIR

FALLBACK_FILE = "turnover_industry_fallback.json"

# 申万 31 个一级行业：用来判断 F10「行业类别」是不是申万口径
SW1_NAMES = (
    "农林牧渔", "基础化工", "钢铁", "有色金属", "电子", "汽车", "家用电器",
    "食品饮料", "纺织服饰", "轻工制造", "医药生物", "公用事业", "交通运输",
    "房地产", "商贸零售", "社会服务", "综合", "建筑材料", "建筑装饰",
    "电力设备", "国防军工", "计算机", "传媒", "通信", "银行", "非银金融",
    "美容护理", "煤炭", "石油石化", "环保", "机械设备",
)

# 申万为区分同名层级会给二级/三级加罗马数字后缀（白酒Ⅱ/白酒Ⅲ、其他电子Ⅱ），
# 与 QMT 板块名（白酒/其他电子）对齐时统一剥掉
_ROMAN_SUFFIX_RE = re.compile(r"[ⅠⅡⅢ]+$")
# F10 概况是竖线表格，形如：｜行业类别 ｜计算机-计算机设备-其他计算机设备 ｜
_F10_IND_RE = re.compile(r"行业类别\s*[｜|]\s*([^｜|\r\n]+)")


def _norm(name: str) -> str:
    return _ROMAN_SUFFIX_RE.sub("", (name or "").strip())


def parse_industry_path(text: str) -> Dict[str, str]:
    """解析 F10「行业类别」文本 -> {ind1, ind2, ind3, std, raw}。

    std='sw' 表示申万口径（首段命中申万一级名）；'other' 表示通达信对新股
    退回的证监会等口径（如“制造业-电气机械及器材制造业”），此时 ind2 取末段，
    仅作为“有名字总比 — 好”的兜底，不冒充申万。
    """
    raw = (text or "").strip()
    out = {"raw": raw, "ind1": "", "ind2": "", "ind3": "", "std": ""}
    parts = [p.strip() for p in re.split(r"[-－—－>、]", raw) if p.strip()]
    if not parts:
        return out
    if parts[0] in SW1_NAMES:
        out["std"] = "sw"
        out["ind1"] = parts[0]
        if len(parts) >= 3:
            out["ind2"] = _norm(parts[1])
            out["ind3"] = _norm(parts[2])
        elif len(parts) == 2:
            out["ind2"] = _norm(parts[1])
        else:
            out["ind2"] = _norm(parts[0])
    else:
        out["std"] = "other"
        out["ind2"] = _norm(parts[-1])
    return out


def board_name(entry: dict) -> str:
    """兜底条目 -> 展示板块名（默认二级口径，与主缓存一致）。"""
    if not isinstance(entry, dict):
        return ""
    return entry.get("ind2") or entry.get("ind3") or entry.get("ind1") or entry.get("raw") or ""


def _market_of(code: str) -> int:
    """pytdx 市场号：0 深、1 沪、2 北交所。"""
    if code.startswith("6"):
        return 1
    if code.startswith(("4", "8", "9")):
        return 2
    return 0


def fetch_industry_paths(codes: Iterable[str], log: Optional[Callable[[str], None]] = None,
                         max_servers: int = 5, budget_s: float = 60.0) -> Dict[str, dict]:
    """联网取 F10「行业类别」。返回 {code: 解析结果}；失败/无网络返回已拿到的部分。

    整轮带总时间预算：换机/弱网时可能连不上通达信（或限速），不给预算的话一轮能跑
    几十分钟，把后台「成交排行」刷新一直拖住。到点就收工，拿到的部分照常入库，
    剩下的下次刷新继续补。
    """
    from pytdx.hq import TdxHq_API
    from engine.tdx_server_pool import get_pool

    todo = [c for c in codes if c]
    if not todo:
        return {}
    deadline = time.monotonic() + max(1.0, float(budget_s))
    api = TdxHq_API(heartbeat=False)
    pool = get_pool()
    connected = False
    for _ in range(max(1, max_servers)):
        if time.monotonic() >= deadline:
            break
        ip, port = pool.get_server()
        try:
            if api.connect(ip, port, time_out=6):
                connected = True
                break
        except Exception:
            continue
    if not connected:
        if log:
            log("通达信服务器全部不可用，行业兜底跳过")
        return {}
    out: Dict[str, dict] = {}
    today = datetime.now().strftime("%Y%m%d")
    try:
        for code in todo:
            if time.monotonic() >= deadline:
                if log:
                    log(f"行业兜底到时间预算 {budget_s:.0f}s：本轮补 {len(out)}/{len(todo)} 只，其余下次继续")
                break
            mkt = _market_of(code)
            try:
                cats = api.get_company_info_category(mkt, code) or []
                g = next((x for x in cats if x.get("name") == "公司概况"), None)
                if not g:
                    continue
                txt = api.get_company_info_content(
                    mkt, code, g.get("filename"), g.get("start"), g.get("length")) or ""
            except Exception:
                continue
            m = _F10_IND_RE.search(txt.replace("\r", "").replace("\n", ""))
            if not m:
                continue
            parsed = parse_industry_path(m.group(1))
            if not board_name(parsed):
                continue
            parsed["updated"] = today
            out[code] = parsed
    finally:
        try:
            api.disconnect()
        except Exception:
            pass
    return out


class IndustryFallbackStore:
    """缺失股兜底表：{code: {ind1, ind2, ind3, std, raw, updated}}。"""

    def __init__(self, path: Optional[Path] = None):
        self._path = Path(path) if path else DATA_DIR / FALLBACK_FILE
        self._stocks: Dict[str, dict] = {}
        self.updated = ""
        self.last_error = ""
        self._load()

    def _load(self) -> None:
        try:
            if not self._path.exists():
                return
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            stocks = raw.get("stocks", {})
            if isinstance(stocks, dict):
                self._stocks = {k: v for k, v in stocks.items() if isinstance(v, dict)}
            self.updated = str(raw.get("updated", ""))
        except Exception as e:
            self.last_error = f"行业兜底表读取失败：{e}"

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"updated": self.updated, "source": "tdx_f10",
                       "stocks": self._stocks}
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as e:
            self.last_error = f"行业兜底表写入失败：{e}"

    def is_empty(self) -> bool:
        return not self._stocks

    def is_stale(self, max_age_days: int = 1) -> bool:
        if self.is_empty() or not self.updated:
            return True
        try:
            last = datetime.strptime(str(self.updated), "%Y%m%d").date()
            return (datetime.now().date() - last).days >= max_age_days
        except Exception:
            return True

    def mapping(self) -> Dict[str, str]:
        """代码 -> 兜底板块名（二级口径）。"""
        return {c: board_name(v) for c, v in self._stocks.items() if board_name(v)}

    def entry(self, code: str) -> dict:
        return self._stocks.get(code) or {}

    def missing(self, codes: Iterable[str]) -> List[str]:
        return [c for c in codes if c and c not in self._stocks]

    def topup(self, codes: Iterable[str], fetcher: Optional[Callable] = None) -> int:
        """补齐 codes 里还没有记录的股票，返回新增条数。fetcher 可注入用于测试。"""
        todo = self.missing(codes)
        if not todo:
            return 0
        fetch = fetcher or fetch_industry_paths
        try:
            got = fetch(todo) or {}
        except Exception as e:
            # 兜底逻辑绝不该把主流程带崩：取不到就原样返回，旧表不动
            self.last_error = f"行业兜底取数失败：{e}"
            return 0
        if not got:
            return 0
        self._stocks.update(got)
        self.updated = datetime.now().strftime("%Y%m%d")
        self._save()
        return len(got)
