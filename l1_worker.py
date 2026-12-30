# -*- coding: utf-8 -*-
"""L1 多进程 worker — 子进程独立加载策略与数据源，避免 GIL 串行。

仅在 scanner L1 预筛阶段使用；worker 不依赖 PyQt，可被 spawn 子进程安全 import。
"""
import importlib.util

from config import DEFAULT_STOCK_READ_TIMEOUT_S
from deadline import call_with_deadline

_STRATEGY = None
_PROVIDER = None
_MIN_BARS = 95
_MAX_BARS = 200
_ADJ = "none"


def init(module_path, class_name, provider, min_bars, max_bars, adj):
    """子进程初始化：加载策略实例并持有数据源引用。"""
    global _STRATEGY, _PROVIDER, _MIN_BARS, _MAX_BARS, _ADJ
    _MIN_BARS = min_bars
    _MAX_BARS = max_bars
    _ADJ = adj
    _PROVIDER = provider
    spec = importlib.util.spec_from_file_location("_l1_strategy", module_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _STRATEGY = getattr(mod, class_name)()


def run_batch(items, target_date=None):
    """处理一批 (code, fpath)，返回 ([(item, ok), ...], degraded)。

    degraded 为本批中因子下载失败、按不复权参与预筛的股票数。
    单只股票整段工作（读取+预筛）加硬时限：一只卡顿不能拖住整个批次。
    target_date 非空时，各股 K 线先截至该日再预筛（与
    L2 evaluate 的观察窗口对齐）。
    """
    before = _PROVIDER.factor_download_failures()
    out = []
    for item in items:
        out.append((item, _prefilter_item(item, target_date)))
    degraded = _PROVIDER.factor_download_failures() - before
    return out, degraded


def _prefilter_item(item, target_date=None):
    code = item[0]

    def _work():
        df = kline_upto(_PROVIDER, code, _MAX_BARS, _MIN_BARS, _ADJ, target_date)
        if df is None:
            return False
        return bool(_STRATEGY.prefilter(df))

    try:
        return bool(call_with_deadline(_work, DEFAULT_STOCK_READ_TIMEOUT_S, default=False))
    except Exception:
        return False


def kline_upto(provider, code, max_bars, min_bars, adj, target_date=None):
    """取截至 target_date 的 K 线（L1 预筛用）；不足 min_bars 返回 None。

    历史日期扫描：默认只取 200 根（约 10 个月）。若目标日在较早月份，
    截到 target_date 后只剩几十根 < min_bars，会**把所有正常股票误筛掉**
    （表现为 6 月整月 0 只、7 月只有 200 根窗口能覆盖的月底几天才有结果）。
    所以截完不够时按 2 倍逐步扩大取数窗口，直到够 min_bars 或到达上限。
    """
    df = provider.get_kline(code, max_bars, adjust=adj)
    if df is None or len(df) < min_bars:
        return None
    if target_date and str(df.iloc[-1]["date"]) > target_date:
        cut = df[df["date"] <= target_date].tail(max_bars)
        need = max_bars
        widest = len(df)
        while (cut is None or len(cut) < min_bars) and need < 6400:
            need = need * 2
            wide = provider.get_kline(code, need, adjust=adj)
            if wide is None:
                break
            if len(wide) == widest:
                break                       # 已经取到数据起点，再扩也没有更多
            widest = len(wide)
            cut = wide[wide["date"] <= target_date].tail(max_bars)
        if cut is None or len(cut) < min_bars:
            return None
        return cut
    return df
