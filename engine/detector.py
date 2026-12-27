# -*- coding: utf-8 -*-
"""
数据源连接检测引擎 — 纯 Python，零 Qt 依赖。

架构:
    DetectionEngine (QObject)
    ├── register(name, display, check_fn)  注册检测源
    ├── check_all()  → {name: SourceStatus} 手动全检
    ├── check_one(name) → SourceStatus      单源检测
    ├── snapshot()   → {name: SourceStatus} 只读快照，不发射信号
    │
    └── signals:
        status_changed(dict)  → UI 更新指示灯
        check_started()       → 检测开始
        check_finished(dict)  → 检测完成

检测策略（轻量，不复用下载器 DataSource 连接）:
    mootdx:   socket 可达 + pytdx 取一根日线（端口开着但不供数不算已连接）
    pytdx:    TdxHq_API.connect → get_security_bars 取一根日线 → disconnect
    tushare:  (预留) HTTP ping

判定口径：以「能真的取到一根日线」为准。仅按 TCP 连通判定会把僵尸机（端口开放但
不供数）报成已连接，指示灯假绿而下载器却取不到 K 线，误导排障。

扩展方式:
    engine = DetectionEngine()
    engine.register("mootdx", "mootdx", check_fn=my_mootdx_checker)
    # UI 自动新增指示灯
"""

import time
import socket
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, Optional

from PyQt5.QtCore import QObject, pyqtSignal


# ═══════════════════════════════════════════════
# 内置 TDX IP
# ═══════════════════════════════════════════════

_BUILTIN_IPS = [
    ("180.153.18.170", 7709),
    ("180.153.18.172", 80),
    ("115.238.56.198", 7709),
    ("218.75.126.9", 7709),
    ("60.191.117.167", 7709),
    ("60.12.136.250", 7709),
    ("115.238.90.165", 7709),
]

_MAX_PROBE_HOSTS = 40   # 单次检测最多尝试的服务器数（候选池可达上百台）
_PROBE_WORKERS = 8      # 探测并发度：僵尸机要耗满一次超时，串行会拖到分钟级
_CHECK_BUDGET_S = 40.0  # 单个数据源检测的整体预算（秒）


def _resolve_ips():
    """获取 TDX 服务器 IP 列表（服务器池候选 → 本地扫描 → 内置兜底）。"""
    ips = []
    # 先用下载器实际使用的服务器池候选，保证指示灯与实际下载可用性同源
    try:
        from engine.tdx_server_pool import get_pool
        ips = list(get_pool().get_candidates())
    except Exception:
        ips = []
    # 尝试从 downloader 导入 scan_tdx_ips
    try:
        from engine.downloader import scan_tdx_ips
        local = scan_tdx_ips()
        for item in local:
            if item not in ips:
                ips.append(item)
    except Exception:
        pass
    return ips if ips else list(_BUILTIN_IPS)


def _probe_security_bars(ip: str, port: int, timeout: float = 5.0) -> Optional[bool]:
    """取一根日线验证该服务器真的供数；None 表示本机无 pytdx、无法判定。"""
    try:
        from pytdx.hq import TdxHq_API
    except Exception:
        return None
    api = TdxHq_API()
    try:
        if not api.connect(ip, port, time_out=timeout):
            return False
        return bool(api.get_security_bars(9, 1, "600000", 0, 1))
    except Exception:
        return False
    finally:
        try:
            api.disconnect()
        except Exception:
            pass


