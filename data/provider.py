
"""数据提供者抽象接口。"""
import threading
import time
from abc import ABC, abstractmethod
from typing import Optional

import pandas as pd

from .name_fetch import name_map_complete


def normalize_minute_bars(df):
    """标准化网络分钟 K 线：输出 datetime/open/high/low/close/amount/volume。"""
    if df is None or len(df) == 0:
        return None
    if "datetime" not in df.columns:
        return None
    out = df.reset_index(drop=True).copy()
    out["datetime"] = pd.to_datetime(out["datetime"], errors="coerce")
    out = out.dropna(subset=["datetime"])
    renames = {}
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col not in out.columns:
            for alt in (col.capitalize(), col.upper(), "vol" if col == "volume" else None):
                if alt is None:
                    continue
                if alt in out.columns:
                    renames[alt] = col
                    break
    if renames:
        out = out.rename(columns=renames)
    if "amount" not in out.columns:
        out["amount"] = 0.0
    if "volume" not in out.columns:
        out["volume"] = 0
    wanted = ["datetime", "open", "high", "low", "close", "amount", "volume"]
    return out[[c for c in wanted if c in out.columns]].sort_values(
        "datetime").reset_index(drop=True)


class DataProvider(ABC):
    """数据层抽象。上层（引擎、策略）只依赖此接口，不知道数据从哪来。

    切换数据源只需实现子类：
      TdxProvider   — 通达信本地 .day 文件
      QmtProvider   — QMT API
      MootdxProvider — mootdx 网络接口
    """

    @abstractmethod
    def get_kline(self, code: str, max_bars: int = 800) -> Optional[pd.DataFrame]:
        """获取单只股票的日线数据。

        返回 DataFrame，至少包含列：date, open, high, low, close, volume
        date 列为 YYYYMMDD 字符串格式。
        """
        ...

    @abstractmethod
    def get_stock_list(self, prefixes: list = None) -> list:
        """获取股票列表。

        返回 [(code, filepath), ...]，每个元素为股票代码和对应的数据路径。
        """
        ...

    @abstractmethod
    def get_stock_name_map(self) -> dict:
        """获取股票代码→名称映射。"""
        ...

    @abstractmethod
    def get_latest_date(self) -> str:
        """获取本地数据最新日期，YYYYMMDD 格式。"""
        ...

    def __reduce__(self):
        """子进程按「同构造参数重建」传实例，而不是搬运内部状态。

        L1 预筛把 provider 作为 ProcessPoolExecutor 的 initargs 交给子进程，所以
        实例必须能被 pickle；进程内的 socket / 线程锁 / 缓存本来就不该跨进程传：
        MootdxProvider 构造即建 threading.Lock，PyTdxProvider 连过行情服务器后
        会持 TrafficStatSocket，两者都会让 pickle 直接 TypeError，旧行为是整轮
        退化成线程池。没有数据目录参数的 provider（测试替身等）回落到默认 pickle。
        """
        path = getattr(self, "_tdx_path", None)
        if path is None:
            return super().__reduce__()
        return (type(self), (path,))

    def get_realtime_quotes(self, codes: list, force: bool = False) -> dict:
        """获取实时行情（可选，盘中模式使用）。

        返回 {code: {price, volume, ...}, ...}
        默认返回空，子类按需实现。
        """
        return {}

    def supports_realtime(self) -> bool:
        """是否具备实时行情能力（静态能力，与网络是否可用无关）。"""
        return False

    def cover_codes(self, codes, target_date: str, **kwargs) -> dict:
        """按代码子集校验本地日线覆盖（代理本地 TdxProvider）。

        联网引擎（Mootdx/PyTdx）的本地数据由内部 TdxProvider 承载，
        这里统一代理，调用方（调度/UI）不必判断数据源类型。返回结构见
        TdxProvider.cover_codes；无本地数据时返回 ok=False 且 not_ready 全量。
        """
        local = getattr(self, "_local", None)
        fn = getattr(local, "cover_codes", None)
        if callable(fn):
            return fn(codes, target_date, **kwargs)
        codes = list(codes or [])
        return {"ok": False, "target": str(target_date or ""), "total": len(codes),
                "covered": 0, "coverage": 0.0, "no_file": [], "missing": codes,
                "gap": [], "gap_detail": {}, "factor_missing": [],
                "not_ready": codes, "covered_codes": [],
                "reason": "unsupported"}

    def get_minute_kline(self, code: str, period: int = 1, count: int = 240,
                         date_str: str = "") -> Optional[pd.DataFrame]:
        """获取实时/网络分钟 K 线（可选，盘中分时/分钟页用）。

        返回 DataFrame 至少包含 datetime/open/high/low/close。
        默认返回 None，子类按需实现。
        """
        return None

    def factor_download_failures(self) -> int:
        """因子下载失败/冷却、按不复权参与选股的股票累计数（无则 0）。"""
        return 0

    # ── 股票名称表（ST/摘帽判定依据）─────────────────────────────────────
    NAME_REFRESH_COOLDOWN_S = 600.0  # 在线名称拉取失败后的重试冷却（秒）
    NAME_MEMORY_TTL_S = 3600.0     # 无本地缓存时，内存名称结果复用时长（秒）

    def supports_name_online(self) -> bool:
        """是否支持联网刷新名称表（TDX 纯本地引擎返回 False）。"""
        return False

    def fetch_online_name_map(self) -> dict:
        """在线拉取最新 代码→名称 映射（联网引擎覆盖实现）。

        失败/不支持返回 {}。上层再用 name_map_complete 校验沪深覆盖，
        避免「只拉到深市」这类半张表被当成成功写盘。
        """
        return {}

    def refresh_stock_names(self, force: bool = False) -> dict:
        """尽量把股票名称表更新到最新（联网引擎在线拉取并写回本地缓存）。

        返回 {"ok", "count", "reason", "stale", "days_behind"}：
          ok=True + reason=up_to_date/online：名称已最新或本次已更新；
          ok=False + reason=offline：数据源不联网（纯本地 TDX）；
          ok=False + reason=online_unavailable：联网拉取失败（断网/服务器不可达）；
          ok=False + reason=cooldown：处于失败后冷却期，本次跳过。

        在线结果须覆盖沪深四类 A 股前缀（见 name_map_complete）才写回本地缓存，
        否则按失败处理并在结果里带 incomplete=True。
        """
        with self._name_lock():
            if not self.supports_name_online():
                stale, days = self._offline_name_state()
                return {"ok": False, "count": 0, "reason": "offline",
                        "stale": stale, "days_behind": days,
                        "count_local": self._local_name_count()}
            if not force:
                # 本地名称表已是最新 → 无需联网
                local = getattr(self, "_local", None)
                if local is not None and hasattr(local, "name_source_stale"):
                    try:
                        if not local.name_source_stale():
                            nm = local.get_stock_name_map()
                            return {"ok": True, "count": len(nm), "reason": "up_to_date",
                                    "stale": False, "days_behind": 0}
                    except Exception:
                        pass
                # 无本地路径时用内存结果承载一段时间，避免每次扫描都重拉
                cached = getattr(self, "_name_map", None)
                ok_ts = getattr(self, "_name_ok_ts", 0.0)
                if cached and time.time() - ok_ts < self.NAME_MEMORY_TTL_S:
                    return {"ok": True, "count": len(cached), "reason": "up_to_date",
                            "stale": False, "days_behind": 0}
                # 失败后冷却：避免断网时每次扫描都重试连接
                fail_ts = getattr(self, "_name_fail_ts", 0.0)
                if fail_ts and time.time() - fail_ts < self.NAME_REFRESH_COOLDOWN_S:
                    return {"ok": False, "count": 0, "reason": "cooldown",
                            "stale": True, "days_behind": None}
            nm = self.fetch_online_name_map()
            if nm and name_map_complete(nm):
                self._name_map = nm
                self._name_ok_ts = time.time()
                self._name_fail_ts = 0.0
                local = getattr(self, "_local", None)
                if local is not None and hasattr(local, "save_stock_name_map"):
                    try:
                        local.save_stock_name_map(nm)
                    except Exception:
                        pass
                return {"ok": True, "count": len(nm), "reason": "online",
                        "stale": False, "days_behind": 0}
            incomplete = bool(nm)
            self._name_fail_ts = time.time()
            stale, days = self._offline_name_state()
            return {"ok": False, "count": 0, "reason": "online_unavailable",
                    "incomplete": incomplete, "stale": stale, "days_behind": days}

    def _local_name_count(self) -> int:
        """本地名称表条数（0 表示本机连一个名称源都没有）。"""
        try:
            return len(self.get_stock_name_map() or {})
        except Exception:
            return 0

    def rescue_name_map_online(self) -> dict:
        """纯本地引擎的名称表冷启动救援（只允许后台线程调用）。

        「所选引擎不支持联网名称」（纯本地 TDX）时，本地名称表往往一个名字都没有
        （既无 stock_info_cache.csv，也无本机通达信 tnf），此时用 pytdx 只拉一次
        全量名单写回本地 csv，之后照常走本地读路径，用户无需手动切换引擎。

        写盘口径与联网引擎完全一致（同样要求覆盖沪深四类前缀），失败进入
        NAME_REFRESH_COOLDOWN_S 冷却，避免断网时每次扫描都重试联网。
        返回 {code: name}；不可用/失败返回 {}。
        """
        with self._name_lock():
            # 纯本地引擎自身即落盘方；联网引擎则以 _local 为落盘方
            local = self if hasattr(self, "save_stock_name_map") else getattr(self, "_local", None)
            if local is None or not hasattr(local, "save_stock_name_map"):
                return {}
            # 刚补过就用内存结果（与联网引擎的 NAME_MEMORY_TTL_S 同口径），
            # 避免本地行情滞后于日历时每次扫描都重拉一遍名单
            mem = getattr(self, "_name_map", None)
            if mem and time.time() - getattr(self, "_name_ok_ts", 0.0) < self.NAME_MEMORY_TTL_S:
                return mem
            fail_ts = getattr(local, "_name_rescue_fail_ts", 0.0)
            if fail_ts and time.time() - fail_ts < self.NAME_REFRESH_COOLDOWN_S:
                return {}
            try:
                from .pytdx_provider import PyTdxProvider  # 懒导入：避免模块级循环依赖
                nm = PyTdxProvider("").fetch_online_name_map() or {}
            except Exception:
                nm = {}
            if not nm or not name_map_complete(nm):
                local._name_rescue_fail_ts = time.time()
                return {}
            try:
                local.save_stock_name_map(nm)
            except Exception:
                local._name_rescue_fail_ts = time.time()
                return {}
            local._name_rescue_fail_ts = 0.0
            self._name_map = nm
            self._name_ok_ts = time.time()
            return nm

    def _name_lock(self) -> threading.Lock:
        """名称表刷新/写盘的实例级锁（调度器与手动扫描可能并发调用）。"""
        lock = getattr(self, "_name_refresh_lock_obj", None)
        if lock is None:
            lock = threading.Lock()
            self._name_refresh_lock_obj = lock
        return lock

    def _offline_name_state(self):
        """离线引擎的名称滞后信息 (stale, days_behind)。"""
        stale, days = False, None
        if hasattr(self, "name_source_stale"):
            try:
                latest = ""
                if hasattr(self, "get_latest_date"):
                    latest = str(self.get_latest_date() or "")
                stale = bool(self.name_source_stale(latest))
                if stale and latest and len(latest) == 8:
                    st = (self.name_source_status()
                          if hasattr(self, "name_source_status") else {})
                    content = (st or {}).get("content_date") or ""
                    if content:
                        from datetime import datetime as _dt
                        try:
                            days = max(0, (_dt.strptime(latest, "%Y%m%d").date()
                                           - _dt.strptime(str(content), "%Y%m%d").date()).days)
                        except Exception:
                            days = None
            except Exception:
                stale = False
        return stale, days

    RT_COOLDOWN_S = 60  # 实时行情失败后的冷却窗口（秒）：网络失效快速失败

    def _rt_cooldown_active(self) -> bool:
        """实时行情是否处于失败冷却期（避免批量超时反复重连）。"""
        return time.time() < getattr(self, "_rt_bad_until", 0.0)

    def _mark_rt_failed(self):
        """标记实时行情失败，进入冷却窗口；冷却结束后自动重试。"""
        self._rt_bad_until = time.time() + self.RT_COOLDOWN_S

    def last_realtime_meta(self) -> dict:
        """最近一次实时行情拉取附带的快照元信息（快照时间/来源服务器），无则空 dict。"""
        return dict(getattr(self, "_last_rt_meta", None) or {})

    def last_realtime_report(self) -> dict:
        """最近一次实时行情拉取的尝试轨迹（多源兜底链写入），无则空 dict。

        结构：{ok, source, rows, requested, meta, attempts[{source,status}]}；
        调度/UI 用它说明「行情为什么不可用」，不要自己猜。
        """
        return dict(getattr(self, "_last_rt_report", None) or {})
