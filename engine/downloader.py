# -*- coding: utf-8 -*-
"""
统一下载引擎 — 纯 Python，零 Qt 依赖。

DataDialog / 调度器 / 命令行脚本共用此引擎。

架构:
    DownloadEngine
    ├─ scan_local()        扫描本地 .day 文件状态
    ├─ download_full()     全量下载
    ├─ download_incremental() 增量下载
    └─ validate()          下载后校验

    数据源 fallback 链: mootdx -> pytdx -> tdxrs(预留)

使用方式:
    eng = DownloadEngine(data_dir, on_log=print, on_progress=lambda c,t: None)
    eng.download_full("20240101", "20260726")
"""
import os
import re
import struct
import json
import time
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional, List, Tuple

import pandas as pd

from engine.conn_manager import (IP_CONNECT_TIMEOUT_S, CONNECT_BUDGET_S,
                               FETCH_BUDGET_S, build_connect_plan,
                               run_bounded)
from data.atomic_io import atomic_write_bytes, safe_write_bytes
from engine.download_adaptive import (
    build_profile, DownloadConcurrencyController, is_timeout_exception)
from engine.universe import coverage_snapshot, merge_pairs
from engine.daily_history import (missing_ranges, day_file_stats,
                                  MIN_DAILY_BARS, HISTORY_FLOOR_DATE)

# ══════════════════════════════════════════════════
# 全局下载单飞门（跨所有 DownloadEngine 实例互斥写盘）
# ══════════════════════════════════════════════════
_dl_lock = threading.Lock()
_dl_active = False
_dl_kind = ""   # 当前下载会话类型："minute"=分钟线，其余=日线/维护等
_dl_cond = threading.Condition(_dl_lock)
_dl_waiters = []  # 当前下载会话结束后的回调（去重）


def try_acquire_download(kind: str = "download") -> bool:
    """尝试获取全局下载会话。非阻塞：已有会话在跑则返回 False。

    kind 只用于让「本月扫描」区分：分钟线下载不读写日线，可不阻塞月扫描；
    日线下载/维护(默认 download)仍会阻塞月扫描，避免用半份日线扫出空档归档。
    """
    global _dl_active, _dl_kind
    with _dl_lock:
        if _dl_active:
            return False
        _dl_active = True
        _dl_kind = str(kind or "download")
        return True


def release_download() -> None:
    """结束当前下载会话，唤醒等待者并触发挂起回调。"""
    global _dl_active, _dl_kind
    waiters = []
    with _dl_lock:
        if not _dl_active:
            return
        _dl_active = False
        _dl_kind = ""
        waiters = list(_dl_waiters)
        _dl_waiters.clear()
        _dl_cond.notify_all()
    for cb in waiters:
        try:
            cb()
        except Exception:
            pass


def is_download_active() -> bool:
    """是否有下载会话正在运行。"""
    with _dl_lock:
        return _dl_active


def get_active_download_kind() -> str:
    """当前下载会话类型；无线程持锁时返回空串。"""
    with _dl_lock:
        return _dl_kind if _dl_active else ""


def wait_download_idle(timeout: float = 0.0) -> bool:
    """等待当前下载会话结束（timeout<=0 无限等待）。返回结束时是否已空闲。"""
    with _dl_lock:
        if not _dl_active:
            return True
        if timeout <= 0:
            _dl_cond.wait()
        else:
            _dl_cond.wait(timeout)
        return not _dl_active


def register_download_finished(cb) -> None:
    """下载空闲则立即回调；进行中则挂到会话结束后触发（按 (func, self) 去重）。"""
    with _dl_lock:
        if _dl_active:
            key = (getattr(cb, "__func__", cb), getattr(cb, "__self__", None))
            for w in _dl_waiters:
                if (getattr(w, "__func__", w), getattr(w, "__self__", None)) == key:
                    return
            _dl_waiters.append(cb)
            return
    cb()


# ── .day 二进制格式 (通达信日线) ──
_DAY_STRUCT = struct.Struct("IIIIIfII")  # 32 bytes: date,o,h,l,c,amount,vol,reserved
_DAY_PAGE_SIZE = 800  # 单次日线请求根数上限（通达信协议限制）

# ── 内置 TDX 服务器 IP ──
_BUILTIN_IPS: List[Tuple[str, int]] = [
    ("180.153.18.170", 7709),
    ("180.153.18.172", 80),
    ("115.238.56.198", 7709),
    ("218.75.126.9", 7709),
    ("60.191.117.167", 7709),
    ("60.12.136.250", 7709),
    ("115.238.90.165", 7709),
]

# ── A 股代码前缀 ──
_A_SHARE_PREFIXES = ("60", "00", "30", "68")

# ── 随维护一起补全的「额外指数」日线 ─────────────────────────────────────────
# 上证指数（sh000001）由 download_index() 单独补；这里登记其余需要长期维护的指数：
#   sh000300 沪深300、sh000852 中证1000 —— 贪恐指数 V2 的 RiskAppetite 因子（三期）用。
# 这些文件在 _list_local_stocks / 审查口径里已被「sh + 000/999 前缀」判为指数并排除，
# 不会被当成 A 股统计（见本文件三处「排除指数文件」注释）。
# 【特殊备注：贪恐V2 三期新增，可整体回滚】删掉本常量与 download_extra_indices()
# 以及 4 处调用点，即恢复"只维护上证指数"的旧行为。
EXTRA_INDEX_SYMBOLS: List[Tuple[str, str]] = (
    ("sh", "000300"), ("sh", "000852"), ("sz", "399001"), ("sz", "399006"))


# ═══════════════════════════════════════════════
# IP 自动发现
# ═══════════════════════════════════════════════

def scan_tdx_ips() -> List[Tuple[str, int]]:
    """扫描本地通达信安装目录和注册表，提取可用 IP。"""
    ips: List[Tuple[str, int]] = []
    paths_to_check = [
        r"C:\new_tdx", r"C:\zd_tdx", r"C:\Program Files\TDX",
        r"D:\new_tdx", r"D:\zd_tdx",
    ]
    # 注册表
    try:
        import winreg
        for root in [winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER]:
            for sub in [
                r"SOFTWARE\TDX",
                r"SOFTWARE\WOW6432Node\TDX",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\hexin.exe",
            ]:
                try:
                    key = winreg.OpenKey(root, sub)
                    val, _ = winreg.QueryValueEx(key, "")
                    if val:
                        d = os.path.dirname(val)
                        if os.path.isdir(d):
                            paths_to_check.append(d)
                    winreg.CloseKey(key)
                except Exception:
                    pass
    except ImportError:
        pass

    for base in paths_to_check:
        cfg_path = os.path.join(base, "connect.cfg")
        if not os.path.isfile(cfg_path):
            continue
        try:
            with open(cfg_path, "rb") as f:
                data = f.read()
            pos = 0
            while pos < len(data):
                end = data.find(b"\x00", pos)
                if end < 0 or end - pos > 50:
                    break
                ip_str = data[pos:end].decode("gbk", errors="ignore").strip()
                pos = end + 1
                if pos + 2 > len(data):
                    break
                port = struct.unpack("<H", data[pos:pos + 2])[0]
                pos += 2
                ip_str = ip_str.split("\x00")[0].strip()
                if (
                    ip_str
                    and re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", ip_str)
                    and 1 <= port <= 65535
                ):
                    ips.append((ip_str, port))
        except Exception:
            continue
    return ips


def _resolve_ips() -> List[Tuple[str, int]]:
    """获取 TDX 服务器 IP 列表（自动扫描池 → 本地 connect.cfg → 内置兜底，去重）。"""
    candidates: List[Tuple[str, int]] = []
    try:
        from engine.tdx_server_pool import get_pool
        pool = get_pool()
        if hasattr(pool, "ensure_ready"):
            pool.ensure_ready()
        try:
            candidates = pool.get_candidates(preferred_first=True)
        except TypeError:
            candidates = pool.get_candidates()
    except Exception:
        candidates = []
    for extra in (scan_tdx_ips(), _BUILTIN_IPS):
        for ip, port in extra:
            if (ip, port) not in candidates:
                candidates.append((ip, port))
    return candidates


# ═══════════════════════════════════════════════
# 数据源抽象基类
# ═══════════════════════════════════════════════

class DataSource(ABC):
    """数据源抽象基类。子类只需实现 connect / get_stock_list / fetch_bars。"""

    name: str = "base"

    def __init__(self, ips: Optional[List[Tuple[str, int]]] = None):
        self._ips = ips or _resolve_ips()
        self._connected = False
        self._connection_dirty = False
        self._server: Optional[Tuple[str, int]] = None

    @property
    def server(self) -> Optional[Tuple[str, int]]:
        """当前连接成功的服务器 (ip, port)；未连接时 None。"""
        return self._server

    @abstractmethod
    def connect(self) -> bool:
        """尝试连接数据源，返回是否成功。"""
        ...

    @abstractmethod
    def get_stock_list(self) -> pd.DataFrame:
        """获取全市场 A 股列表。返回 DataFrame，columns: [code, name]。"""
        ...

    @abstractmethod
    def fetch_bars(self, code: str, market: str, count: int,
                   start: int = 0) -> Optional[pd.DataFrame]:
        """获取单只股票日 K 线。
        start: 从最新一根往前跳过的根数（0=最新），用于向历史分页。
        返回 DataFrame: [date, open, high, low, close, amount, volume]
        失败返回 None。
        """
        ...

    def disconnect(self):
        """断开连接（可选覆盖）。"""
        pass

    def fetch_index_bars(self, code: str, market: str, count: int) -> Optional[pd.DataFrame]:
        """获取指数日线（可选实现）。失败返回 None。"""
        return None

    def fetch_bars_with_retry(
        self, code: str, market: str, count: int, retries: int = 3
    ) -> Optional[pd.DataFrame]:
        """带重试 + 单次拉取预算的 fetch_bars（超时返回 None）。"""
        if getattr(self, "_connection_dirty", False):
            return None
        for i in range(retries):
            try:
                done, df = run_bounded(self.fetch_bars, FETCH_BUDGET_S,
                                       args=(code, market, count))
                if not done:
                    self._connection_dirty = True
                    break
                if done and df is not None and len(df) > 0:
                    return df
            except Exception as e:
                import traceback
                print(f'[Download] fetch_bars fallback failed for {code}: {e}')
                traceback.print_exc()
            if i < retries - 1:
                time.sleep(1)
        return None


    def fetch_bars_paged(
        self, code: str, market: str, count: int,
        start_offset: int = 0, retries: int = 3,
    ) -> Tuple[Optional[pd.DataFrame], bool]:
        """按 start 偏移分页拉取日 K 线，升序合并并按日期去重。

        返回 (df, exhausted)：exhausted=True 表示已到源端尽头（某页不足一页）。
        """
        if getattr(self, "_connection_dirty", False):
            return None, False
        frames = []
        got = 0
        exhausted = False
        while got < count:
            page = min(count - got, _DAY_PAGE_SIZE)
            df = None
            for i in range(retries):
                try:
                    done, df = run_bounded(
                        self.fetch_bars, FETCH_BUDGET_S,
                        args=(code, market, page, start_offset + got))
                    if not done:
                        self._connection_dirty = True
                        break
                    if done and df is not None and len(df) > 0:
                        break
                except Exception:
                    df = None
                if i < retries - 1:
                    time.sleep(0.5)
            if getattr(self, "_connection_dirty", False):
                return None, False
            if df is None or len(df) == 0:
                exhausted = True
                break
            frames.append(df)
            got += len(df)
            if len(df) < page:
                exhausted = True
                break
        if not frames:
            return None, exhausted
        merged = pd.concat(frames, ignore_index=True)
        if "date" in merged.columns:
            merged["date"] = merged["date"].astype(str)
            merged = merged.drop_duplicates(subset=["date"], keep="last")
            merged = merged.sort_values("date").reset_index(drop=True)
        return merged, exhausted


    def fetch_minute_bars(self, code: str, market: str, category: int, count: int, start: int = 0) -> Optional[pd.DataFrame]:
        """单页分钟K线。category: 8=1分,1=15分；start=最新往前偏移。失败返回 None。"""
        return None

    def fetch_minute_bars_paged(self, code: str, market: str, category: int, count: int, retries: int = 3) -> Optional[pd.DataFrame]:
        """分页拉取并按时间升序合并的分钟 K 线。"""
        if getattr(self, "_connection_dirty", False):
            return None
        frames = []
        got = 0
        while got < count:
            df = None
            for i in range(retries):
                try:
                    done, df = run_bounded(
                        self.fetch_minute_bars, FETCH_BUDGET_S,
                        args=(code, market, category, min(count - got, 800), got))
                    if not done:
                        self._connection_dirty = True
                        break
                    if done and df is not None and len(df) > 0:
                        break
                except Exception:
                    df = None
                if i < retries - 1:
                    time.sleep(0.5)
            if getattr(self, "_connection_dirty", False):
                break
            if df is None or len(df) == 0:
                break
            frames.append(df)
            got += len(df)
        if getattr(self, "_connection_dirty", False):
            return None
        if not frames:
            return None
        merged = pd.concat(frames, ignore_index=True)
        if "datetime" in merged.columns:
            merged["datetime"] = pd.to_datetime(merged["datetime"])
            merged = merged.sort_values("datetime").reset_index(drop=True)
        return merged


# ═══════════════════════════════════════════════
# mootdx 数据源
# ═══════════════════════════════════════════════

class _MootdxProbe:
    """mootdx 连接探测（独立临时对象）：遍历 IP 建连 + 验证，供预算线程使用。

    超时后整个对象被丢弃，线程迟到写入不影响数据源主对象（G5）。
    """

    def __init__(self, ips):
        self._ips = list(ips)
        self._client = None
        self._server = None

    def connect(self) -> bool:
        import os as _os
        _os.environ.setdefault('TQDM_DISABLE', '1')
        from mootdx.quotes import Quotes
        from engine.conn_manager import log_connect_event
        for ip, port in self._ips:
            t0 = time.time()
            try:
                client = Quotes.factory(
                    market="std",
                    multithread=False,
                    heartbeat=False,
                    timeout=5,
                    server=ip,
                    port=port,
                )
                # 快速验证：取一只股票的日线
                test = client.bars(symbol='sh600000', frequency=9, start=0, offset=1)
                if test is not None and hasattr(test, '__len__') and len(test) > 0:
                    self._client = client
                    self._server = (ip, port)
                    log_connect_event("mootdx", ip, port, True, time.time() - t0)
                    return True
                log_connect_event("mootdx", ip, port, False, time.time() - t0,
                                  "\u9a8c\u8bc1\u65e0\u6570\u636e")
            except Exception as e:
                log_connect_event("mootdx", ip, port, False, time.time() - t0,
                                  "\u5f02\u5e38: %s" % e)
                continue
        return False


