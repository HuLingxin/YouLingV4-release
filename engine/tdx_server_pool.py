# -*- coding: utf-8 -*-
"""TDX 服务器池：连通性测试、延迟排序、失败冷却（仅会话内，不落盘）、自动轮换。

用法：
    pool = TdxServerPool("data/tdx_servers.json")
    ip, port = pool.get_server()
    try:
        api.connect(ip, port)
    except Exception:
        pool.mark_failed()

设计说明：冷却仅会话内有效（不落盘，重启/刷新/探测成功即重置），换网络或换地点后旧坏记录不生效；会话内连续失败达阈值才长冷却，避免反复连接死服务器拖慢下载。不设永久拉黑。

探测口径：以「能否真的取到一根日线」为准，而不是 TCP 能连。公开行情服务器里存在
「端口开放但不供数」的僵尸机，只按 TCP 判活会把它们排到最前，下载器反复选中却取不到
K 线（表现为「所有数据源连接失败」）。全池都不供数时保留 TCP 排序（安全阀），不把整池判死。

设计原则：仅 stdlib + json；pytdx 只用于可选的「供数验证 + 候选来源」，缺失时退化为纯 TCP 探测。
"""
import json
import os
import socket
import threading
import time
from threading import Lock
from typing import List, Optional, Tuple


# ── 内置默认 IP 列表（公开 TDX 行情服务器）────────────────────────
_DEFAULT_SERVERS = [
    # 主力行情服务器
    {"ip": "180.153.18.170", "port": 7709, "source": "default"},
    {"ip": "180.153.18.172", "port": 80,    "source": "default"},
    {"ip": "115.238.56.198",  "port": 7709, "source": "default"},
    {"ip": "218.75.126.9",    "port": 7709, "source": "default"},
    {"ip": "60.191.117.167",  "port": 7709, "source": "default"},
    {"ip": "119.147.212.81",  "port": 7709, "source": "default"},
    {"ip": "124.160.88.183",  "port": 7709, "source": "default"},
    # 电信/联通多线路
    {"ip": "218.108.98.244",  "port": 7709, "source": "default"},
    {"ip": "222.73.139.20",   "port": 7709, "source": "default"},
    {"ip": "183.60.224.42",   "port": 7709, "source": "default"},
    {"ip": "14.215.128.18",   "port": 7709, "source": "default"},
    {"ip": "61.152.249.56",   "port": 7709, "source": "default"},
    {"ip": "47.106.128.85",   "port": 7709, "source": "default"},
    {"ip": "120.76.152.3",    "port": 7709, "source": "default"},
    {"ip": "112.74.48.98",    "port": 7709, "source": "default"},
    # 备用
    {"ip": "47.92.127.106",   "port": 7709, "source": "default"},
    {"ip": "120.24.80.172",   "port": 7709, "source": "default"},
    {"ip": "39.98.234.173",   "port": 7709, "source": "default"},
    {"ip": "39.107.100.247",  "port": 7709, "source": "default"},
    {"ip": "8.130.116.125",   "port": 7709, "source": "default"},
]


def _pytdx_hosts() -> List[Tuple[str, int, str]]:
    """pytdx 自带的公开行情服务器列表（候选来源：官方列表比内置兜底更新）。

    公开服务器会不定期下线/换机，只靠内置静态列表会整批失效；这里把 pytdx 维护的
    列表并进池，坏机器由「供数验证」自然排到最后，好机器自动顶上来。
    """
    try:
        from pytdx.config.hosts import hq_hosts
    except Exception:
        return []
    out: List[Tuple[str, int, str]] = []
    for entry in hq_hosts:
        try:
            ip, port = str(entry[1]), int(entry[2])
        except Exception:
            continue
        if ip and port:
            out.append((ip, port, "pytdx"))
    return out


def _default_config_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "tdx_servers.json")