def _probe_first_available(serve, ips, limit: int = _MAX_PROBE_HOSTS):
    """并发探测候选服务器，尽早拿到第一台「能取到日线」的机器。

    serve(ip, port) -> (serves_data, reachable, latency_ms)
    返回 (best, reachable_ip)：
        best         = (ip, port, latency_ms)，第一台供数正常的服务器；全失败为 None
        reachable_ip = 第一台 TCP 可达的服务器，用于区分「全部不可达」与「可达但不供数」

    必须并发：候选池可达上百台，僵尸机每台要耗满一次连接 + 取数超时（约 4s），
    串行探测会拖到分钟级；并发 + 命中即返回可压回秒级。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    hosts = [(h[0], h[1]) for h in list(ips)[:limit]]
    if not hosts:
        return None, None
    executor = ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(hosts)))
    try:
        futures = {executor.submit(serve, ip, port): (ip, port) for ip, port in hosts}
        reachable_ip = None
        for fut in as_completed(futures):
            try:
                serves, reachable, lat = fut.result()
            except Exception:
                continue
            ip, port = futures[fut]
            if reachable and reachable_ip is None:
                reachable_ip = ip
            if serves:
                return (ip, port, lat), reachable_ip
        return None, reachable_ip
    finally:
        # 命中即退避：不等剩余探测线程跑完，避免被慢超时拖住
        executor.shutdown(wait=False, cancel_futures=True)


def _mootdx_serve(ip: str, port: int):
    """mootdx 可用性判定：TCP 可达 + 能取到一根日线。"""
    t0 = time.perf_counter()
    try:
        s = socket.create_connection((ip, port), timeout=5)
        s.close()
    except Exception:
        return False, False, 0.0
    lat = (time.perf_counter() - t0) * 1000
    verified = _probe_security_bars(ip, port)
    # None = 本机无 pytdx、无法验证 → 退化为 TCP 可达即视为可用，避免误报失败
    return (verified is None or bool(verified)), True, lat


def _pytdx_serve(ip: str, port: int):
    """pytdx 可用性判定：API 连接 + 取一根日线。

    用 get_security_bars 而不是 get_security_count 验证：僵尸机的 count 照样有值
    （实测 27928），只有真的返回 K 线才算可用。
    """
    try:
        from pytdx.hq import TdxHq_API
    except Exception:
        return False, False, 0.0
    api = TdxHq_API()
    t0 = time.perf_counter()
    try:
        if not api.connect(ip, port, time_out=5):
            return False, False, 0.0
        lat = (time.perf_counter() - t0) * 1000
        return bool(api.get_security_bars(9, 1, "600000", 0, 1)), True, lat
    except Exception:
        return False, False, 0.0
    finally:
        try:
            api.disconnect()
        except Exception:
            pass


# ═══════════════════════════════════════════════
# 状态数据类
# ═══════════════════════════════════════════════

@dataclass
class SourceStatus:
    name: str = ""
    display: str = ""
    state: str = "unknown"    # "connected" | "failed" | "unknown"
    latency_ms: float = 0.0
    checked_at: str = ""
    error: str = ""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ═══════════════════════════════════════════════
# 内置检测函数
# ═══════════════════════════════════════════════

def check_mootdx(ips: list = None) -> SourceStatus:
    """mootdx 轻量检测：socket 可达 + 能取到一根日线。

    只判 TCP 会把「端口开放但不供数」的僵尸机报成已连接，指示灯假绿而下载器
    取不到 K 线。这里以能否取到日线为准；本机没装 pytdx 无法验证时退化为
    TCP 可达即视为已连接。
    """
    if ips is None:
        ips = _resolve_ips()
    best, reachable = _probe_first_available(_mootdx_serve, ips)
    if best is not None:
        return SourceStatus(
            name="mootdx", display="mootdx", state="connected",
            latency_ms=round(best[2], 1), checked_at=_now()
        )
    if reachable:
        return SourceStatus(
            name="mootdx", display="mootdx", state="failed",
            latency_ms=0, checked_at=_now(),
            error=f"服务器 {reachable} 端口可达但不返回数据"
        )
    return SourceStatus(
        name="mootdx", display="mootdx", state="failed",
        latency_ms=0, checked_at=_now(), error="所有 IP 不可达"
    )


def check_pytdx(ips: list = None) -> SourceStatus:
    """pytdx 轻量检测：API 连接 → 取一根日线验证 → 断开。"""
    if ips is None:
        ips = _resolve_ips()
    try:
        from pytdx.hq import TdxHq_API  # noqa: F401  仅探测依赖是否安装
    except ImportError:
        return SourceStatus(
            name="pytdx", display="pytdx", state="failed",
            latency_ms=0, checked_at=_now(), error="pytdx 未安装"
        )
    best, reachable = _probe_first_available(_pytdx_serve, ips)
    if best is not None:
        return SourceStatus(
            name="pytdx", display="pytdx", state="connected",
            latency_ms=round(best[2], 1), checked_at=_now()
        )
    if reachable:
        return SourceStatus(
            name="pytdx", display="pytdx", state="failed",
            latency_ms=0, checked_at=_now(),
            error=f"服务器 {reachable} 端口可达但不返回数据"
        )
    return SourceStatus(
        name="pytdx", display="pytdx", state="failed",
        latency_ms=0, checked_at=_now(), error="所有 IP 不可达"
    )


def check_eltdx(ips: list = None) -> SourceStatus:
    """eltdx 检测：MAC 协议通道连接 → 取一根日线验证。"""
    if ips is None:
        ips = _resolve_ips()
    try:
        from eltdx import TdxClient  # noqa: F401
    except ImportError:
        return SourceStatus(
            name="eltdx", display="eltdx", state="failed",
            latency_ms=0, checked_at=_now(), error="eltdx 未安装"
        )
    hosts = [f"{ip}:{port}" for ip, port in ips if ip and port]
    t0 = time.perf_counter()
    try:
        client = TdxClient.from_hosts(hosts, timeout=6, probe_hosts=True)
        series = client.bars.get("sh600000", period="day", count=1)
        if series is not None and getattr(series, "bars", None):
            lat = (time.perf_counter() - t0) * 1000
            try:
                client.close()
            except Exception:
                pass
            return SourceStatus(
                name="eltdx", display="eltdx", state="connected",
                latency_ms=round(lat, 1), checked_at=_now()
            )
        try:
            client.close()
        except Exception:
            pass
        return SourceStatus(
            name="eltdx", display="eltdx", state="failed",
            latency_ms=0, checked_at=_now(),
            error="服务器可达但不返回 K 线"
        )
    except Exception as e:
        return SourceStatus(
            name="eltdx", display="eltdx", state="failed",
            latency_ms=0, checked_at=_now(), error=f"连接失败: {e}"
        )


# ═══════════════════════════════════════════════
# 检测引擎
# ═══════════════════════════════════════════════

class DetectionEngine(QObject):
    """数据源连接检测引擎。

    使用方式:
        engine = DetectionEngine()
        engine.register("mootdx", "mootdx", lambda: check_mootdx())
        engine.register("pytdx", "pytdx", lambda: check_pytdx())
        engine.register("eltdx", "eltdx", lambda: check_eltdx())
        engine.check_all()               # 手动全量检测
        engine.snapshot()                # 只读快照
        engine.status_changed.connect(ui_handler)  # 监听状态变化
    """

    status_changed = pyqtSignal(dict)    # {name: SourceStatus}
    check_started = pyqtSignal()
    check_finished = pyqtSignal(dict)    # {name: SourceStatus}

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._sources: Dict[str, dict] = {}      # name → {display, check_fn}
        self._status: Dict[str, SourceStatus] = {}
        self._lock = threading.Lock()

    # ── 注册 ──

    def register(self, name: str, display: str, check_fn: Callable[[], SourceStatus]):
        """注册检测源。check_fn 无参数，返回 SourceStatus。"""
        self._sources[name] = {"display": display, "check_fn": check_fn}
        self._status[name] = SourceStatus(name=name, display=display, state="unknown")

    # ── 检测 ──

    def check_all(self):
        """全量检测（调用线程执行，发射信号）。"""
        self.check_started.emit()
        results = {}
        for name, info in self._sources.items():
            try:
                st = self._check_bounded(name, info)
            except Exception as e:
                st = SourceStatus(
                    name=name, display=info["display"], state="failed",
                    latency_ms=0, checked_at=_now(), error=str(e)
                )
            with self._lock:
                self._status[name] = st
            results[name] = st
        self.status_changed.emit(results)
        self.check_finished.emit(results)

    def check_one(self, name: str) -> Optional[SourceStatus]:
        """单源检测。"""
        info = self._sources.get(name)
        if not info:
            return None
        try:
            st = self._check_bounded(name, info)
        except Exception as e:
            st = SourceStatus(
                name=name, display=info["display"], state="failed",
                latency_ms=0, checked_at=_now(), error=str(e)
            )
        with self._lock:
            self._status[name] = st
        self.status_changed.emit({name: st})
        return st

    def _check_bounded(self, name: str, info: dict):
        """单源检测带时间预算：超时按失败上报，不让「检测中」永远挂着。

        为什么需要：僵尸服务器要耗满一次连接/取数超时；检测调用没有统一超时，
        一旦卡住，调用方的 _src_detect_running 标记就永远复位不了——界面上的
        「检测」按钮会永久停在「检测中...」。超时后底层线程仍在后台自行结束
        （daemon），调用方只按失败继续。
        """
        try:
            from engine.conn_manager import run_bounded
        except Exception:
            return info["check_fn"]()
        done, value = run_bounded(info["check_fn"], _CHECK_BUDGET_S)
        if not done:
            return SourceStatus(
                name=name, display=info["display"], state="failed",
                latency_ms=0, checked_at=_now(),
                error=f"检测超时（超过 {int(_CHECK_BUDGET_S)} 秒未返回，按失败处理）",
            )
        return value

    # ── 查询 ──

    def snapshot(self) -> Dict[str, SourceStatus]:
        """只读快照，不触发检测，不发射信号。"""
        with self._lock:
            return dict(self._status)

    def registered_names(self):
        """返回已注册的源名称列表（保持注册顺序）。"""
        return list(self._sources.keys())

    def refresh_ips(self):
        """强制重新扫描 TDX IP 列表（本地安装 + 注册表）。"""
        return _resolve_ips()

    def check_all_with_retry(self):
        """全量检测（界面「启动/唤醒/定时/手动」统一入口）。

        历史实现是「全部失败就把所有源再跑一遍」。但每个 check 内部本来就会
        重新解析候选 IP（_resolve_ips()），这里的 `_resolve_ips.cache_clear()`
        也不存在（该函数没有 lru_cache），所以第二轮只是把同样的探测重做一遍：
        断网机器上白白把「检测中」的时间翻倍。改为单轮，失败即如实上报。
        """
        self.check_started.emit()
        results = {}
        for name, info in self._sources.items():
            try:
                st = self._check_bounded(name, info)
            except Exception as e:
                st = SourceStatus(
                    name=name, display=info["display"], state="failed",
                    latency_ms=0, checked_at=_now(), error=str(e)
                )
            with self._lock:
                self._status[name] = st
            results[name] = st

        self.status_changed.emit(results)
        self.check_finished.emit(results)