class MootdxSource(DataSource):
    """mootdx 数据源。支持多 IP 自动切换。"""

    name = "mootdx"

    def connect(self) -> bool:
        try:
            from mootdx.quotes import Quotes
        except ImportError:
            return False
        # 整体预算内尝试：在独立临时对象上执行，超时即弃，
        # 避免超时线程迟到写回 self._connected/_client（G5）
        probe = _MootdxProbe(self._ips)
        done, ok = run_bounded(probe.connect, CONNECT_BUDGET_S["mootdx"])
        if not done or not ok:
            return False
        self._client = probe._client
        self._connected = True
        self._server = probe._server
        return True

    def get_stock_list(self) -> pd.DataFrame:
        if not self._connected:
            raise RuntimeError("mootdx not connected")
        try:
            df = self._client.stock_all()
        except Exception:
            return pd.DataFrame()
        if df is not None and len(df) > 0:
            if "code" in df.columns:
                df["code"] = df["code"].astype(str).str.zfill(6)
        return df if df is not None else pd.DataFrame()

    def fetch_index_bars(self, code: str, market: str, count: int) -> Optional[pd.DataFrame]:
        """mootdx 指数日线：symbol 如 sh000001。"""
        if not self._connected:
            return None
        try:
            symbol = market + code
            data = self._client.bars(symbol=symbol, frequency=9, start=0, offset=min(count + 30, 800))
            if data is None or len(data) == 0:
                return None
            df = pd.DataFrame(data) if not isinstance(data, pd.DataFrame) else data
            return _normalize_bars_df(df)
        except Exception:
            return None

    def fetch_bars(self, code: str, market: str, count: int,
                   start: int = 0) -> Optional[pd.DataFrame]:
        if not self._connected:
            return None
        try:
            symbol = market + code
            data = self._client.bars(symbol=symbol, frequency=9, start=start, offset=min(count + 30, 800))
            if data is None or len(data) == 0:
                return None
            df = pd.DataFrame(data) if not isinstance(data, pd.DataFrame) else data
            return _normalize_bars_df(df)
        except Exception:
            return None

    def fetch_minute_bars(self, code: str, market: str, category: int, count: int, start: int = 0) -> Optional[pd.DataFrame]:
        if not self._connected:
            return None
        try:
            symbol = market + code
            data = self._client.bars(symbol=symbol, frequency=category,
                                     start=start, offset=min(count, 800))
            if data is None or len(data) == 0:
                return None
            df = pd.DataFrame(data) if not isinstance(data, pd.DataFrame) else data
            return _normalize_minute_bars_df(df)
        except Exception:
            return None

    def disconnect(self):
        self._connected = False
        self._client = None


# ═══════════════════════════════════════════════
# pytdx 数据源
# ═══════════════════════════════════════════════

class _PyTdxProbe:
    """pytdx 连接探测（独立临时对象）：遍历 IP 建连 + 验证，供预算线程使用。

    超时后整个对象被丢弃，线程迟到写入不影响数据源主对象（G5）。
    """

    def __init__(self, ips):
        self._ips = list(ips)
        self._api = None
        self._server = None

    def connect(self) -> bool:
        from pytdx.hq import TdxHq_API
        from engine.conn_manager import IP_CONNECT_TIMEOUT_S, log_connect_event
        for ip, port in self._ips:
            t0 = time.time()
            try:
                api = TdxHq_API()
                if api.connect(ip, port, time_out=IP_CONNECT_TIMEOUT_S):
                    # 快速验证：取一只股票的日线
                    test = api.get_security_bars(9, 1, '600000', 0, 1)
                    if test is not None and len(test) > 0:
                        self._api = api
                        self._server = (ip, port)
                        log_connect_event("pytdx", ip, port, True, time.time() - t0)
                        return True
                    api.disconnect()
                    log_connect_event("pytdx", ip, port, False, time.time() - t0,
                                      "\u9a8c\u8bc1\u65e0\u6570\u636e")
                else:
                    log_connect_event("pytdx", ip, port, False, time.time() - t0,
                                      "\u8fde\u63a5\u5931\u8d25")
            except Exception as e:
                log_connect_event("pytdx", ip, port, False, time.time() - t0,
                                  "\u5f02\u5e38: %s" % e)
                continue
        return False


class PyTdxSource(DataSource):
    """pytdx 数据源。直连 TDX 服务器。"""

    name = "pytdx"

    def connect(self) -> bool:
        try:
            from pytdx.hq import TdxHq_API
        except ImportError:
            return False
        # 整体预算内尝试：在独立临时对象上执行，超时即弃，
        # 避免超时线程迟到写回 self._connected/_server（G5）
        probe = _PyTdxProbe(self._ips)
        done, ok = run_bounded(probe.connect, CONNECT_BUDGET_S["pytdx"])
        if not done or not ok:
            return False
        self._api = probe._api
        self._connected = True
        self._server = probe._server
        return True

    def get_stock_list(self) -> pd.DataFrame:
        if not self._connected:
            raise RuntimeError("pytdx not connected")
        from data.name_fetch import fetch_full_security_list
        mapping = fetch_full_security_list(self._api)
        if not mapping:
            return pd.DataFrame(columns=["code", "name"])
        result = pd.DataFrame(
            [(code, name) for code, name in mapping.items()],
            columns=["code", "name"],
        )
        return result.sort_values("code").reset_index(drop=True)

    def fetch_index_bars(self, code: str, market: str, count: int) -> Optional[pd.DataFrame]:
        """pytdx 指数日线：market=sh → TDX SH。"""
        if not self._connected:
            return None
        from pytdx.params import TDXParams
        mkt_id = TDXParams.MARKET_SH if market == "sh" else TDXParams.MARKET_SZ
        try:
            data = self._api.get_index_bars(9, mkt_id, code, 0, min(count + 100, 800))
            if not data:
                return None
            df = self._api.to_df(data)
            df = df.rename(columns={"vol": "volume"})
            return _normalize_bars_df(df)
        except Exception:
            return None

    def fetch_bars(self, code: str, market: str, count: int,
                   start: int = 0) -> Optional[pd.DataFrame]:
        if not self._connected:
            return None
        from pytdx.params import TDXParams
        mkt_id = TDXParams.MARKET_SH if market == "sh" else TDXParams.MARKET_SZ
        try:
            data = self._api.get_security_bars(9, mkt_id, code, start, min(count + 100, 800))
            if not data:
                return None
            df = self._api.to_df(data)
            df = df.rename(columns={"vol": "volume"})
            return _normalize_bars_df(df)
        except Exception:
            return None

    def fetch_minute_bars(self, code: str, market: str, category: int, count: int, start: int = 0) -> Optional[pd.DataFrame]:
        if not self._connected:
            return None
        from pytdx.params import TDXParams
        mkt_id = TDXParams.MARKET_SH if market == "sh" else TDXParams.MARKET_SZ
        try:
            data = self._api.get_security_bars(category, mkt_id, code, start, min(count, 800))
            if not data:
                return None
            df = self._api.to_df(data).rename(columns={"vol": "volume"})
            return _normalize_minute_bars_df(df)
        except Exception:
            return None

    def disconnect(self):
        self._connected = False
        if hasattr(self, "_api") and self._api:
            try:
                self._api.disconnect()
            except Exception:
                pass
            self._api = None


# ═══════════════════════════════════════════════
# eltdx 数据源（MAC 协议通道，替代已失效的 pytdx K 线）
# ═══════════════════════════════════════════════