class TdxServerPool:
    """TDX 服务器连接池。

    - 启动时加载 data/tdx_servers.json（不存在时用内置默认列表自动创建）
    - get_server() 返回延迟最低的可用服务器
    - mark_failed() 标记当前服务器不可用，进入冷却期
    - refresh() 重新测试全部服务器
    """

    def __init__(self, config_path: str = "", extra_hosts=None):
        self._config_path = config_path or _default_config_path()
        self._lock = Lock()
        self._servers: list = []       # [{ip, port, source, latency_ms, failures, cooldown_until}]
        self._current: Optional[dict] = None
        self._last_issued: Optional[dict] = None  # 最近一次 get_server 发出
        self._preferred = None    # 上次成功节点 (ip, port)，跨重启优先
        self._probe_done = threading.Event()
        self._cooldown_s = 300  # 默认 5 分钟
        # 失败冷却仅会话内有效：不落盘、重启即重置，换网络/换地点后立即恢复（不永久拉黑）
        self._blacklist_threshold = 5    # 累计失败达阈值 → 长冷却（会话内不再主动重试）
        self._max_cooldown_s = 86400     # 冷却上限 24h：重启/刷新/探测成功即重置
        self._load_or_create()
        self._merge_hosts(extra_hosts or [])
        # 首次连通性探测放后台线程，避免 get_pool() 初始化阻塞扫描线程
        threading.Thread(target=self._test_all, daemon=True, name="tdx-pool-probe").start()

    def preferred(self):
        return self._preferred

    def ensure_ready(self, timeout_s: float = 8.0) -> bool:
        """等待首次探测；若无候选则重新发现并探测。"""
        self._probe_done.wait(timeout_s)
        if not self.get_candidates():
            self.refresh(discover=True)
            self._probe_done.wait(timeout_s)
        return bool(self.get_candidates())

    def discover_hosts(self) -> int:
        """合并公开/本地/已保存节点，只补不删。"""
        hosts = [(s["ip"], s["port"], s.get("source", "default"))
                 for s in _DEFAULT_SERVERS]
        hosts += _pytdx_hosts()
        return self._merge_hosts(hosts)

    def _merge_hosts(self, hosts) -> int:
        """并入外部候选服务器（按 ip:port 去重，只补不删），返回新增数量。"""
        with self._lock:
            known = {(s["ip"], s["port"]) for s in self._servers}
            added = 0
            for item in hosts:
                try:
                    ip, port = str(item[0]), int(item[1])
                    source = str(item[2]) if len(item) > 2 else "extra"
                except Exception:
                    continue
                if not ip or (ip, port) in known:
                    continue
                self._servers.append({"ip": ip, "port": port, "source": source,
                                      "failures": 0, "cooldown_until": 0})
                known.add((ip, port))
                added += 1
        if added:
            self._save()
        return added

    # ── 公共 API ──

    def get_server(self) -> Tuple[str, int]:
        """返回 (ip, port)。若当前服务器不可用则自动轮换。"""
        with self._lock:
            now = time.time()
            # 若当前服务器仍在冷却期，或为 None，轮换
            if self._current and self._current.get("cooldown_until", 0) > now:
                self._current = None
            if self._current is None:
                self._current = self._pick_best(now)
            if self._current is None:
                # 全部冷却中 → 强制取第一个
                self._current = self._servers[0] if self._servers else {"ip": "180.153.18.170", "port": 7709}
            self._last_issued = self._current
            return (self._current["ip"], self._current["port"])

    def get_candidates(self, preferred_first: bool = True) -> List[Tuple[str, int]]:
        """返回可用候选：首选成功节点第一，其次供数正常/低延迟；全冷却时回退全列表。"""
        with self._lock:
            now = time.time()
            cooled = [s for s in self._servers if s.get("cooldown_until", 0) > now]
            alive = [s for s in self._servers if s not in cooled]
            if not alive:
                alive = list(self._servers)
            alive.sort(key=lambda s: (
                preferred_first and (s["ip"], s["port"]) != self._preferred,
                s.get("data_ok") is not True,
                s.get("latency_ms") is None,
                s.get("latency_ms", 9999),
            ))
            return [(s["ip"], s["port"]) for s in alive]

    def mark_failed(self, ip: Optional[str] = None, port: Optional[int] = None):
        """标记服务器连接失败，进入冷却。

        指定 (ip, port) 时标记对应服务器；不传时标记当前选中服务器（原行为）。
        """
        with self._lock:
            target = None
            if ip is not None:
                for s in self._servers:
                    if s["ip"] == ip and (port is None or s["port"] == port):
                        target = s
                        break
                if target is None:
                    return  # 未知服务器，忽略
            else:
                target = self._current or self._last_issued
            if target:
                self._mark_failed_locked(target)
                if (target["ip"], target["port"]) == self._preferred:
                    self._preferred = None
        self._save()

    def _mark_failed_locked(self, target: dict):
        """持锁调用的失败标记：指数退避 + 达阈值长冷却（会话级，重启/探测成功即重置）。"""
        target["failures"] = target.get("failures", 0) + 1
        if target["failures"] >= self._blacklist_threshold:
            penalty = self._max_cooldown_s
        else:
            penalty = min(self._cooldown_s * (2 ** (target["failures"] - 1)), self._max_cooldown_s)
        target["cooldown_until"] = time.time() + penalty
        if target is self._current:
            self._current = None

    def note_empty(self, ip: Optional[str] = None, port: Optional[int] = None) -> bool:
        """按端点聚合空响应计数；达到阈值才冷却（避免多线程各自计数放大冷却）。

        返回 True 表示达到阈值（调用方应断开线程源换 IP）。
        """
        with self._lock:
            target = None
            if ip is not None:
                for s in self._servers:
                    if s["ip"] == ip and (port is None or s["port"] == port):
                        target = s
                        break
            else:
                target = self._current or self._last_issued
            if target is None:
                return False
            target["empty_hits"] = target.get("empty_hits", 0) + 1
            if target["empty_hits"] >= 3:
                target["empty_hits"] = 0
                self._mark_failed_locked(target)
                return True
            return False

    def mark_success(self, ip: Optional[str] = None, port: Optional[int] = None,
                     source: str = ""):
        """标记服务器真实连接/拉取成功：清失败与冷却、记录 last_ok（只落正面证据）。"""
        with self._lock:
            target = None
            if ip is not None:
                for s in self._servers:
                    if s["ip"] == ip and (port is None or s["port"] == port):
                        target = s
                        break
            else:
                target = self._current or self._last_issued
            if target is None:
                return
            target["failures"] = 0
            target["cooldown_until"] = 0
            target["empty_hits"] = 0
            target["data_ok"] = True
            target["last_ok"] = int(time.time())
            if source:
                target["last_ok_source"] = source
            self._preferred = (target["ip"], target["port"])
        self._save()

    def refresh(self, discover: bool = True, only_new: bool = False):
        """重新发现/测试服务器；only_new 当前保留为兼容参数。"""
        if discover:
            self.discover_hosts()
        self._test_all()
        self._save()

    @property
    def stats(self) -> List[dict]:
        """返回全部服务器状态摘要。"""
        with self._lock:
            return [{
                "ip": s["ip"], "port": s["port"],
                "latency_ms": s.get("latency_ms"),
                "failures": s.get("failures", 0),
                "in_cooldown": s.get("cooldown_until", 0) > time.time(),
                "source": s.get("source", "unknown"),
            } for s in self._servers]

    # ── 内部 ──

    def _test_all(self):
        """探测全部服务器：TCP 可达 + 能取到一根日线，按延迟排序（并发探测，有界）。"""
        # 先复制列表，探测过程不持锁，避免阻塞 get_candidates 等读者
        with self._lock:
            servers = list(self._servers)
        # 最近真实连接成功的端点优先探测（正面证据，latency 随后自然排序）
        servers.sort(key=lambda s: (s.get("last_ok", 0) or 0), reverse=True)

        def _probe(s):
            lat = self._tcp_probe(s["ip"], s["port"])
            if lat is None:
                return (s, None, False)
            return (s, lat, self._data_probe(s["ip"], s["port"]))

        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(_probe, servers))
        except Exception:
            results = [_probe(s) for s in servers]
        with self._lock:
            # 安全阀：全池都取不到数据（或本机无法判定）时保留 TCP 排序，不把整池判死
            any_data = any(data_ok is True for _s, _lat, data_ok in results)
            for s, lat, data_ok in results:
                s["data_ok"] = data_ok
                # 能连但不供数 → 排到最后，避免下载器反复选中僵机（本次探测已有可用机时才降级）
                if lat is not None and data_ok is False and any_data:
                    lat = None
                s["latency_ms"] = lat
                # 探测成功 → 清零失败计数与冷却（网络恢复后立即重新可用，无需等冷却到期）
                if lat is not None:
                    s["failures"] = 0
                    s["cooldown_until"] = 0
            self._servers.sort(key=lambda s: (
                (s["ip"], s["port"]) != self._preferred,
                s.get("data_ok") is not True,
                s.get("latency_ms") is None,
                s.get("latency_ms", 9999),
            ))
            # 重置当前选中（下次 get_server 会重新 pick）
            self._current = None
        self._probe_done.set()
        # 落盘探测结果：下次启动在第一次连接前就能按实测排序，否则 t=0 会先撞僵尸机、
        # 耗尽 20~25s 连接预算导致「所有数据源连接失败」
        self._save()

    def _pick_best(self, now: float):
        """从非冷却服务器中选延迟最低的。"""
        for s in self._servers:
            if s.get("cooldown_until", 0) <= now and s.get("latency_ms") is not None:
                return s
        return None

    @staticmethod
    def _tcp_probe(ip: str, port: int, timeout: float = 2.0) -> Optional[float]:
        """TCP connect 测延迟 (ms)，失败返回 None。"""
        try:
            t0 = time.perf_counter()
            s = socket.create_connection((ip, port), timeout=timeout)
            elapsed = (time.perf_counter() - t0) * 1000
            s.close()
            return round(elapsed, 1)
        except Exception:
            return None

    @staticmethod
    def _data_probe(ip: str, port: int, timeout: float = 3.0) -> Optional[bool]:
        """能否真的取到一根日线；None 表示本机无 pytdx、无法判定。"""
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

    def _load_or_create(self):
        try:
            if os.path.exists(self._config_path):
                with open(self._config_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict):
                    self._cooldown_s = cfg.get("cooldown_seconds", 300)
                    self._blacklist_threshold = int(cfg.get("blacklist_threshold", 5) or 5)
                    self._max_cooldown_s = int(cfg.get("max_cooldown_seconds", 86400) or 86400)
                    self._servers = cfg.get("servers", [])
                    pref = cfg.get("preferred") or None
                    if isinstance(pref, (list, tuple)) and len(pref) >= 2:
                        self._preferred = (str(pref[0]), int(pref[1]))
                    if self._servers:
                        for s in self._servers:
                            # 冷却/失败计数仅会话内有效，加载时强制清零（换网络/重启即恢复）
                            # 原因：旧配置可能残留冷却值，不清零会导致“带病重启”后新网络仍被旧坏记录影响
                            s["failures"] = 0
                            s["cooldown_until"] = 0
                        return
            # 不存在或为空 → 用内置默认创建
            self._servers = [{**s, "failures": 0, "cooldown_until": 0}
                             for s in _DEFAULT_SERVERS]
            self._save()
        except Exception:
            self._servers = [{**s, "failures": 0, "cooldown_until": 0}
                             for s in _DEFAULT_SERVERS]

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self._config_path), exist_ok=True)
            # 会话级冷却/失败计数不落盘：重启即重置，换网络/换地点后旧坏记录不生效
            with self._lock:
                data = {
                    "cooldown_seconds": self._cooldown_s,
                    "preferred": list(self._preferred) if self._preferred else None,
                    "servers": [{
                        "ip": s["ip"], "port": s["port"],
                        "source": s.get("source", "user"),
                        "latency_ms": s.get("latency_ms"),
                        "data_ok": s.get("data_ok"),
                        "last_ok": s.get("last_ok"),
                        "last_ok_source": s.get("last_ok_source", ""),
                    } for s in self._servers],
                }
            # 原子替换：探测线程与下载线程可能并发落盘，直接覆写会留下半截 JSON
            tmp = self._config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._config_path)
        except Exception:
            pass


# ── 全局单例 ──
_pool: Optional[TdxServerPool] = None


def get_pool(config_path: str = "") -> TdxServerPool:
    """获取全局服务器池单例。"""
    global _pool
    if _pool is None:
        _pool = TdxServerPool(config_path, extra_hosts=_pytdx_hosts())
    return _pool
