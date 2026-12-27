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
        df = _PROVIDER.get_kline(code, _MAX_BARS, adjust=_ADJ)
        if df is None or len(df) < _MIN_BARS:
            return False
        if target_date:
            if str(df.iloc[-1]["date"]) > target_date:
                df = df[df["date"] <= target_date].tail(_MAX_BARS)
                if df is None or len(df) < _MIN_BARS:
                    return False
        return bool(_STRATEGY.prefilter(df))

    try:
        return bool(call_with_deadline(_work, DEFAULT_STOCK_READ_TIMEOUT_S, default=False))
    except Exception:
        return False