class EltdxSource(DataSource):
    """eltdx 数据源：走客户端 MAC 协议通道，规避标准通道 K 线屏蔽。

    依赖 eltdx 包；未安装时 connect 直接返回 False，回退到其它源。
    """

    name = "eltdx"

    def __init__(self, ips: Optional[List[Tuple[str, int]]] = None):
        super().__init__(ips)
        self._client = None
        self._hosts = [f"{ip}:{port}" for ip, port in self._ips]

    def connect(self) -> bool:
        try:
            from eltdx import TdxClient
        except ImportError:
            return False
        try:
            client = TdxClient.from_hosts(self._hosts, timeout=6, probe_hosts=True)
            series = client.bars.get("sh600000", period="day", count=1)
            if series is None or not getattr(series, "bars", None):
                try:
                    client.close()
                except Exception:
                    pass
                return False
            self._client = client
            self._connected = True
            host = getattr(client, "host", None) or self._hosts[0].split(":")[0]
            self._server = (str(host), 7709)
            return True
        except Exception:
            return False

    def get_stock_list(self) -> pd.DataFrame:
        if not self._connected:
            raise RuntimeError("eltdx not connected")
        rows = []
        for raw in (self._client.codes.all_a_shares() or []):
            s = str(raw).strip().lower()
            code = s[2:] if s[:2] in ("sh", "sz") else s
            if code.isdigit() and len(code) == 6:
                rows.append((code, code))
        if not rows:
            return pd.DataFrame(columns=["code", "name"])
        return pd.DataFrame(rows, columns=["code", "name"]).drop_duplicates("code").sort_values("code").reset_index(drop=True)

    def fetch_bars(self, code: str, market: str, count: int,
                   start: int = 0) -> Optional[pd.DataFrame]:
        if not self._connected:
            return None
        try:
            series = self._client.bars.get(
                f"{market}{code}", period="day", start=start, count=count)
        except Exception:
            return None
        if series is None:
            return None
        rows = []
        for b in getattr(series, "bars", None) or []:
            rows.append({
                "date": b.time.strftime("%Y%m%d"),
                "open": float(b.open), "high": float(b.high),
                "low": float(b.low), "close": float(b.close),
                "amount": float(getattr(b, "amount", 0.0) or 0.0),
                "volume": int(round(float(getattr(b, "volume_lots", 0.0) or 0.0))),
            })
        if not rows:
            return None
        return _normalize_bars_df(pd.DataFrame(rows))

    def fetch_index_bars(self, code: str, market: str, count: int) -> Optional[pd.DataFrame]:
        return self.fetch_bars(code, market, count)

    def fetch_minute_bars(self, code: str, market: str, category: int,
                          count: int, start: int = 0) -> Optional[pd.DataFrame]:
        """eltdx 分钟 K 线：category 8=1分 → 1m，1=15分 → 15m（与日线同一 MAC 通道）。"""
        if not self._connected:
            return None
        period = {8: "1m", 1: "15m"}.get(int(category))
        if period is None:
            return None
        try:
            series = self._client.bars.get(
                f"{market}{code}", period=period, start=start,
                count=min(int(count), 800))
        except Exception:
            return None
        if series is None:
            return None
        rows = []
        for b in getattr(series, "bars", None) or []:
            rows.append({
                "datetime": b.time,
                "open": float(b.open), "high": float(b.high),
                "low": float(b.low), "close": float(b.close),
                "amount": float(getattr(b, "amount", 0.0) or 0.0),
                "volume": int(round(float(getattr(b, "volume_lots", 0.0) or 0.0))),
            })
        if not rows:
            return None
        return _normalize_minute_bars_df(pd.DataFrame(rows))

    def disconnect(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._client = None
        self._connected = False


# ═══════════════════════════════════════════════
# tdxrs 数据源（预留槽位）
# ═══════════════════════════════════════════════

class TdxrsSource(DataSource):
    """tdxrs (Rust) 数据源 — 预留槽位。安装 tdxrs 后自动生效。"""

    name = "tdxrs"

    def connect(self) -> bool:
        try:
            import tdxrs  # noqa: F401
        except ImportError:
            return False
        # TODO: tdxrs 连接实现
        return False

    def get_stock_list(self) -> pd.DataFrame:
        return pd.DataFrame()

    def fetch_bars(self, code: str, market: str, count: int,
                   start: int = 0) -> Optional[pd.DataFrame]:
        return None


# ═══════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════

def _normalize_bars_df(df: pd.DataFrame) -> pd.DataFrame:
    """标准化 K 线 DataFrame 列名和 date 格式。"""
    # 日期列
    if "date" not in df.columns:
        if "datetime" in df.columns:
            df["date"] = pd.to_datetime(df["datetime"]).dt.strftime("%Y%m%d")
        elif "day" in df.columns:
            df["date"] = df["day"].astype(str)
        else:
            # 尝试从 index 提取
            try:
                df["date"] = pd.to_datetime(df.index).strftime("%Y%m%d")
            except Exception:
                return pd.DataFrame()
    else:
        df["date"] = df["date"].astype(str)

    # 列名映射
    renames = {}
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        if col not in df.columns:
            for alt in [col.capitalize(), col.upper()]:
                if alt in df.columns:
                    renames[alt] = col
                    break
    if renames:
        df = df.rename(columns=renames)

    if "amount" not in df.columns:
        df["amount"] = 0.0

    wanted = ["date", "open", "high", "low", "close", "amount", "volume"]
    return df[[c for c in wanted if c in df.columns]]


def _normalize_minute_bars_df(df: pd.DataFrame) -> pd.DataFrame:
    """标准化分钟 K 线 DataFrame（datetime 转 datetime64，补齐 date 列与列名）。"""
    if df is None or len(df) == 0:
        return df
    if "datetime" not in df.columns:
        return pd.DataFrame()
    dt = pd.to_datetime(df["datetime"])
    renames = {}
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        if col not in df.columns:
            for alt in [col.capitalize(), col.upper()]:
                if alt in df.columns:
                    renames[alt] = col
                    break
    if renames:
        df = df.rename(columns=renames)
    out = pd.DataFrame({
        "datetime": dt, "date": dt.dt.strftime("%Y%m%d"),
        "open": df["open"], "high": df["high"], "low": df["low"], "close": df["close"],
        "amount": df.get("amount", 0.0), "volume": df.get("volume", 0),
    })
    return out.sort_values("datetime").reset_index(drop=True)


def _is_a_share(code: str) -> bool:
    """判断是否为 A 股代码。"""
    return code.isdigit() and len(code) == 6 and code.startswith(_A_SHARE_PREFIXES)


def _market_sub(code: str) -> str:
    """根据代码返回市场子目录名 sh/sz。"""
    return "sh" if code.startswith(("60", "68")) else "sz"


def _day_path(data_dir: str, code: str) -> str:
    """返回 .day 文件完整路径。"""
    mkt = _market_sub(code)
    return os.path.join(data_dir, "vipdoc", mkt, "lday", mkt + code + ".day")


def _read_day_file(filepath: str) -> dict:
    """读取 .day 文件，返回 {date_str: 32_bytes_record}。"""
    records = {}
    if not os.path.exists(filepath):
        return records
    try:
        with open(filepath, "rb") as f:
            buf = f.read()
        for i in range(0, len(buf) - 31, 32):
            date_str = str(struct.unpack("<I", buf[i:i + 4])[0])
            records[date_str] = buf[i:i + 32]
    except Exception as e:
        import traceback
        print(f'[Download] TDX binary parse failed: {e}')
        traceback.print_exc()
    return records


def _read_day_first_date(filepath: str) -> str:
    """只读文件头 32 字节，返回最早日期（YYYYMMDD）；缺失/空/残块返回 ""。"""
    try:
        with open(filepath, "rb") as f:
            buf = f.read(32)
        if len(buf) < 32:
            return ""
        return str(_DAY_STRUCT.unpack(buf)[0])
    except Exception:
        return ""


def _read_day_last_date(filepath: str) -> str:
    """只读文件尾 32 字节，返回最新日期（YYYYMMDD）；缺失/空/残块返回 ""。"""
    try:
        with open(filepath, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            size -= size % 32  # 忽略尾部残块
            if size < 32:
                return ""
            f.seek(size - 32)
            buf = f.read(32)
        if len(buf) < 32:
            return ""
        return str(_DAY_STRUCT.unpack(buf)[0])
    except Exception:
        return ""


def _write_day_file(filepath: str, records: dict):
    """写入 .day 文件（按日期排序，原子替换防读取半截）。"""
    atomic_write_bytes(filepath, b"".join(records[d] for d in sorted(records.keys())))


def _row_to_record(row) -> bytes:
    """将 DataFrame 行转为 .day 32 字节记录。"""
    return _DAY_STRUCT.pack(
        int(str(row["date"])),
        int(float(row["open"]) * 100 + 0.5),
        int(float(row["high"]) * 100 + 0.5),
        int(float(row["low"]) * 100 + 0.5),
        int(float(row["close"]) * 100 + 0.5),
        float(row.get("amount", 0) or 0),
        int(float(row.get("volume", 0) or 0)),
        0,
    )


def _last_trade_date() -> str:
    """最近一个交易日（排除周末 + 节假日 + 盘前保护）。"""
    now = datetime.now()
    # 盘前保护：15:30 之前，当日日线可能未生成
    if now.hour < 15 or (now.hour == 15 and now.minute < 30):
        now -= timedelta(days=1)
    from domain.calendar import is_trade_day
    while not is_trade_day(now):
        now -= timedelta(days=1)
    return now.strftime("%Y%m%d")


# ── 区间补全保护 ──
_BACKFILL_MAX_PAGES = 40        # 单只股票最多翻页数（40 × 800 ≈ 152 年，不会无限翻页）
_UNIVERSE_SANITY_MIN = 3000      # 全市场 A 股常态 5000+；名单低于此只告警、不拦截
_LOCAL_QUEUE_SUSPECT_MAX = 4000  # 本地不足此数才向源端核对名单，避免健康库每次多一次请求
_COVERAGE_MIN_PCT = 80.0         # 本地覆盖低于此值视为疑似缺整个市场
_BACKFILL_MIN_DATE = "19910101"  # 起始日期下限（休市日表与指数日线覆盖起点）


def _coverage_snapshot(local_pairs, remote_pairs):
    """按当前模块阈值计算覆盖率，供测试 monkeypatch 阈值。"""
    return coverage_snapshot(local_pairs, remote_pairs,
                             sanity_min=_UNIVERSE_SANITY_MIN,
                             min_pct=_COVERAGE_MIN_PCT)


def _valid_date8(value: str) -> bool:
    """YYYYMMDD 合法性（含月/日有效性）。"""
    try:
        datetime.strptime(str(value or ""), "%Y%m%d")
        return True
    except ValueError:
        return False


def _trade_day_on_or_after(date_str: str) -> str:
    """date_str 当天或之后的第一个交易日。

    区间两端对齐交易日：起点落在周末/休市日时，用「首个交易日」判断缺口，
    否则每次补完都会因为首日 > 起点而被误判为仍缺历史，失去幂等性。
    """
    from domain.calendar import is_trade_day, next_trade_day
    d = datetime.strptime(date_str, "%Y%m%d")
    if is_trade_day(d):
        return date_str
    return next_trade_day(d).strftime("%Y%m%d")


def _trade_day_on_or_before(date_str: str) -> str:
    """date_str 当天或之前的最后一个交易日。"""
    from domain.calendar import is_trade_day, previous_trade_day
    d = datetime.strptime(date_str, "%Y%m%d")
    if is_trade_day(d):
        return date_str
    return previous_trade_day(d).strftime("%Y%m%d")


def _list_local_stocks(data_dir: str) -> List[Tuple[str, str]]:
    """枚举本地 vipdoc 下的 A 股 [(code, market), ...]（排除指数文件）。"""
    out: List[Tuple[str, str]] = []
    seen = set()
    for mkt in ("sh", "sz"):
        lday = os.path.join(data_dir, "vipdoc", mkt, "lday")
        if not os.path.isdir(lday):
            continue
        for fname in sorted(os.listdir(lday)):
            if not fname.endswith(".day"):
                continue
            if fname[:2] in ("sh", "sz"):
                fmkt, code = fname[:2], fname[2:8]
            else:
                fmkt, code = mkt, fname[:6]
            if not _is_a_share(code):
                continue
            # 排除指数文件（sh000001 上证指数 / sz399001 深证成指）
            is_index = (fmkt == "sh" and code.startswith(("000", "999"))) or \
                       (fmkt == "sz" and code.startswith(("399", "899")))
            if is_index:
                continue
            key = (code, fmkt)
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
    return out


# ═══════════════════════════════════════════════
# 统一下载引擎
# ═══════════════════════════════════════════════



# ── 线程本地数据源缓存（每个线程独立连接，避免 socket 竞争） ──
import threading as _threading

_thread_local = _threading.local()
_all_sources = []
_sources_lock = _threading.Lock()

# 连接失败后的冷却：IP 组全失败时快速跳过，避免逐线程反复等待超时
_CONNECT_COOLDOWN_S = 300.0


def _retry_failure_total(retry_result: dict) -> int:
    """Retry final failed count = still failed + unresolved skipped by early break."""
    return int(retry_result.get("still_failed", 0)) + int(retry_result.get("unresolved", 0))


def _thread_source_active() -> bool:
    """当前线程是否已有可用的数据源连接。"""
    return hasattr(_thread_local, "source") and _thread_local.source is not None


def _clear_thread_source():
    """断开并清空当前线程的数据源，下次调用会按最新 IP 候选重连。"""
    src = getattr(_thread_local, "source", None)
    if src is not None:
        try:
            src.disconnect()
        except Exception:
            pass
        _thread_local.source = None
        _thread_local.plan = None


def _get_thread_source(ips: list, source_order=None, plan=None):
    """获取当前线程的数据源连接（懒初始化，线程隔离，按 fallback 链尝试）。

    source_order 可指定尝试顺序（如主连接已命中 pytdx 时优先 pytdx）。
    plan 绑定连接计划：计划变化（换源/换端点）时自动重建线程连接（G2）。
    """
    cur = getattr(_thread_local, "source", None)
    cur_plan = getattr(_thread_local, "plan", None)
    if cur is not None and (plan is None or cur_plan is plan):
        return cur
    if cur is not None:
        _clear_thread_source()
    for src_cls in (source_order or [MootdxSource, PyTdxSource]):
        try:
            src = src_cls(ips=ips)
            if src.connect():
                _thread_local.source = src
                _thread_local.plan = plan
                with _sources_lock:
                    _all_sources.append(src)
                return src
        except Exception:
            continue
    return None

def _cleanup_thread_sources():
    """清理所有线程的数据源连接。"""
    with _sources_lock:
        sources = list(_all_sources)
        _all_sources.clear()
    for src in sources:
        try:
            src.disconnect()
        except Exception:
            pass

# ── 停牌检测辅助 ──

_SUSPENSION_FILE = "suspension_skip.json"
_SUSPENSION_RETRY_S = 3 * 86400  # 停牌豁免冷却：3 天后允许重试自愈


def _suspension_path(data_dir: str) -> str:
    return os.path.join(data_dir, _SUSPENSION_FILE)


def _load_suspension_list(data_dir: str) -> dict:
    sp = _suspension_path(data_dir)
    if os.path.exists(sp):
        try:
            with open(sp, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_suspension_list(data_dir: str, slist: dict):
    sp = _suspension_path(data_dir)
    with open(sp, "w", encoding="utf-8") as f:
        json.dump(slist, f, ensure_ascii=False, indent=2)


def _collect_gap_weekdays(dates: list) -> set:
    """收集日期列表中所有断档缺失的交易日"""
    missing = set()
    for i in range(len(dates) - 1):
        d1 = datetime.strptime(dates[i], "%Y%m%d")
        d2 = datetime.strptime(dates[i + 1], "%Y%m%d")
        if (d2 - d1).days > 1:
            d = d1 + timedelta(days=1)
            while d < d2:
                if d.weekday() < 5:
                    missing.add(d.strftime("%Y%m%d"))
                d += timedelta(days=1)
    return missing


def _suspend_excused(slist: dict, code: str, last: str, target: str) -> bool:
    """最后一条记录早于目标日、且其间缺的交易日都在停牌豁免冷却期内 → 视作停牌。

    这类股票（长期停牌/退市）源端本来就没有数据，每次维护都重试只是白跑：
    下载失败后会把缺失日期写进 suspension_skip.json（3 天后可重试），这里据它跳过。
    """
    if not last or not target or last >= target:
        return False
    missing = _collect_gap_weekdays([last, target])
    if not missing:
        return False
    cutoff = time.time() - _SUSPENSION_RETRY_S
    cs = (slist or {}).get(code) or {}
    return all(isinstance(cs.get(d), (int, float)) and cs.get(d) >= cutoff
               for d in missing)


def _has_recent_weekday_gap(existing: dict) -> bool:
    """检查已有数据的最近 15 条记录中是否有工作日断档（如 26->28 缺 27）。"""
    tail = sorted(existing.keys(), reverse=True)[:15]
    if len(tail) < 2:
        return False
    prev_dt = datetime.strptime(tail[0], "%Y%m%d")
    for ds in tail[1:]:
        curr_dt = datetime.strptime(ds, "%Y%m%d")
        gap_days = (prev_dt - curr_dt).days
        if gap_days > 1:
            d = curr_dt + timedelta(days=1)
            while d < prev_dt:
                if d.weekday() < 5:
                    return True
                d += timedelta(days=1)
        prev_dt = curr_dt
    return False

def source_order_for(data_source: str) -> list:
    """把设置里的数据源名转成下载 fallback 顺序；eltdx 始终优先。"""
    preferred = {"Eltdx": "eltdx", "Mootdx": "mootdx", "PyTdx": "pytdx",
                 "MiniQmt": "eltdx"}.get(str(data_source), "mootdx")
    order = ["eltdx", preferred]
    order += [n for n in ("mootdx", "pytdx", "tdxrs") if n not in order]
    return order


class DownloadEngine:
    """统一下载引擎。

    使用方式:
        eng = DownloadEngine(data_dir, on_log=print)
        eng.download_full("20240101", "20260726")
        eng.download_incremental()  # 自动检测日期范围
    """

    # 数据源 fallback 链（按顺序尝试）
    SOURCE_CLASSES = [EltdxSource, MootdxSource, PyTdxSource, TdxrsSource]

    def __init__(
        self,
        data_dir: str,
        on_log: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[int, int], None]] = None,
        num_workers: Optional[int] = None,
        source_order: Optional[List[str]] = None,
        perf_mode: Optional[str] = None,
    ):
        self.data_dir = data_dir
        self.on_log = on_log or (lambda m: None)
        self.on_progress = on_progress or (lambda c, t: None)
        self._worker_controller = DownloadConcurrencyController(
            build_profile("daily", perf_mode=perf_mode, explicit_workers=num_workers)
        )
        self.num_workers = self._worker_controller.current
        self._timeout_failures = 0
        self._stop = threading.Event()
        self._write_failures = 0  # 写盘失败计数（磁盘满/只读，供日志与结果上报）
        self._connect_failed_until = 0.0  # 连接失败冷却截止时间
        self._connect_lock = threading.Lock()
        self._plan = None  # 当前连接计划（主连接成功后构建）
        self._exhausted_probe = {}  # 本轮「已探到源端尽头」{code: 探测起点}，收尾统一备案

        # 解析数据源顺序
        if source_order:
            ordered = []
            for name in source_order:
                for cls in self.SOURCE_CLASSES:
                    if cls.name == name:
                        ordered.append(cls)
                        break
            self._source_classes = ordered if ordered else list(self.SOURCE_CLASSES)
        else:
            self._source_classes = list(self.SOURCE_CLASSES)

    def abort(self):
        """中止下载。"""
        self._stop.set()

    def halve_workers(self):
        """看门狗降级：并发减半（沿用健康闭环下限 4）。"""
        old = self.num_workers
        if self._worker_controller.halve():
            self.num_workers = self._worker_controller.current
            self._log(f"看门狗降级: workers {old} -> {self.num_workers}")
            return True
        return False

    def _observe_workers(self, label, attempted, failed, timeouts, write_errors):
        """批次结束后更新自适应并发，并输出一条精简日志。"""
        result = self._worker_controller.observe(
            attempted=attempted, failed=failed,
            timeouts=timeouts, write_errors=write_errors)
        old = result["old"]
        self.num_workers = self._worker_controller.current
        if result["changed"]:
            self._log(
                f"[自适应并发] {label} 成功/失败/超时/写错 "
                f"{attempted - failed}/{failed}/{timeouts}/{write_errors} "
                f"-> 并发 {old} -> {result['new']}")
        return result

    def _on_write_error(self, path: str, exc: Exception):
        """写盘失败：计数 + 清晰日志（磁盘满/只读），不静默按普通失败处理。"""
        self._write_failures += 1
        if self._write_failures <= 3:
            self._log(f"写入失败: {os.path.basename(path)} ({exc})，可能磁盘空间不足或目录只读")

    def _safe_write_day(self, filepath: str, records: dict, label: str = "") -> bool:
        """原子写 .day，失败计数并返回 False（调用方按该股下载失败处理）。"""
        return safe_write_bytes(
            filepath,
            b"".join(records[d] for d in sorted(records.keys())),
            on_error=self._on_write_error,
        )

    def _write_dl_manifest(self, section, mode, date, result, started=""):
        """把本次下载摘要写入 manifest（best-effort，写失败只记日志）。"""
        try:
            from engine.download_manifest import write_manifest
            write_manifest(self.data_dir, {
                "section": section,
                "date": date or "",
                "mode": mode,
                "success": result.get("success", 0),
                "failed": result.get("failed", 0),
                "skipped": result.get("skipped", 0),
                "write_errors": result.get("write_errors", 0),
                "ok_codes": result.get("ok_codes") or [],
                "started": started,
            })
        except Exception as e:
            self._log(f"下载记录写入失败: {e}")

    def _write_universe(self, source_name, coverage):
        """写 manifest 顶层 universe；失败只记日志，不影响下载结果。"""
        if not coverage:
            return
        try:
            from engine.download_manifest import write_universe
            write_universe(self.data_dir, coverage, source=source_name)
        except Exception as e:
            self._log(f"覆盖快照写入失败: {e}")

    def _log_coverage(self, coverage, queued=False):
        """一行输出覆盖率；严重不足时在同一条里标明是否已入队。"""
        if not coverage:
            return
        source_count = int(coverage.get("source_count", 0) or 0)
        if not coverage.get("source_complete", True):
            line = ("覆盖: 本地 %d / 源端 %d (%.1f%%)，源端名单可能不全"
                    % (int(coverage.get("local_count", 0) or 0), source_count,
                       float(coverage.get("coverage_pct", 0) or 0)))
            if float(coverage.get("coverage_pct", 0) or 0) < _COVERAGE_MIN_PCT:
                line += "，本地库疑似不全"
            self._log(line + "，暂不补市场")
            return
        line = ("覆盖: 本地 %d / 源端 %d (%.1f%%)"
                % (int(coverage.get("local_count", 0) or 0), source_count,
                   float(coverage.get("coverage_pct", 0) or 0)))
        missing = int(coverage.get("missing_count", 0) or 0)
        if missing:
            by_mkt = coverage.get("missing_by_market") or {}
            line += ("，缺 %d（沪 %d / 深 %d）"
                     % (missing, int(by_mkt.get("sh", 0) or 0),
                        int(by_mkt.get("sz", 0) or 0)))
        if coverage.get("severe"):
            tail = "已入队" if queued else "未入队"
            line += f" [本地库疑似不全，{tail}]"
        self._log(line)

    def _prepare_download_queue(self, src, stock_list, reconcile_universe=True):
        """构建下载队列：全量取源端；小本地库补缺失；健康库不额外请求。"""
        local_pairs = _list_local_stocks(self.data_dir)
        if stock_list is None:
            remote_pairs = self._stock_list_from_source(src)
            coverage, _ = _coverage_snapshot(local_pairs, remote_pairs)
            return list(remote_pairs), coverage, local_pairs, remote_pairs

        queue = list(stock_list)
        if not reconcile_universe or len(local_pairs) >= _LOCAL_QUEUE_SUSPECT_MAX:
            return queue, None, local_pairs, []
        remote_pairs = self._stock_list_from_source(src)
        coverage, missing_pairs = _coverage_snapshot(local_pairs, remote_pairs)
        if coverage and coverage.get("severe"):
            queue = merge_pairs(queue, missing_pairs)
        return queue, coverage, local_pairs, remote_pairs

    def _log(self, msg: str):
        self.on_log("[Download] " + msg)

    # ── 数据源连接 ──

    def _stock_list_from_source(self, src) -> List[Tuple[str, str]]:
        """向数据源要一次全市场名单，归一为 [(code, market), ...]。

        源不支持该方法 / 抛异常 / 返回空一律返回 []，绝不抛给调用方。
        市场只能按代码前缀推断（DataSource 接口不提供市场列）：60/68 → sh，
        00/30 → sz。沪市指数（000xxx/999xxx）因此会归到 sz 一侧；个股补全不需要
        指数（指数由 download_index 单独下载），000xxx 按深市个股解释正是所需结果。
        非纯数字、长度不等于 6 位与重复的代码在此丢弃。
        """
        getter = getattr(src, "get_stock_list", None)
        if getter is None:
            return []
        try:
            df = getter()
        except Exception as e:
            self._log(f"获取股票名单失败: {e}")
            return []
        if df is None or len(df) == 0 or "code" not in getattr(df, "columns", ()):
            return []
        out: List[Tuple[str, str]] = []
        seen = set()
        for raw in df["code"]:
            raw_code = str(raw).strip()
            if not raw_code.isdigit():
                continue
            code = raw_code.zfill(6)
            if len(code) != 6 or not _is_a_share(code) or code in seen:
                continue
            seen.add(code)
            out.append((code, _market_sub(code)))
        return out

    def _connect_source(self, force: bool = False) -> Optional[DataSource]:
        """按 fallback 链尝试连接数据源。

        force=True 忽略失败冷却强制真连一次：冷却本意是防止多线程各自重连，而指数下载
        这类「一次性的独立阶段」会被日线阶段刚设下的冷却连坐跳过。
        """
        with self._connect_lock:
            if not force and self._connect_failed_until > time.time():
                self._log(f"数据源连接失败冷却中，跳过连接（{int(self._connect_failed_until - time.time())}s 后重试）")
                return None
        ips = _resolve_ips()
        self._log(f"已发现 {len(ips)} 个 TDX IP")
        self.on_progress(-1, 100)  # 连接阶段

        for idx, cls in enumerate(self._source_classes):
            self._log(f"尝试 {cls.name} (第{idx+1}个)...")
            self.on_progress(idx * 25, 100)
            try:
                src = cls(ips=ips)
                if src.connect():
                    with self._connect_lock:
                        self._connect_failed_until = 0.0
                    self._log(f"{cls.name} 连接成功")
                    self.on_progress(50, 100)
                    self._plan = build_connect_plan(self._source_classes, ips, src)
                    self._report_source_success(src)
                    return src
                else:
                    self._log(f"{cls.name} 连接失败")
            except Exception as e:
                self._log(f"{cls.name} 异常: {e}")
        with self._connect_lock:
            self._connect_failed_until = time.time() + _CONNECT_COOLDOWN_S
        self._log(f"所有数据源连接失败，进入 {_CONNECT_COOLDOWN_S:.0f}s 冷却")
        return None

    # ── 本地扫描 ──

    def _report_source_success(self, src) -> None:
        """真实连接成功后回报池（正反馈，只记正面证据）。"""
        server = (getattr(src, "server", None)
                 or getattr(src, "_server", None))
        if not server:
            return
        try:
            from engine.tdx_server_pool import get_pool
            get_pool().mark_success(*server, getattr(src, "name", ""))
        except Exception:
            pass

    def _rotate_source(self) -> Optional[DataSource]:
        """健康闭环：标记当前服务器冷却、重建连接计划并重连主源；全失败时重探池（G9）。"""
        plan = getattr(self, "_plan", None)
        if plan is not None and plan.preferred_server:
            try:
                from engine.tdx_server_pool import get_pool
                get_pool().mark_failed(*plan.preferred_server)
            except Exception:
                pass
        self._plan = None
        _cleanup_thread_sources()
        src = self._connect_source()
        if src is None:
            try:
                from engine.tdx_server_pool import get_pool
                get_pool().refresh()  # 全部冷却/失败 → 并发重探
            except Exception:
                pass
            with self._connect_lock:
                self._connect_failed_until = 0.0  # 重探后立即重试，不等冷却
            src = self._connect_source()
        if src is not None:
            self._log(f"换源成功: {getattr(src, 'name', '?')} "
                      f"{getattr(src, 'server', None) or getattr(src, '_server', None)}")
        else:
            self._log("换源失败，保持现有连接")
        return src

    def fetch_bars_paged(self, code: str, market: str, count: int,
                         start_offset: int = 0) -> Tuple[Optional[pd.DataFrame], bool]:
        """线程本地数据源上按 start 偏移分页拉日线；返回 (df, exhausted)。"""
        plan = getattr(self, "_plan", None)
        if plan is not None:
            ips, source_order = plan.ips, plan.sources
        else:
            ips, source_order = _resolve_ips(), None
        src = _get_thread_source(ips, source_order, plan)
        if src is None:
            with self._connect_lock:
                if self._connect_failed_until < time.time():
                    self._connect_failed_until = time.time() + _CONNECT_COOLDOWN_S
                    self._log(f"数据源连接失败，进入 {_CONNECT_COOLDOWN_S:.0f}s 冷却")
            return None, False
        df, exhausted = src.fetch_bars_paged(code, market, count, start_offset)
        if getattr(src, "_connection_dirty", False):
            _clear_thread_source()
        return df, exhausted

    def scan_local(self, target_date: str = "") -> dict:
        """扫描本地 .day 文件，返回统计信息；target_date 可覆盖目标交易日。"""
        total = 0
        behind = 0
        excused = 0
        latest = ""
        target = target_date or _last_trade_date()
        slist = _load_suspension_list(self.data_dir)

        self._log(f"扫描数据目录: {self.data_dir}")
        if not os.path.isdir(self.data_dir):
            self._log(f"★ 数据目录不存在: {self.data_dir}")
            return {"total": 0, "behind": 0, "latest": "无数据", "target": target}

        mkt_counts = {}
        for mkt in ("sh", "sz"):
            lday = os.path.join(self.data_dir, "vipdoc", mkt, "lday")
            if not os.path.isdir(lday):
                continue
            for fname in os.listdir(lday):
                if not fname.endswith(".day"):
                    continue
                # 提取代码: sh600001.day -> 600001
                code = fname[2:8] if fname[:2] in ("sh", "sz") else fname[:6]
                if not _is_a_share(code):
                    continue
                # 排除指数文件（sh000001 上证指数 / sz399001 深证成指）
                mkt_pre = fname[:2] if fname[:2] in ("sh", "sz") else _market_sub(code)
                if (mkt_pre == "sh" and code.startswith(("000", "999"))) or                    (mkt_pre == "sz" and code.startswith(("399", "899"))):
                    continue
                total += 1
                fpath = os.path.join(lday, fname)
                try:
                    with open(fpath, "rb") as fh:
                        fh.seek(-32, os.SEEK_END)
                        buf = fh.read(32)
                        if len(buf) == 32:
                            lt = str(_DAY_STRUCT.unpack(buf)[0])
                            if lt > latest:
                                latest = lt
                            if lt < target:
                                if _suspend_excused(slist, code, lt, target):
                                    excused += 1     # 长期停牌：已记豁免，不再每次重试
                                else:
                                    behind += 1
                except Exception:
                    pass
            mkt_counts[mkt] = total - sum(mkt_counts.values())
        if mkt_counts:
            counts_str = ", ".join(f"{k}:{v}" for k, v in mkt_counts.items())
            self._log(f"本地数据: {counts_str}, 合计 {total} 只, 最新 {latest or '无'}, 滞后 {behind} 只, 目标 {target}")
            if excused:
                self._log(f"停牌豁免: {excused} 只（源端无数据，冷却期内不再重试）")

        return {
            "total": total,
            "behind": behind,
            "excused": excused,
            "latest": latest or "无数据",
            "target": target,
        }

    def calc_missing_days(self, local_latest: str, target: str) -> int:
        """计算缺失的交易日天数（排除周末）。"""
        if not local_latest or local_latest == "无数据":
            return -1
        try:
            start = datetime.strptime(local_latest, "%Y%m%d")
            end = datetime.strptime(target, "%Y%m%d")
        except ValueError:
            return -1
        if start >= end:
            return 0
        days = 0
        d = start + timedelta(days=1)
        while d <= end:
            if d.weekday() < 5:
                days += 1
            d += timedelta(days=1)
        return days

    # ── 全量下载 ──

    def download_full(
        self, start_date: str, end_date: str, adjust: str = "none",
        stock_list: list = None, honor_skip: bool = True,
        reconcile_universe: bool = True
    ) -> dict:
        """全量下载 A 股数据。stock_list 可选 [(code, market), ...]。"""
        self._stop.clear()
        self._write_failures = 0
        self._timeout_failures = 0
        self._exhausted_probe = {}   # 本轮探到源端尽头的股票（收尾统一备案）
        started = datetime.now().strftime('%Y%m%d%H%M%S')

        src = self._connect_source()
        if src is None:
            self._log("所有数据源连接失败，放弃")
            return {"success": 0, "skipped": 0, "failed": 0,
                    "fail_codes": [], "ok_codes": [], "all_ok": False,
                    "error": "所有数据源连接失败，放弃"}

        try:
            queue, coverage, _local_pairs, remote_pairs = \
                self._prepare_download_queue(src, stock_list, reconcile_universe)
            if stock_list is None and not queue:
                self._log("获取股票列表为空")
                return {"success": 0, "skipped": 0, "failed": 0,
                        "fail_codes": [], "ok_codes": [], "all_ok": False,
                        "error": "获取股票列表为空", "coverage": coverage}
            total = len(queue)
            if coverage:
                self._log_coverage(coverage, queued=bool(coverage.get("severe")))
            if not queue:
                self._log("名单无缺口，无需下载")
                return {"success": 0, "skipped": 0, "failed": 0,
                        "fail_codes": [], "ok_codes": [], "all_ok": True,
                        "error": None, "coverage": coverage, "queue_total": 0}
            if stock_list is not None:
                self._log(f"从本地列表下载: {total} 只, {start_date} ~ {end_date}")
            else:
                self._log(f"共 {total} 只 A 股, {start_date} ~ {end_date}")
            self._log(f"写入目录: {self.data_dir}/vipdoc/{{sh,sz}}/lday/")

            # 确保目录存在
            for mkt in ("sh", "sz"):
                os.makedirs(
                    os.path.join(self.data_dir, "vipdoc", mkt, "lday"),
                    exist_ok=True,
                )

            # 保存 IP 列表（线程各自连接）
            src_ips = list(src._ips)

            success = 0
            fail = 0
            skipped = 0
            fail_codes = []
            ok_codes = []

            self.on_progress(0, total)

            pool = ThreadPoolExecutor(max_workers=self.num_workers)
            try:
                futures = {}
                for code, mkt in queue:
                    if self._stop.is_set():
                        break
                    futures[
                        pool.submit(
                            self._download_one_full,
                            code, mkt, src_ips, start_date, end_date, honor_skip
                        )
                    ] = code

                for f in as_completed(futures):
                    if self._stop.is_set():
                        break
                    code = futures[f]
                    try:
                        result = f.result()
                        if result == "ok":
                            success += 1
                            ok_codes.append(code)
                        elif result == "skip":
                            skipped += 1
                        else:
                            fail += 1
                            fail_codes.append(code)
                    except Exception as exc:
                        fail += 1
                        fail_codes.append(code)
                        if is_timeout_exception(exc):
                            self._timeout_failures += 1
                    done = success + fail + skipped
                    self.on_progress(done, total)
                    report_interval = max(total // 20, 1)
                    if done % report_interval == 0 or done == total:
                        pct = done * 100 // total
                        bar = "[" + "#" * (pct // 5) + "-" * (20 - pct // 5) + "]"
                        self._log(
                            f"{bar} {pct:3d}% {done}/{total} "
                            f"OK:{success} SKIP:{skipped} FAIL:{fail}"
                        )
            finally:
                # 停止也要等线程池排空：在途 worker 可能已经进入写盘路径，提前返回会让
                # 调用方释放全局下载占用，与新会话并发写同一数据目录。
                pool.shutdown(wait=True, cancel_futures=True)

            if fail_codes:
                self._log(f"全量下载完成: 成功 {success}, 跳过 {skipped}, 失败 {fail} | 失败代码: {', '.join(fail_codes[:30])}" + (f" ...等{len(fail_codes)}只" if len(fail_codes) > 30 else ""))
            else:
                self._log(f"全量下载完成: 成功 {success}, 跳过 {skipped}, 失败 {fail}")
            # 健康闭环：批次结束后更新自适应并发，失败率高时换源重试
            attempted = success + fail
            health = self._observe_workers(
                "日线", attempted, fail,
                self._timeout_failures, self._write_failures)
            internal_retry = None
            if not self._stop.is_set() and attempted > 0 and fail / attempted > 0.3:
                self._log("high fail rate (%d/%d), rotate source, retrying..." % (fail, attempted))
                self._rotate_source()
                retry_r = self.retry_failed(fail_codes, end_date)
                internal_retry = retry_r
                success += retry_r.get("retry_ok", 0)
                fail = _retry_failure_total(retry_r)
                if retry_r.get("retry_ok", 0) > 0:
                    self._log("rotate retry recovered %d stocks" % retry_r["retry_ok"])

            if self._write_failures:
                self._log(f"写入失败 {self._write_failures} 次（磁盘空间不足或目录只读），部分数据可能未保存")
            if self._exhausted_probe and not self._stop.is_set():
                # 与「下载失败」区分开：这里是源端已无更早数据（可取得区间已全部写入），
                # 备案后区间补全不再为这些股票重复翻页（见 engine/backfill_ledger）。
                try:
                    from engine.backfill_ledger import record_backfill_exhausted
                    record_backfill_exhausted(self.data_dir, self._exhausted_probe)
                    self._log(f"源端尽头备案: {len(self._exhausted_probe)} 只"
                              f"（起点早于源端最早数据，已按可取得区间写入）")
                except Exception as e:
                    self._log(f"源端尽头备案写入失败: {e}")
            coverage_after = None
            if remote_pairs:
                coverage_after, _ = _coverage_snapshot(
                    _list_local_stocks(self.data_dir), remote_pairs)
                if coverage_after:
                    self._write_universe(getattr(src, "name", ""), coverage_after)
                    if coverage and coverage.get("severe"):
                        self._log_coverage(coverage_after)
            result = {"success": success, "skipped": skipped, "failed": fail,
                      "fail_codes": fail_codes, "ok_codes": ok_codes,
                      "all_ok": fail == 0, "error": None,
                      "write_errors": self._write_failures,
                      "coverage": coverage_after or coverage,
                      "queue_total": total}
            # 内部已换源重试过 → 把结果带给 DownloadWorker，避免同一批再重试一遍
            result["retry"] = internal_retry
            self._write_dl_manifest("daily", "full", end_date, result, started)
            return result

        finally:
            src.disconnect()
            _cleanup_thread_sources()


    def retry_failed(self, fail_codes: list, target_date: str, src_ips: list = None) -> dict:
        """下载后处理：重试失败股票，区分停牌/退市/真失败。

        Returns: {"retry_ok": int, "suspended": int, "still_failed": int, "details": [...]}
        """
        if not fail_codes:
            return {
                "retry_ok": 0, "suspended": 0, "still_failed": 0,
                "unresolved": 0, "details": [],
            }

        self._log(f"\n--- 下载后检查: {len(fail_codes)} 只失败股票重试 ---")

        if src_ips is None:
            src_ips = _resolve_ips()

        retry_ok = 0
        suspended = 0
        still_failed = 0
        details = []
        empty_streak = 0

        for code in fail_codes:
            market = _market_sub(code)
            # 重试一次
            r1 = self._download_one_full(code, market, src_ips, target_date, target_date, honor_skip=False)
            if r1 == "ok":
                retry_ok += 1
                empty_streak = 0
                details.append({"code": code, "result": "retry_ok"})
                continue
            if r1 == "fail":
                # 连续空响应且 0 恢复 → 服务器持续无数据，提前终止，避免长时间空转
                empty_streak += 1
                if empty_streak >= 50 and retry_ok == 0:
                    self._log(f"重试连续 {empty_streak} 只无数据且 0 恢复，终止重试")
                    break
            else:
                empty_streak = 0

            # 如果重试还失败，尝试拉取最近数据判断是否停牌
            # 向前查7天看是否有数据
            from datetime import datetime as dt_mod, timedelta
            try:
                check_end = dt_mod.strptime(target_date, "%Y%m%d")
                check_start = check_end - timedelta(days=10)
                check_start_str = check_start.strftime("%Y%m%d")
                r2 = self._download_one_full(code, market, src_ips, check_start_str, target_date, honor_skip=False)
                if r2 == "ok":
                    # 前面几天有数据，目标日没数据 → 可能停牌/当天无交易
                    suspended += 1
                    self._log(f"  [{code}] 目标日无数据(可能停牌)，跳过")
                    details.append({"code": code, "result": "suspended"})
                else:
                    still_failed += 1
                    self._log(f"  [{code}] 重试仍失败: {r2}")
                    details.append({"code": code, "result": "failed", "reason": r2})
            except Exception as e:
                still_failed += 1
                self._log(f"  [{code}] 重试异常: {e}")
                details.append({"code": code, "result": "failed", "reason": str(e)})

        # 重试也拿不到数据的（停牌/退市）→ 记停牌豁免，之后 3 天内不再为它们重试
        failed_codes = [d.get("code") for d in details if d.get("result") != "retry_ok"]
        if failed_codes:
            try:
                self._record_last_date_suspension(failed_codes, target_date)
            except Exception:
                pass

        unresolved = len(fail_codes) - retry_ok - suspended - still_failed
        summary = (
            f"Retry done: recover {retry_ok}, suspended {suspended}, "
            f"still failed {still_failed}, unresolved {unresolved}"
        )
        self._log(summary)
        return {
            "retry_ok": retry_ok, "suspended": suspended,
            "still_failed": still_failed, "unresolved": unresolved,
            "details": details,
        }

    def download_stock_range(self, code: str, start_date: str, end_date: str) -> str:
        """Download single stock range for IntegrityEngine.repair.
        Returns 'ok' | 'skip' | 'fail'.
        """
        market = _market_sub(code)
        src_ips = []
        for src_cls in self._source_classes:
            try:
                src = src_cls()
                if src.connect():
                    if hasattr(src, '_ips'):
                        src_ips = list(src._ips)
                    src.disconnect()
                    break
            except Exception:
                continue
        self._log('[repair] %s %s~%s' % (code, start_date, end_date))
        return self._download_one_full(code, market, src_ips, start_date, end_date)

    def _fetch_bars_covering(
        self, src, code: str, market: str, start_date: str, end_date: str
    ) -> Tuple[Optional[pd.DataFrame], bool]:
        """分页拉取日线，直到覆盖 [start_date, end_date] 或到源端尽头。

        返回 (df, exhausted)：
          - exhausted=True  源端已无更早数据（页未满 / 空响应），df 即可取得的全部数据；
          - (None, False)   拉取失败，或翻页途中被停止，调用方按失败处理。
        单页只有 800 根，冷启动/全量必须逐页翻到用户起点，否则只写入尾部数据
        却把该股记为成功。页间检查停止标志，停止时不必翻完全部页才退出。
        """
        max_count = _BACKFILL_MAX_PAGES * _DAY_PAGE_SIZE
        frames = []
        got = 0
        exhausted = False
        while got < max_count:
            if self._stop.is_set():
                return None, False
            page = min(_DAY_PAGE_SIZE, max_count - got)
            df, page_exhausted = src.fetch_bars_paged(code, market, page, start_offset=got)
            if df is None or len(df) == 0:
                exhausted = exhausted or page_exhausted
                break
            frames.append(df)
            got += len(df)
            oldest = str(df["date"].min()) if "date" in getattr(df, "columns", ()) else ""
            if page_exhausted or (oldest and oldest <= start_date):
                exhausted = page_exhausted
                break
        if not frames:
            return None, exhausted
        if got >= max_count and not exhausted:
            # 源端历史长到 40 页（≈152 年）都探不到尽头：收敛写日志，不静默
            self._log(f"{code}: 已翻到 {max_count} 根仍未覆盖 {start_date}，按可取得区间写入")
        merged = pd.concat(frames, ignore_index=True)
        if "date" in merged.columns:
            merged["date"] = merged["date"].astype(str)
            merged = merged.drop_duplicates(subset=["date"], keep="last")
            merged = merged.sort_values("date").reset_index(drop=True)
        return merged, exhausted

    def _download_one_full(
        self, code: str, market: str, src_ips: list,
        start_date: str, end_date: str, honor_skip: bool = True
    ) -> str:
        """下载单只股票全量数据（线程安全：每线程独立连接）。"""
        if self._stop.is_set():
            return "fail"
        with self._connect_lock:
            if self._connect_failed_until > time.time():
                return "fail"
        # 优先使用主连接计划（源顺序 + 端点），计划变化时线程源自动重建（G2）
        plan = getattr(self, "_plan", None)
        if plan is not None:
            ips, source_order = plan.ips, plan.sources
        elif src_ips:
            ips, source_order = src_ips, None
        else:
            ips, source_order = _resolve_ips(), None
        src = _get_thread_source(ips, source_order, plan)
        if src is None:
            # 连接失败进入冷却：避免 16 线程反复逐 IP 等待网络超时
            with self._connect_lock:
                if self._connect_failed_until < time.time():
                    self._connect_failed_until = time.time() + _CONNECT_COOLDOWN_S
                    self._log(f"数据源连接失败，进入 {_CONNECT_COOLDOWN_S:.0f}s 冷却")
            return "fail"

        filepath = _day_path(self.data_dir, code)

        existing = _read_day_file(filepath)
        stats = day_file_stats(filepath)
        if not stats["exists"] or stats["bars"] < MIN_DAILY_BARS:
            start_date = min(start_date, HISTORY_FLOOR_DATE)
        ranges = missing_ranges(filepath, start_date, end_date)
        if not ranges:
            return "skip"
        if self._stop.is_set():
            return "fail"

        new_rows = 0
        exhausted = False
        for r_start, r_end in ranges:
            df, ex = self._fetch_bars_covering(src, code, market, r_start, r_end)
            exhausted = exhausted or ex
            if df is None or len(df) == 0 or "date" not in getattr(df, "columns", ()):
                if getattr(src, "_connection_dirty", False):
                    _clear_thread_source()
                self._note_source_empty(src)
                return "fail"
            df = df[(df["date"] >= r_start) & (df["date"] <= r_end)]
            for _, row in df.iterrows():
                ds = str(row["date"])
                if ds not in existing:
                    new_rows += 1
                existing[ds] = _row_to_record(row)
        if new_rows == 0:
            return "skip"
        if self._stop.is_set():
            return "fail"  # 已请求停止：不再落盘，已有 .day 原样保留
        if not self._safe_write_day(filepath, existing, label=code):
            return "fail"
        if exhausted:
            self._exhausted_probe.setdefault(code, ranges[0][0])
        return "ok"

    # ── 增量下载 ──

    def _note_source_empty(self, src) -> None:
        """服务器空响应：按端点聚合到池，达到阈值才冷却并断开线程源换 IP（G3）。"""
        server = getattr(src, "server", None)
        if server is None:
            return
        try:
            from engine.tdx_server_pool import get_pool
            if get_pool().note_empty(*server):
                self._log(f"数据源 {server} 连续空响应，标记冷却并切换")
                _clear_thread_source()
        except Exception:
            pass

    def download_incremental(self, start_date: str = "") -> dict:
        """增量下载：扫描本地→检测缺口→补全 返回统计。"""
        info = self.scan_local()
        if info["total"] == 0:
            self._log("无本地数据，需要全量下载")
            result = self.download_full(start_date or "20180101", info["target"])
            return {"mode": "full", "scan": info,
                    "downloaded": result["success"], "skipped": result["skipped"],
                    "failed": result["failed"], "fail_codes": result["fail_codes"],
                    "ok_codes": result.get("ok_codes", []), "error": result.get("error"), "write_errors": result.get("write_errors", 0)}
        behind_stocks = self._local_behind_stocks(info["target"])
        if not behind_stocks and info["total"] >= _LOCAL_QUEUE_SUSPECT_MAX:
            self._log(f"数据已最新 ({info['latest']})，无需下载")
            self._write_dl_manifest(
                "daily", "skip", info["target"],
                {"success": 0, "failed": 0, "skipped": info["total"],
                 "write_errors": 0, "ok_codes": []})
            return {"mode": "skip", "scan": info, "downloaded": 0,
                    "skipped": info["total"], "failed": 0, "error": None,
                    "coverage": None}
        if behind_stocks:
            self._log(f"从本地文件找到 {len(behind_stocks)} 只需补全的股票")
        # 小本地库要补历史：缺失市场代码不能只补 target 一天
        if behind_stocks:
            history_start = start_date or (
                "20180101" if info["total"] < _LOCAL_QUEUE_SUSPECT_MAX
                else info["target"])
        else:
            history_start = start_date or "20180101"
        result = self.download_full(
            history_start, info["target"], stock_list=behind_stocks,
            honor_skip=not bool(behind_stocks))
        mode = ("incremental"
                if result.get("queue_total", len(behind_stocks) if behind_stocks else 0)
                else "skip")
        self._write_dl_manifest("daily", mode, info["target"], result)
        return {"mode": mode, "scan": info,
                "downloaded": result["success"], "skipped": result["skipped"],
                "failed": result["failed"], "fail_codes": result["fail_codes"],
                "ok_codes": result.get("ok_codes", []), "error": result.get("error"),
                "write_errors": result.get("write_errors", 0),
                "coverage": result.get("coverage")}
    # ── 区间补全 ──

    @staticmethod
    def _range_result(mode: str, scanned: int = 0, downloaded: int = 0,
                      skipped: int = 0, failed: int = 0, fail_codes=None,
                      ok_codes=None, pages: int = 0, error: str = "",
                      coverage=None) -> dict:
        return {"mode": mode, "scanned": scanned, "downloaded": downloaded,
                "skipped": skipped, "failed": failed,
                "fail_codes": sorted(fail_codes or []),
                "ok_codes": sorted(ok_codes or []),
                "pages": pages, "error": error or None,
                "coverage": coverage}

    def complete_range(self, start_date: str, end_date: str,
                       stock_list: list = None) -> dict:
        """按 [start_date, end_date] 补齐日线（含历史与尾部缺口）。

        待补判定（任一成立）：文件缺失 / 首日 > 区间首个交易日 / 末日 < 区间末日；
        中段缺口交给完整性审查与既有修复链路，本方法不处理。
        调用方须已持有下载会话锁（DownloadWorker.run 已获取），本方法不重复加锁。
        中断续跑以本地 .day 文件为真相来源：重跑只算剩余缺口。
        """
        started = datetime.now().strftime("%Y%m%d%H%M%S")
        self._stop.clear()
        self._write_failures = 0
        self._timeout_failures = 0

        start_date = str(start_date or "").strip()
        end_date = str(end_date or "").strip()
        if not (_valid_date8(start_date) and _valid_date8(end_date)):
            msg = f"区间日期不合法: {start_date} ~ {end_date}"
            self._log(f"区间补全跳过: {msg}")
            return self._range_result("skip", error=msg)
        if start_date > end_date:
            msg = f"起始日期晚于终止日期: {start_date} > {end_date}"
            self._log(f"区间补全跳过: {msg}")
            return self._range_result("skip", error=msg)
        if start_date < _BACKFILL_MIN_DATE:
            msg = f"起始日期不能早于 {_BACKFILL_MIN_DATE}（休市日表覆盖起点）"
            self._log(f"区间补全跳过: {msg}")
            return self._range_result("skip", error=msg)

        queue = list(stock_list) if stock_list is not None else _list_local_stocks(self.data_dir)
        src = None
        queue_from_source = False
        if stock_list is None and not queue:
            # 新机器 / 新数据目录：本地没有任何 .day 文件时队列为空。
            # 旧逻辑在此直接放弃；改为向数据源要一次全市场名单当队列，
            # 后续仍走同一套区间补全循环（分页 / 对齐 / 幂等 / 备案都不变）。
            src = self._connect_source()
            if src is None:
                msg = "本地无 A 股数据文件，且所有数据源连接失败"
                self._log(f"区间补全跳过: {msg}（{self.data_dir}）")
                return self._range_result("skip", error=msg)
            queue_from_source = True
            queue = self._stock_list_from_source(src)
            if not queue:
                msg = ("本地无 A 股数据文件，且未取到股票名单"
                       "（mootdx 未连接时 pytdx 常返回空），"
                       "请确认网络后重试；若持续取不到，需先修复股票名单来源")
                self._log(f"区间补全跳过: {msg}（{self.data_dir}）")
                try:
                    src.disconnect()
                except Exception:
                    pass
                _cleanup_thread_sources()
                return self._range_result("skip", error=msg)
            self._log(f"本地无 A 股数据文件，已取到数据源名单 {len(queue)} 只作为补全队列")

        if not queue:
            msg = "本地无 A 股数据文件"
            self._log(f"区间补全跳过: {msg}（{self.data_dir}）")
            return self._range_result("skip", error=msg)

        # 区间两端对齐交易日；末日不超过「最近可下载交易日」，避免未来日期永远判缺
        expect_first = _trade_day_on_or_after(start_date)
        expect_last = min(_trade_day_on_or_before(end_date), _last_trade_date())

        from engine.backfill_ledger import read_backfill_exhausted
        exhausted_db = read_backfill_exhausted(self.data_dir)

        def _collect_todo(items):
            out = []
            skipped_end = 0
            for code, mkt in items:
                path = _day_path(self.data_dir, code)
                first = _read_day_first_date(path)
                last = _read_day_last_date(path)
                if not first or first > expect_first or last < expect_last:
                    # 已探到源端尽头、且备案起点不早于本次起点：头段缺口无需重复翻页
                    probe = exhausted_db.get(code)
                    if (first and first > expect_first and last >= expect_last
                            and probe and probe <= expect_first):
                        skipped_end += 1
                        continue
                    out.append((code, mkt))
            return out, skipped_end

        todo, exhausted_skip = _collect_todo(queue)

        remote_pairs = []
        coverage = None
        if stock_list is None and queue:
            if queue_from_source:
                remote_pairs = list(queue)
                coverage, _ = _coverage_snapshot([], remote_pairs)
                self._log_coverage(coverage, queued=True)
            elif len(queue) < _LOCAL_QUEUE_SUSPECT_MAX:
                if src is None:
                    src = self._connect_source()
                if src is not None:
                    remote_pairs = self._stock_list_from_source(src)
                    coverage, missing_pairs = _coverage_snapshot(queue, remote_pairs)
                    if coverage:
                        if coverage.get("severe"):
                            queue = merge_pairs(queue, missing_pairs)
                            todo, exhausted_skip = _collect_todo(queue)
                            self._log_coverage(coverage, queued=True)
                        else:
                            self._log_coverage(coverage, queued=False)

        self._log(f"区间补全: {start_date} ~ {end_date}（对齐 {expect_first} ~ {expect_last}）"
                  f", 本地 {len(queue)} 只, 待补 {len(todo)} 只"
                  + (f", 已到源端尽头跳过 {exhausted_skip} 只" if exhausted_skip else ""))
        if not todo:
            self._log("区间已完整，无需补齐")
            if src is not None:
                try:
                    src.disconnect()
                except Exception:
                    pass
                _cleanup_thread_sources()
            self._write_dl_manifest("daily", "range", end_date,
                                    {"success": 0, "failed": 0, "skipped": len(queue),
                                     "write_errors": 0, "ok_codes": []}, started)
            if not self._stop.is_set():
                from engine.backfill_ledger import clear_backfill_failed
                clear_backfill_failed(self.data_dir)
            return self._range_result("skip", scanned=len(queue),
                                      skipped=len(queue), coverage=coverage)

        if src is None:
            src = self._connect_source()
        if src is None:
            msg = "所有数据源连接失败，放弃区间补全"
            self._log(msg)
            return self._range_result("range", scanned=len(queue), failed=len(todo),
                                      fail_codes=[c for c, _ in todo], error=msg)

        max_count = _BACKFILL_MAX_PAGES * _DAY_PAGE_SIZE
        success = fail = 0
        skipped = len(queue) - len(todo)  # 区间已完整、无需请求的股票
        processed = 0
        fail_codes, ok_codes = [], []
        exhausted_found = {}
        pages = 0
        total = len(todo)
        self.on_progress(0, total)
        pool = ThreadPoolExecutor(max_workers=self.num_workers)
        try:
            futures = {
                pool.submit(self._complete_one, code, mkt, expect_first,
                            expect_last, max_count): code
                for code, mkt in todo if not self._stop.is_set()
            }
            for f in as_completed(futures):
                if self._stop.is_set():
                    break
                code = futures[f]
                try:
                    status, used, exhausted_hit = f.result()
                except Exception as exc:
                    status, used, exhausted_hit = "fail", 0, False
                    if is_timeout_exception(exc):
                        self._timeout_failures += 1
                pages += used
                processed += 1
                if exhausted_hit:
                    exhausted_found[code] = expect_first
                if status == "ok":
                    success += 1
                    ok_codes.append(code)
                elif status == "skip":
                    skipped += 1
                else:
                    fail += 1
                    fail_codes.append(code)
                done = processed
                self.on_progress(done, total)
                interval = max(total // 20, 1)
                if done % interval == 0 or done == total:
                    pct = min(100, done * 100 // max(total, 1))
                    bar = "[" + "#" * (pct // 5) + "-" * (20 - pct // 5) + "]"
                    self._log(f"{bar} {pct:3d}% {done}/{total} "
                              f"OK:{success} SKIP:{skipped} FAIL:{fail}")
        finally:
            # 停止也要等线程池排空：在途 _complete_one 可能正在写盘，提前返回会让
            # 调用方释放全局下载占用、与新会话并发写同一数据目录。
            pool.shutdown(wait=True, cancel_futures=True)
            try:
                src.disconnect()
            except Exception:
                pass
            _cleanup_thread_sources()

        self._observe_workers("日线区间", success + fail, fail,
                              self._timeout_failures, self._write_failures)
        tail = ""
        if fail_codes:
            tail = (f" | 失败代码: {', '.join(fail_codes[:30])}"
                    + (f" ...等{len(fail_codes)}只" if len(fail_codes) > 30 else ""))
        self._log(f"区间补全完成: 成功 {success}, 跳过 {skipped}, 失败 {fail}, "
                  f"共 {pages} 页{tail}")

        from engine.backfill_ledger import (clear_backfill_failed,
                                            record_backfill_exhausted,
                                            record_backfill_failed)
        if not self._stop.is_set():
            if exhausted_found:
                record_backfill_exhausted(self.data_dir, exhausted_found)
            if fail_codes:
                record_backfill_failed(self.data_dir, fail_codes)
            else:
                clear_backfill_failed(self.data_dir)

        coverage_after = None
        if remote_pairs:
            coverage_after, _ = _coverage_snapshot(
                _list_local_stocks(self.data_dir), remote_pairs)
            if coverage_after:
                self._write_universe(getattr(src, "name", ""), coverage_after)
                coverage = coverage_after
        result = self._range_result("range", scanned=len(queue), downloaded=success,
                                    skipped=skipped, failed=fail,
                                    fail_codes=fail_codes, ok_codes=ok_codes,
                                    pages=pages, coverage=coverage)
        self._write_dl_manifest("daily", "range", end_date, {
            "success": success, "failed": fail, "skipped": skipped,
            "write_errors": self._write_failures, "ok_codes": ok_codes}, started)
        return result

    def _complete_one(self, code: str, market: str, start_date: str,
                      end_date: str, max_count: int) -> Tuple[str, int, bool]:
        """单只股票区间补全：分页拉取 → 与本地合并 → 原子写盘。

        返回 (状态, 页数, 是否探到源端尽头)：ok=有新数据；skip=区间内无新数据
        （含源端已到尽头）；fail=拉取或写盘失败。
        """
        if self._stop.is_set():
            return "fail", 0, False
        path = _day_path(self.data_dir, code)
        ranges = missing_ranges(path, start_date, end_date)
        if not ranges:
            return "skip", 0, False
        plan = getattr(self, "_plan", None)
        if plan is not None:
            ips, source_order = plan.ips, plan.sources
        else:
            ips, source_order = _resolve_ips(), None
        src = _get_thread_source(ips, source_order, plan)
        if src is None:
            return "fail", 0, False

        existing = _read_day_file(path)
        new_rows = 0
        used = 0
        exhausted = False
        for r_start, r_end in ranges:
            df, ex = self._fetch_bars_covering(src, code, market, r_start, r_end)
            exhausted = exhausted or ex
            if df is None or len(df) == 0 or "date" not in getattr(df, "columns", ()):
                return "fail", used, False
            used += (len(df) + _DAY_PAGE_SIZE - 1) // _DAY_PAGE_SIZE
            df = df.copy()
            df["date"] = df["date"].astype(str)
            df = df[(df["date"] >= r_start) & (df["date"] <= r_end)]
            for _, row in df.iterrows():
                ds = str(row["date"])
                if ds not in existing:
                    new_rows += 1
                existing[ds] = _row_to_record(row)
        if not new_rows:
            # 源端已到尽头（起点早于该股最早数据）或区间内无新数据：不算失败
            return "skip", used, bool(exhausted)
        if self._stop.is_set():
            return "fail", used, False  # 已请求停止：不再落盘，原文件保留
        if not self._safe_write_day(path, existing, label=code):
            return "fail", used, False
        return "ok", used, exhausted

    def download_index(self, code: str = "000001", market: str = "sh", count: int = 800) -> dict:
        """下载指数日线（如上证指数 sh000001）到本地 .day 文件，增量合并。

        Returns:
            {"ok": bool, "new_records": int, "total": int, "latest": str}
        """
        src = self._connect_source(force=True)
        if src is None:
            self._log("指数下载: 所有数据源连接失败")
            return {"ok": False, "new_records": 0, "total": 0, "latest": ""}
        try:
            fpath = os.path.join(
                self.data_dir, "vipdoc", market, "lday", f"{market}{code}.day"
            )
            existing = _read_day_file(fpath)
            df = src.fetch_index_bars(code, market, count)
            if df is None or len(df) == 0:
                self._log(f"指数下载: {market}{code} 获取失败（数据源不支持或网络异常）")
                return {"ok": False, "new_records": 0, "total": len(existing), "latest": ""}
            records = dict(existing)
            new_count = 0
            for _, row in df.iterrows():
                ds = str(row["date"])
                if ds not in records:
                    new_count += 1
                records[ds] = _row_to_record(row)
            if not self._safe_write_day(fpath, records, label=f"{market}{code}"):
                return {"ok": False, "new_records": 0, "total": len(records),
                        "latest": "", "error": "写入失败（磁盘空间不足或目录只读）"}
            latest = sorted(records.keys())[-1] if records else ""
            self._log(
                f"指数下载: {market}{code} 共 {len(records)} 条"
                + (f", 新增 {new_count}" if new_count else ", 已最新")
                + (f", 最新 {latest}" if latest else "")
            )
            return {"ok": True, "new_records": new_count, "total": len(records), "latest": latest}
        finally:
            src.disconnect()

    def download_extra_indices(self, symbols=None, count: int = 800) -> dict:
        """补全「额外指数」日线（沪深300 / 中证1000），供贪恐指数 V2 的 RiskAppetite 用。

        【特殊备注：贪恐V2 三期新增，可整体回滚】本方法与 EXTRA_INDEX_SYMBOLS 是三期新增，
        删除它们并去掉调用点即恢复原状。

        为什么另开一个方法而不是改 download_index：
        - download_index() 的签名/语义被多处调用与测试依赖，保持一字不动；
        - 每只指数**独立成败**：某只失败（数据源不支持 / 网络抖动）不影响其他指数与主流程；
        - 复用 download_index 的增量合并与原子写入，不重复下载已有历史。

        Returns: {"sh000300": {...}, "sh000852": {...}}，值同 download_index 的返回值。
        """
        symbols = EXTRA_INDEX_SYMBOLS if symbols is None else tuple(symbols)
        out = {}
        for market, code in symbols:
            try:
                out[f"{market}{code}"] = self.download_index(code, market, count)
            except Exception as e:                 # 单只失败绝不外溢到维护主流程
                self._log(f"指数下载: {market}{code} 异常（跳过）: {e}")
                out[f"{market}{code}"] = {"ok": False, "new_records": 0,
                                          "total": 0, "latest": ""}
        return out

    def smart_download(self, start_date: str = "20180101",
                       target_date: str = "") -> dict:
        """智能补全：扫描本地 → 检测缺口 → 精确补缺 → 返回统计。

        target_date 为空时以最近交易日为目标；传日期时仅补到该日期。
        """
        info = self.scan_local(target_date)

        if info["total"] == 0:
            self._log(f"本地无数据，将全量下载 (起始 {start_date})")
            result = self.download_full(start_date, info["target"])
            return {
                "mode": "full",
                "scan": info,
                "downloaded": result["success"],
                "skipped": result["skipped"],
                "failed": result["failed"],
                "fail_codes": result["fail_codes"],
                "ok_codes": result.get("ok_codes", []),
                "error": result.get("error"),
            }

        if info["behind"] == 0:
            # 最后日期都覆盖了，但还要检测内部断档
            behind_stocks = self._local_behind_stocks(info["target"])
            if not behind_stocks and info["total"] >= _LOCAL_QUEUE_SUSPECT_MAX:
                self._log(f"数据已最新 ({info['latest']})，无需下载")
                return {
                    "mode": "skip",
                    "scan": info,
                    "downloaded": 0,
                    "skipped": info["total"],
                    "failed": 0,
                    "error": None,
                    "coverage": None,
                }
        else:
            self._log(
                f"增量补全: {info['behind']} 只股票未覆盖至 {info['target']}, "
                f"本地已有最新 {info['latest']}"
            )
            behind_stocks = self._local_behind_stocks(info["target"])
        if behind_stocks:
            self._log(f"从本地文件找到 {len(behind_stocks)} 只需更新的股票")
        else:
            behind_stocks = []
        history_start = start_date or (
            "20180101" if info["total"] < _LOCAL_QUEUE_SUSPECT_MAX
            else info["latest"])
        ok = self.download_full(
            history_start, info["target"],
            stock_list=behind_stocks, honor_skip=True)

        # record unfillable gaps as suspension
        if not ok.get("error") and behind_stocks:
            self._record_suspension_gaps(behind_stocks, info["target"])

        return {
            "mode": ("incremental"
                     if ok.get("queue_total", len(behind_stocks) if behind_stocks else 0)
                     else "skip"),
            "scan": info,
            "downloaded": ok.get("success", 0),
            "skipped": ok.get("skipped", 0),
            "failed": ok.get("failed", 0),
            "fail_codes": ok.get("fail_codes", []),
            "ok_codes": ok.get("ok_codes", []),
            "error": ok.get("error"),
            "coverage": ok.get("coverage"),
        }

    def _local_behind_stocks(self, target_date: str, codes=None) -> list:
        """扫描本地 .day 文件，返回需要更新的股票列表 [(code, market), ...]。
        检测：1) 最后日期落后于 target_date
              2) 最近 15/30/60 条记录中缺了交易日（交易日历口径，排除节假日）→ 标记 behind
              3) 60 条全断档 → 日志告警
        codes 非空时只扫描该子集（用于盘中"推送所需最小集合"的补齐）。
        """
        from domain.calendar import get_holidays
        holidays = get_holidays()   # 全集缓存，取一次即可，避免逐日调用重复加锁
        slist = _load_suspension_list(self.data_dir)
        want_codes = None
        if codes is not None:
            want_codes = {str(c).strip() for c in codes if str(c).strip()}
        def _has_trade_gap(d1_str, d2_str):
            """两条记录之间是否缺了交易日（用交易日历，长假不再误报为缺口）。"""
            d1 = datetime.strptime(d1_str, "%Y%m%d")
            d2 = datetime.strptime(d2_str, "%Y%m%d")
            if (d2 - d1).days <= 1:
                return False
            d = d1 + timedelta(days=1)
            while d < d2:
                if d.weekday() < 5 and d.strftime("%Y%m%d") not in holidays:
                    return True
                d += timedelta(days=1)
            return False

        def _read_tail_dates(fpath, count):
            fsize = os.path.getsize(fpath)
            n = min(count, fsize // 32)
            if n < 1:
                return []
            with open(fpath, "rb") as fh:
                fh.seek(-n * 32, os.SEEK_END)
                dates = []
                for _ in range(n):
                    buf = fh.read(32)
                    if len(buf) == 32:
                        dates.append(str(_DAY_STRUCT.unpack(buf)[0]))
                return dates

        behind = []
        for mkt in ("sh", "sz"):
            lday = os.path.join(self.data_dir, "vipdoc", mkt, "lday")
            if not os.path.isdir(lday):
                continue
            for fname in os.listdir(lday):
                if not fname.endswith(".day"):
                    continue
                code = fname[2:8] if fname[:2] in ("sh", "sz") else fname[:6]
                if want_codes is not None and code not in want_codes:
                    continue
                if not _is_a_share(code):
                    continue
                # 排除指数文件（sh000001 上证指数 / sz399001 深证成指）
                mkt_pre = fname[:2] if fname[:2] in ("sh", "sz") else _market_sub(code)
                if (mkt_pre == "sh" and code.startswith(("000", "999"))) or                    (mkt_pre == "sz" and code.startswith(("399", "899"))):
                    continue
                fpath = os.path.join(lday, fname)
                try:
                    dates = _read_tail_dates(fpath, 15)
                    if not dates:
                        behind.append((code, mkt))
                        continue
                    # 检查最后日期是否落后
                    if dates[-1] < target_date:
                        # 长期停牌/退市（上次重试失败已记停牌豁免）→ 冷却期内不再重试
                        if _suspend_excused(slist, code, dates[-1], target_date):
                            continue
                        behind.append((code, mkt))
                        continue

                    # 检查断档：区分正常缺口 vs 全断档
                    has_gap = False   # 至少有一对有工作日缺口
                    has_normal = False  # 至少有一对是连续的（无缺口）
                    for i in range(len(dates) - 1):
                        if _has_trade_gap(dates[i], dates[i+1]):
                            has_gap = True
                        else:
                            has_normal = True

                    all_gapped = has_gap and not has_normal  # 每一对都有缺口

                    if not has_gap:
                        pass  # 完全连续，无缺口
                    elif has_gap and has_normal:
                        if self._check_suspension(code, dates):
                            pass
                        else:
                            behind.append((code, mkt))
                    elif all_gapped:
                        # 15 条全断档 → 扩到 30
                        dates = _read_tail_dates(fpath, 30)
                        if len(dates) >= 2:
                            has_gap2 = False
                            has_normal2 = False
                            for i in range(len(dates) - 1):
                                if _has_trade_gap(dates[i], dates[i+1]):
                                    has_gap2 = True
                                else:
                                    has_normal2 = True
                            if has_gap2 and has_normal2:
                                if self._check_suspension(code, dates):
                                    pass
                                else:
                                    behind.append((code, mkt))
                                continue
                            elif has_gap2 and not has_normal2:
                                # 30 条全断档 → 扩到 60
                                dates = _read_tail_dates(fpath, 60)
                                if len(dates) >= 2:
                                    has_gap3 = False
                                    has_normal3 = False
                                    for i in range(len(dates) - 1):
                                        if _has_trade_gap(dates[i], dates[i+1]):
                                            has_gap3 = True
                                        else:
                                            has_normal3 = True
                                    if has_gap3 and has_normal3:
                                        if self._check_suspension(code, dates):
                                            pass
                                        else:
                                            behind.append((code, mkt))
                                    elif has_gap3 and not has_normal3:
                                        ld = dates[-1][:4] + "-" + dates[-1][4:6] + "-" + dates[-1][6:]
                                        self._log(f"[GAP] {code} 60 条记录全断档，数据极度稀疏，最后有效日期: {ld}")
                                        behind.append((code, mkt))
                                    else:
                                        pass
                                else:
                                    behind.append((code, mkt))
                            else:
                                pass
                        else:
                            behind.append((code, mkt))
                except Exception:
                    behind.append((code, mkt))
        return behind

    # ── 子集增量补全（盘中"推送所需最小集合"就绪） ──

    def behind_stocks_for(self, codes, target_date: str) -> list:
        """给定代码子集中需要更新的部分 [(code, market), ...]。

        复用 _local_behind_stocks 的断档/停牌判定，只把扫描范围限制在子集内。
        断档判定已用交易日历口径（长假不再误报）；仍只作为"是否值得尝试重新下载"
        的触发条件；真正的就绪判定请用
        TdxProvider.cover_codes（交易日历口径 + 停牌豁免）。
        """
        return self._local_behind_stocks(target_date, codes=codes)

    def smart_download_subset(self, codes, target_date: str = "") -> dict:
        """只对给定股票子集做增量补全，用于盘中推送前的"最小集合"补齐。

        与 smart_download 的差别：不扫全市场、不下指数、不碰复权因子缓存。
        target_date 为空时取最近交易日（_last_trade_date，含 15:30 盘前保护）。
        与 download_full 的 start_date 只作为提示——单只下载会依据本地最后
        日期/内部断档自动收紧 actual_start（见 _download_one_full）。

        Returns:
            {"mode": "empty"|"skip"|"incremental", "target", "requested",
             "behind", "downloaded", "skipped", "failed", "ok_codes",
             "fail_codes", "still_behind", "error"}
            still_behind 为下载后复检仍落后的代码（下载器视角，含节假日伪缺口），
            仅用于日志；就绪与否一律以 cover_codes 为准。
        """
        uniq, seen = [], set()
        for c in (codes or []):
            cd = str(c or "").strip()
            if cd and cd not in seen:
                seen.add(cd)
                uniq.append(cd)

        target = target_date or _last_trade_date()
        if not uniq:
            return {"mode": "empty", "target": target, "requested": 0,
                    "behind": 0, "downloaded": 0, "skipped": 0, "failed": 0,
                    "ok_codes": [], "fail_codes": [], "still_behind": [],
                    "error": None}

        behind = self.behind_stocks_for(uniq, target)
        if not behind:
            self._log(f"[子集补全] {len(uniq)} 只均已覆盖 {target}，无需下载")
            return {"mode": "skip", "target": target, "requested": len(uniq),
                    "behind": 0, "downloaded": 0, "skipped": len(uniq),
                    "failed": 0, "ok_codes": [], "fail_codes": [],
                    "still_behind": [], "error": None}

        self._log(f"[子集补全] {len(behind)}/{len(uniq)} 只需补到 {target}")
        result = self.download_full(target, target,
                                    stock_list=behind, honor_skip=True)
        result = result if isinstance(result, dict) else {}
        err = result.get("error")
        # 无论成功/失败都如实复检：失败时仍把“确实还落后”的代码报出去，
        # 不能用空列表掩盖未补齐的事实（调用方以 cover_codes 做最终判定）。
        still = [c for c, _m in self.behind_stocks_for(uniq, target)]
        if still:
            self._log(f"[子集补全] 仍有 {len(still)} 只未覆盖 {target}"
                      f"（停牌或数据源缺口，就绪判定以 cover_codes 为准）")
        return {
            "mode": "incremental",
            "target": target,
            "requested": len(uniq),
            "behind": len(behind),
            "downloaded": int(result.get("success", 0) or 0),
            "skipped": int(result.get("skipped", 0) or 0),
            "failed": int(result.get("failed", 0) or 0),
            "ok_codes": list(result.get("ok_codes", []) or []),
            "fail_codes": list(result.get("fail_codes", []) or []),
            "still_behind": still,
            "error": err,
        }

# ── 复权因子预缓存 ──

    def _detect_xdxr_event_date(self, code: str, window: int = 20) -> Optional[str]:
        """依据本地原始日线检测近期疑似除权跳变，返回最新一次跳变的交易日(YYYYMMDD)或 None。

        相邻收盘跳变超过涨跌停幅度即视为疑似除权/送转。返回日期用于和因子缓存
        的核对时间比较：同一跳变已被服务器核对过就不再重复下载。
        """
        existing = _read_day_file(_day_path(self.data_dir, code))
        if not existing:
            return None
        dates = sorted(existing.keys())
        if len(dates) < 2:
            return None
        tail = dates[-window:]
        limit = 0.20 if code.startswith(("30", "68")) else 0.10
        closes = [_DAY_STRUCT.unpack(existing[d])[4] for d in tail]
        latest_jump = None
        for i in range(1, len(closes)):
            if closes[i - 1] <= 0 or closes[i] <= 0:
                continue
            if abs(closes[i] / closes[i - 1] - 1) >= limit * 1.05:
                latest_jump = tail[i]
        return latest_jump

    def precache_adjust_factors(self, stock_list: list = None) -> dict:
        """预缓存复权因子：只对缺失缓存或检测到近期除权事件的股票下载。

        stock_list 为 None（数据已最新）时不扫描全市场，直接返回。
        """
        xdxr_dir = os.path.join(self.data_dir, "xdxr")
        os.makedirs(xdxr_dir, exist_ok=True)

        if stock_list is None:
            self._log("复权因子: 本轮无新增日线，跳过因子刷新")
            return {"total": 0, "downloaded": 0, "skipped": 0, "failed": 0}

        all_codes = []
        for item in stock_list:
            if isinstance(item, str):
                code, market = item, 0 if item.startswith(("00", "30")) else 1
            else:
                code, market = item[0], item[1]
            if _is_a_share(code):
                all_codes.append((code, market))
        if not all_codes:
            return {"total": 0, "downloaded": 0, "skipped": 0, "failed": 0}

        need = []
        for code, market in all_codes:
            cf = os.path.join(xdxr_dir, f"{code}.json")
            if not os.path.exists(cf):
                need.append((code, market, False))
                continue
            ev_date = self._detect_xdxr_event_date(code)
            if ev_date is None:
                continue
            checked_date = ""
            try:
                with open(cf, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                upd = cached.get("_updated", 0) or 0
                if upd > 0:
                    checked_date = datetime.fromtimestamp(upd).strftime("%Y%m%d")
            except Exception:
                pass
            # 该跳变日晚于上次服务器核对时间 → 强制复核一次（跳变本身已核对过则跳过，
            # 避免“同一疑似除权”在每次维护里反复下载）
            if checked_date and checked_date >= ev_date:
                continue
            need.append((code, market, True))

        skipped = len(all_codes) - len(need)
        if not need:
            self._log(f"复权因子: 本轮 {len(all_codes)} 只无需下载（缓存齐全且无新疑似除权跳变），跳过因子刷新")
            return {"total": len(all_codes), "downloaded": 0, "skipped": skipped, "failed": 0}

        self._log(f"复权因子: 需下载 {len(need)} 只（缺失缓存/新疑似除权跳变）, 跳过 {skipped} 只")
        self.on_progress(0, len(need))

        downloaded = 0
        failed = 0
        try:
            from data.adjuster import Adjuster
            adjuster = Adjuster(self.data_dir)
        except Exception:
            self._log("复权因子: 复权引擎不可用，跳过")
            return {"total": len(all_codes), "downloaded": 0, "skipped": skipped, "failed": len(need)}

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _dl_one(item):
            code, _market, force = item
            if self._stop.is_set():
                return (code, "fail")
            ok = adjuster.precache_factor(code, force=force)
            return (code, "ok" if ok else "fail")

        done = 0
        pool = ThreadPoolExecutor(max_workers=self.num_workers)
        try:
            futures = {pool.submit(_dl_one, item): item[0] for item in need}
            for f in as_completed(futures):
                if self._stop.is_set():
                    break
                try:
                    code, status = f.result()
                    if status == "ok":
                        downloaded += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
                done += 1
                if done % 200 == 0 or done == len(need):
                    pct = done * 100 // len(need)
                    self._log(f"复权因子: {done}/{len(need)} ({pct}%) 成功{downloaded} 失败{failed}")
                self.on_progress(done, len(need))
        finally:
            # 停止也要等排空：在途 _dl_one 会写 xdxr/*.json，提前返回会让调用方
            # 释放全局下载占用、与新会话并发写同一数据目录。
            pool.shutdown(wait=True, cancel_futures=True)

        self._log(f"复权因子完成: 成功{downloaded} 失败{failed} 跳过{skipped}")
        return {"total": len(all_codes), "downloaded": downloaded, "skipped": skipped, "failed": failed}

    # ── 停牌检查 ──


    # ── 下载后轻量验证 ──

    def verify_download(self, stock_list: list, target_date: str, scan_info: dict = None) -> dict:
        """下载后轻量验证：只读末尾一条记录确认覆盖到目标日。
        传入 scan_info（scan_local 的结果）可复用已扫描的目标日，避免重复扫盘。
        返回 {"verified": int, "still_behind": int, "behind_codes": [...]}
        """
        if scan_info:
            target_date = target_date or scan_info.get("target") or ""
        if not stock_list or not target_date:
            return {"verified": 0, "still_behind": 0, "behind_codes": []}

        verified = 0
        behind_codes = []
        for item in stock_list:
            # 兼容纯 code 字符串（worker 传 ok_codes）与 (code, market) 元组
            code = item if isinstance(item, str) else item[0]
            mkt = "sh" if code.startswith(("60", "68")) else "sz"
            fpath = os.path.join(self.data_dir, "vipdoc", mkt, "lday", f"{mkt}{code}.day")
            if not os.path.exists(fpath):
                behind_codes.append(code)
                continue
            try:
                with open(fpath, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    fsize = fh.tell()
                    n = min(15, fsize // 32)
                    if n < 1:
                        behind_codes.append(code)
                        continue
                    fh.seek(-n * 32, os.SEEK_END)
                    buf = fh.read(n * 32)
                dates = [str(_DAY_STRUCT.unpack(buf[i * 32:(i + 1) * 32])[0])
                         for i in range(n)]
                if dates[-1] < target_date or _collect_gap_weekdays(dates):
                    behind_codes.append(code)
                else:
                    verified += 1
            except Exception:
                behind_codes.append(code)

        still_behind = len(behind_codes)
        if still_behind == 0:
            self._log("[验证] {} 只全部覆盖到 {}".format(verified, target_date))
        else:
            self._log("[验证] {} 只通过, {} 只仍未覆盖到 {}: {}".format(
                verified, still_behind, target_date,
                ", ".join(behind_codes[:10]) + ("..." + str(still_behind) + "只" if still_behind > 10 else "")))

        return {"verified": verified, "still_behind": still_behind, "behind_codes": behind_codes}
    def _check_suspension(self, code: str, dates: list) -> bool:
        """检查断档是否都在停牌豁免冷却期内；超期缺口允许重试自愈。"""
        missing = _collect_gap_weekdays(dates)
        if not missing:
            return True  # 无断档
        slist = _load_suspension_list(self.data_dir)
        code_susp = slist.get(code, {})
        cutoff = time.time() - _SUSPENSION_RETRY_S
        return all(
            isinstance(code_susp.get(d), (int, float)) and code_susp.get(d) >= cutoff
            for d in missing
        )

    def _record_suspension_gaps(self, codes: list, target_date: str):
        """下载后仍存在的断档写入停牌豁免（带时间戳，3 天后可重试）。"""
        slist = _load_suspension_list(self.data_dir)
        newly = 0
        for code, mkt in codes:
            fpath = _day_path(self.data_dir, code)
            existing = _read_day_file(fpath)
            if not existing:
                continue
            dates = sorted(existing.keys())
            if not dates or dates[-1] < target_date:
                continue
            tail = dates[-15:]
            missing = _collect_gap_weekdays(tail)
            if missing:
                scode = slist.setdefault(code, {})
                for d in missing:
                    scode[d] = time.time()
                newly += len(missing)
        if newly:
            _save_suspension_list(self.data_dir, slist)
            self._log("suspension: %d stocks, %d unfillable dates recorded" % (len(codes), newly))

    def _record_last_date_suspension(self, codes: list, target_date: str):
        """重试仍无数据的股票（长期停牌/退市）：把最后一条记录到目标日之间缺失的
        交易日写进停牌豁免（3 天后可重试），免得每次维护反复重试同一批。
        """
        slist = _load_suspension_list(self.data_dir)
        now = time.time()
        saved = 0
        for code in codes or ():
            try:
                existing = _read_day_file(_day_path(self.data_dir, code))
                if not existing:
                    continue
                last = sorted(existing.keys())[-1]
                if last >= target_date:
                    continue
                missing = _collect_gap_weekdays([last, target_date])
                if not missing:
                    continue
                scode = slist.setdefault(code, {})
                for d in missing:
                    scode[d] = now
                saved += 1
            except Exception:
                continue
        if saved:
            _save_suspension_list(self.data_dir, slist)
            self._log("停牌豁免: %d 只长期无数据股票已记录（%d 天内不再重试）"
                      % (saved, _SUSPENSION_RETRY_S // 86400))

    # ── 校验 ──

    def validate(self, target_date: str) -> dict:
        """校验本地数据是否覆盖到目标日期。"""
        info = self.scan_local()
        ok = info["latest"] >= target_date if info["latest"] != "无数据" else False
        return {
            "ok": ok,
            "total": info["total"],
            "latest": info["latest"],
            "target": target_date,
        }


# ═══════════════════════════════════════════════
# Qt 包装器（给 DataDialog 用）
# ═══════════════════════════════════════════════

try:
    from PyQt5.QtCore import QThread, pyqtSignal

    class DownloadWorker(QThread):
        """Qt 线程包装器，供 DataDialog 使用。

        mode="smart": 扫描本地 → 检测缺口 → 精确补缺
        mode="full":  按指定日期范围全量下载
        """

        sig_progress = pyqtSignal(int, int, str)  # cur, total, code
        sig_log = pyqtSignal(str)
        sig_finished = pyqtSignal(dict)
        sig_scan_done = pyqtSignal(dict)           # 扫描完成后发出统计信息

        def __init__(self, data_dir: str, start_date: str = "", end_date: str = "",
                     mode: str = "smart", audit_after_minute: bool = False,
                     source_order=None, parent=None):
            super().__init__(parent)
            self.data_dir = data_dir
            self.start_date = start_date
            self.end_date = end_date
            self.mode = mode
            self.source_order = source_order
            # 一键维护开启自动分钟线时置 True：完整性审查/去重顺延到分钟线之后
            self.audit_after_minute = audit_after_minute
        def run(self):
            if not try_acquire_download():
                self.sig_log.emit("[下载] 已有下载在进行，本次跳过")
                self.sig_finished.emit({"mode": "busy"})
                return
            self._engine = DownloadEngine(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit(m),
                on_progress=lambda c, t: self.sig_progress.emit(c, t, ""),
                **({"source_order": self.source_order}
                   if self.source_order else {}),
            )
            try:
                if self.mode in ("smart", "range"):
                    if self.mode == "range":
                        # 区间模式：按用户显式设置的区间补历史（不扫盘、不重试）
                        result = self._engine.complete_range(
                            self.start_date, self.end_date)
                        self.sig_log.emit(
                            "[下载] 区间补全: 扫描 %s 只, 成功 %s, 跳过 %s, 失败 %s, 共 %s 页"
                            % (result.get("scanned", 0), result.get("downloaded", 0),
                               result.get("skipped", 0), result.get("failed", 0),
                               result.get("pages", 0)))
                        if result.get("error"):
                            self.sig_log.emit("[下载] 区间补全: " + str(result["error"]))
                    elif self.end_date:
                        result = self._engine.smart_download(
                            self.start_date or "20180101", self.end_date)
                    else:
                        result = self._engine.smart_download(
                            self.start_date or "20180101")
                    if "scan" in result:
                        self.sig_scan_done.emit(result["scan"])
                    # 下载后自动重试失败股票（复用 smart_download 已扫描的目标日，避免重复扫盘）
                    # 区间模式不重试：历史缺口的真相来源是本地文件，重跑一次即续跑
                    fail_codes = result.get("fail_codes", []) if self.mode == "smart" else []
                    # download_full 高失败率时已经换源重试过一轮（result["retry"] 有值），
                    # 这里不再重复重试同一批，避免白跑一遍、日志出现两次「下载后检查」。
                    if fail_codes and not result.get("retry"):
                        scan = result.get("scan") or {}
                        retry = self._engine.retry_failed(
                            fail_codes, scan.get("target") or self.end_date
                        )
                        result["retry"] = retry
                        result["downloaded"] = result.get("downloaded", 0) + retry.get("retry_ok", 0)
                        result["failed"] = _retry_failure_total(retry)
                    # 缓存复权因子（只检查刚下载过的股票）
                    if not self._engine._stop.is_set():
                        self.sig_log.emit("[下载] 正在缓存复权因子...")
                        dl_codes = result.get("ok_codes", None)
                        xdxr = self._engine.precache_adjust_factors(dl_codes)
                        result["xdxr"] = xdxr
                        # 轻量验证：确认下载的股票已覆盖到目标日（复用扫描结果）
                        if dl_codes:
                            # 区间模式没有扫描结果，用区间末日当目标日
                            self._engine.verify_download(
                                dl_codes,
                                self.end_date if self.mode == "range" else "",
                                scan_info=result.get("scan") or {})
                    # 补全上证指数日线（贪恐指数大盘保护用）
                    if not self._engine._stop.is_set():
                        idx_r = self._engine.download_index()
                        # 三期：额外指数（沪深300 / 中证1000）——RiskAppetite 因子用。
                        # 测试替身可能没有这个方法，缺失即跳过（等价于旧行为）。
                        _extra = getattr(self._engine, "download_extra_indices", None)
                        if callable(_extra):
                            result["index_extra"] = _extra()
                        result["index"] = idx_r
                    if self.audit_after_minute:
                        result["audit_after_minute"] = True
                    else:
                        result = self._post_download_audit(result)
                    self.sig_finished.emit(result)
                else:
                    result = self._engine.download_full(self.start_date, self.end_date)
                    dl_codes = result.get("ok_codes", None)
                    xdxr = {}
                    # 已请求停止：不再补复权因子与验证（与 smart 分支同一口径）
                    if not self._engine._stop.is_set():
                        xdxr = self._engine.precache_adjust_factors(dl_codes)
                        # 轻量验证
                        self._engine.verify_download(dl_codes, self.end_date)
                    # 补全上证指数日线
                    idx_extra = {}
                    if not self._engine._stop.is_set():
                        idx_r = self._engine.download_index()
                        # 三期：额外指数（沪深300 / 中证1000）——RiskAppetite 因子用；
                        # 测试替身可能没有这个方法，缺失即跳过（等价于旧行为）
                        _extra = getattr(self._engine, "download_extra_indices", None)
                        if callable(_extra):
                            idx_extra = _extra() or {}
                    out = {
                        "downloaded": result["success"],
                        "skipped": result["skipped"],
                        "failed": result["failed"],
                        "xdxr": xdxr,
                        "index_extra": idx_extra,
                    }
                    if self.audit_after_minute:
                        out["audit_after_minute"] = True
                    else:
                        out = self._post_download_audit(out)
                    self.sig_finished.emit(out)
            except Exception as e:
                self.sig_log.emit(f"下载异常: {e}")
                self.sig_finished.emit({"failed": -1})
            finally:
                release_download()

        def _post_download_audit(self, result):
            """下载后审查与去重，并写入健康台账。"""
            if self._engine is not None and self._engine._stop.is_set():
                return result
            try:
                from engine.data_health import run_post_download_audit
                from engine.scheduler import minute_periods_setting
                self.sig_log.emit("[下载] 下载完成，开始完整性审查与去重...")
                audit = run_post_download_audit(
                    self.data_dir, on_log=lambda m: self.sig_log.emit(m),
                    minute_periods=minute_periods_setting())
                result["audit"] = {
                    "summary": audit["report"].summary(),
                    "dedupe": audit["dedupe"],
                }
                dedupe = audit["dedupe"]
                if dedupe.get("rewritten") or dedupe.get("duplicates_removed"):
                    self.sig_log.emit(
                        "[下载] 去重: 扫描 %d，重写 %d，清除重复 %d，错误 %d"
                        % (dedupe.get("scanned", 0), dedupe.get("rewritten", 0),
                           dedupe.get("duplicates_removed", 0), dedupe.get("errors", 0)))
                self.sig_log.emit("[下载] 审查完成: %s" % audit["report"].summary().replace("\n", " | "))
            except Exception as e:
                self.sig_log.emit(f"[下载] 审查异常: {e}")
            return result

        def abort(self):
            if hasattr(self, '_engine') and self._engine is not None:
                self._engine.abort()

except ImportError:
    DownloadWorker = None  # type: ignore
