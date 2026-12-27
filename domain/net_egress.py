# -*- coding: utf-8 -*-
"""网络出口 —— 全程序唯一的 HTTP 出口、选路策略、按域名记忆与死代理启发式。

为什么需要它
    urllib 的默认 opener 会读取系统代理（Windows 走注册表 HKCU 的 Internet Settings）。
    Clash 退出后注册表里 ``ProxyEnable`` 仍是 1、地址仍指向 127.0.0.1:7890，但端口已无人
    监听，请求就被送到本机空端口直接「连接被拒」（WinError 10061）。于是推送、配图上传、
    休市日校准、版本更新这四条 HTTP 路径会同时失效（行情走裸 TCP，不受影响）。
    本模块把「网络出口」收敛成一处，并让它在不同网络环境下自己选一条能走通的路。

边界（刻意保持很窄）
    - 只做四件事：选路、发请求、记按域名的成功记忆、探测与诊断日志。业务语义（重试次数、
      payload、超时值、失败文案）由调用方决定，本模块不替业务做决定。
    - 只用标准库；**不 import** engine/ui/data/PyQt5 —— 本模块位于最底层 domain/，反向依赖
      会形成循环。模式与代理地址由上层 ``configure()`` 注入（与 PushEngine.set_image_host 同风格）。
    - 只读系统代理设置，**绝不修改**：不写注册表、不替用户开关 Clash。
    - 不使用 ``urllib.request.install_opener()``：它是进程级全局替换，会污染同进程其它库；
      这里一律用局部 opener。
    - 探测只允许无副作用的只读端点，详见 ``probe()`` 的约束。

红线（硬约束）
    - 写类请求（推送、配图上传等 POST/PUT）：**串行换路，每条路最多发一次，绝不并行** ——
      pushplus /send 非幂等，并行/重复发送会让用户收到两条推送。
    - 读类请求：轻量请求（JSON、文本）可在至多两条路之间并行取先成功者；
      大体积下载（更新 zip）归入 ``download`` 类别，串行换路，避免重复下载与流量翻倍。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

# 日志与其它模块同族（log_setup.py 把 "youling" 根 logger 接到文件+界面）
log = logging.getLogger("youling.net")

# ── 模式（设置页下拉的四档）─────────────────────────────────────────────
MODE_AUTO = "auto"        # 自动（默认）：记忆优先 → 直连 → 系统代理（存活时）→ 自定义
MODE_DIRECT = "direct"    # 只用直连
MODE_SYSTEM = "system"    # 只用系统代理（= 改造前的旧行为，可一键回退）
MODE_MANUAL = "manual"    # 只用下面填写的代理地址
MODES = (MODE_AUTO, MODE_DIRECT, MODE_SYSTEM, MODE_MANUAL)

# ── 路线（一次请求实际使用的那条通道）───────────────────────────────────
ROUTE_DIRECT = "direct"
ROUTE_SYSTEM = "system"
ROUTE_MANUAL = "manual"
ROUTE_LABELS = {
    ROUTE_DIRECT: "直连",
    ROUTE_SYSTEM: "系统代理",
    ROUTE_MANUAL: "自定义代理",
}

# ── 请求类别（决定换路规则，见模块 docstring 的红线）────────────────────
KIND_READ = "read"          # 轻量读：可并行取先成功者
KIND_DOWNLOAD = "download"  # 大体积读：串行换路，不并行
KIND_WRITE = "write"        # 写：串行换路，每条路最多一次

# ── 可调参数（默认值即生产口径）────────────────────────────────────────
PROBE_TIMEOUT_S = 1.5           # 单次连通性探测的超时
DEAD_PROXY_CONNECT_S = 0.2      # 判定「代理端口没人监听」的 TCP 连接超时
SYSTEM_PROXY_CACHE_S = 60.0     # 系统代理设置与端口存活状态的缓存时长
LOG_ONCE_WINDOW_S = 3600.0      # 同一类提示日志的限频窗口（避免刷屏）
DEFAULT_PROBE_LIMIT_PER_HOUR = 3  # 每个域名每小时的自动探测上限
MEMORY_MAX_ENTRIES = 50         # 记忆表条目上限（按最近使用淘汰）
PARALLEL_READ_ROUTES = 2        # 读类请求最多并行的路线数

# ── 模块状态（全部由 _state_lock 保护）─────────────────────────────────
_state_lock = threading.RLock()
# 写类请求串行化：推送与配图上传同时换路时，避免两条路都被打满、也避免重复发送
_write_lock = threading.Lock()

_mode = MODE_AUTO               # 当前模式
_proxy_url = ""                 # 自定义代理地址（仅 manual 模式使用）
_profile_path = ""              # 记忆落盘路径（空 = 只记内存，不落盘）
_probe_limit = DEFAULT_PROBE_LIMIT_PER_HOUR
_memory = {}                    # {域名: {"route":…, "ok_at":…, "latency_ms":…, "fails":…}}
_probe_stamps = {}              # {域名: [最近自动探测的时间戳]}
_opener_cache = {}              # {路线: OpenerDirector}，配置变化时整体清空
_system_proxy_cache = (0.0, False, "")   # (取数时间, 是否启用, 地址)
_log_once_at = {}               # {限频日志的键: 上次输出的时间}


# ═══════════════════════════════════════════════════════════════
#  对外：配置与状态
# ═══════════════════════════════════════════════════════════════

def configure(mode=MODE_AUTO, proxy_url="", profile_path=None,
              probe_limit_per_hour=None) -> None:
    """由上层注入运行参数（启动时与设置页保存后各调一次）。

    - ``mode``：见模块顶部的四档；非法值一律回退 ``auto`` 并在日志里说一句。
    - ``proxy_url``：自定义代理地址，如 ``http://127.0.0.1:7890``（可带 user:pass）。
    - ``profile_path``：记忆落盘文件；传 ``None`` 表示不改动当前设置，传空串表示只用内存。
    - ``probe_limit_per_hour``：每域名每小时的自动探测上限。
    任何异常都不外抛：出口配置失败不应该让调用方（可能是 UI 线程）崩掉。
    """
    global _mode, _proxy_url, _profile_path, _probe_limit
    try:
        with _state_lock:
            _mode = _normalize_mode(mode)
            _proxy_url = str(proxy_url or "").strip()
            if profile_path is not None:
                new_path = str(profile_path or "")
                if new_path != _profile_path:
                    _profile_path = new_path
                    _load_memory()
            if probe_limit_per_hour is not None:
                try:
                    _probe_limit = max(0, int(probe_limit_per_hour))
                except Exception:
                    _probe_limit = DEFAULT_PROBE_LIMIT_PER_HOUR
            _opener_cache.clear()   # 模式/地址变了，已缓存的 opener 必须重建
            _system_proxy_cache = (0.0, False, "")
        log.info("[网络] 出口配置: 模式=%s%s", _mode,
                 ("，代理=" + _mask_proxy(_proxy_url)) if _proxy_url else "")
    except Exception as exc:   # 配置失败只记录，不影响业务
        log.warning("[网络] 出口配置失败: %s", exc)


def current() -> dict:
    """返回当前出口配置快照（供界面显示与测试断言）。"""
    with _state_lock:
        return {
            "mode": _mode,
            "proxy_url": _proxy_url,
            "profile_path": _profile_path,
            "probe_limit_per_hour": _probe_limit,
        }


def status_text() -> str:
    """一行摘要，供设置页「网络」分组显示：当前走哪条路、为什么。"""
    try:
        with _state_lock:
            mode = _mode
            routes = _candidates_locked("", KIND_READ)
        names = " → ".join(ROUTE_LABELS.get(r, r) for r in routes) or "无可用路线"
        if mode == MODE_AUTO:
            return "当前出口：自动（优先 %s）" % names
        return "当前出口：%s" % names
    except Exception:
        return "当前出口：未知"


# ═══════════════════════════════════════════════════════════════
#  对外：发请求
# ═══════════════════════════════════════════════════════════════

def open_request(req, timeout=10.0, kind=KIND_READ):
    """按选路结果发一次请求，返回响应对象（可 ``with`` 使用）。

    调用方用法与 ``urllib.request.urlopen`` 完全一致，只多一个 ``kind``：
        with net_egress.open_request(req, timeout=10, kind=net_egress.KIND_WRITE) as resp:

    换路规则（红线见模块 docstring）：
        - ``write`` / ``download``：串行，每条路最多尝试一次；
        - ``read``：先在至多两条路之间并行取先成功者，都失败才继续试余下的路。
    成功时更新该域名的记忆（下次优先走这条能通的路）；全部失败时抛最后一个错误，
    异常语义与 ``urlopen`` 一致，调用方原有的 ``except Exception`` 不需要改。
    """
    host = _host_of(req)
    with _state_lock:
        routes = _candidates_locked(host, kind)
    if not routes:
        raise OSError("没有可用的网络出口（模式=%s）" % current()["mode"])

    if kind == KIND_READ and len(routes) > 1:
        route, resp, errors = _try_parallel(routes[:PARALLEL_READ_ROUTES], req, timeout)
        if resp is not None:
            return resp
        # 并行的那两条都失败：继续按顺序试剩下的路
        rest = routes[PARALLEL_READ_ROUTES:]
        if rest:
            route, resp, more = _try_serial(rest, req, timeout)
            errors.extend(more)
            if resp is not None:
                return resp
    elif kind == KIND_WRITE:
        # 写类全程持锁：同时段只允许一次「换路发送」，绝不并行、绝不重复
        with _write_lock:
            route, resp, errors = _try_serial(routes, req, timeout)
            if resp is not None:
                return resp
    else:
        route, resp, errors = _try_serial(routes, req, timeout)
        if resp is not None:
            return resp

    _remember_failure(host)
    _log_all_failed(host, kind, errors)
    raise _first_error(errors)


def is_connection_failure(exc) -> bool:
    """这个异常是否属于「网络出口连不上」（而不是服务端业务层拒绝）。

    供调用方决定要不要退避重试：出口整体不可用（断网 / Clash 残留代理 / 候选路线全拒连）
    时，重试只是白等（每次都要等超时 + 退避），应当立即放弃并如实上报；
    HTTP 4xx/5xx 说明服务端有响应（含鉴权/参数错误），那种才值得重试。
    注意 HTTPError 也是 URLError 的子类，必须先排除。
    """
    if exc is None:
        return False
    if isinstance(exc, urllib.error.HTTPError):     # 服务端有响应
        return False
    return isinstance(exc, (OSError, socket.timeout))


def probe(targets, timeout=PROBE_TIMEOUT_S, routes=None):
    """只读连通性探测，供设置页「测试网络」与诊断日志使用。

    ``targets``：``[(名称, URL)]``，**必须是无副作用的只读端点**（域名根或公开只读接口）。
    严禁把带 token 的写接口当探测目标（例如 pushplus 图片服务的 getAccessKey 是 POST）。

    实现细节：只建立连接 + 拿到 HTTP 响应（不读响应体），因此「4xx/5xx 也算这条路通」——
    诊断关心的是"网络能不能到达"，不是"接口是否鉴权通过"。反过来，如果 4xx 被当成
    不可达，那些"无凭据必然 401"的域名根（例：pic.pushplus.plus）会永远显示 ❌，
    把用户误导成"这条路不通"。
    三条路各自并行（路线之间不互相阻塞），每条路线内串行测各目标。

    返回 ``{路线: [(名称, 是否可达, 耗时毫秒, 错误文本)]}``，任何异常都吞在结果里。
    """
    with _state_lock:
        used = list(routes) if routes else [_r for _r in
                                           (ROUTE_DIRECT, ROUTE_SYSTEM, ROUTE_MANUAL)
                                           if _route_usable_locked(_r)]
    result = {r: [] for r in used}
    if not used:
        return result

    def _one_route(route):
        out = []
        for name, url in targets:
            started = time.monotonic()
            ok, err = False, ""
            try:
                req = urllib.request.Request(url, method="GET", headers={"User-Agent": "YouLing-NetProbe"})
                resp = _send_once(route, req, timeout)
                _close_quietly(resp)
                ok = True
            except urllib.error.HTTPError as exc:
                # 服务端有响应（401/403/404…）= 网络通、服务可达，只是这次无凭据被拒
                ok, err = True, "HTTP %s" % exc.code
            except Exception as exc:
                err = _brief_error(exc)
            out.append((name, ok, int((time.monotonic() - started) * 1000), err))
        return route, out

    with ThreadPoolExecutor(max_workers=max(1, len(used))) as pool:
        for route, out in pool.map(_one_route, used):
            result[route] = out
    return result


def apply_probe_result(result, adopted_host="") -> str:
    """把一次探测的结论写进记忆，并返回一句可读摘要（供 UI 与日志）。

    规则：只有"直连可用"或"某条代理可用"这样的确定性结论才写记忆；
    同一域名此前记的路线若本次不可用，则改用本次首个可用的路线。
    """
    summary = []
    best = ""
    for route in (ROUTE_DIRECT, ROUTE_SYSTEM, ROUTE_MANUAL):
        rows = result.get(route) or []
        if not rows:
            continue
        ok_rows = [r for r in rows if r[1]]
        if ok_rows:
            avg = int(sum(r[2] for r in ok_rows) / len(ok_rows))
            summary.append("%s %dms ✅" % (ROUTE_LABELS.get(route, route), avg))
            if not best:
                best = route
        else:
            first_err = next((r[3] for r in rows if r[3]), "不可达")
            summary.append("%s %s ❌" % (ROUTE_LABELS.get(route, route), first_err))
    if best and adopted_host:
        with _state_lock:
            _remember_locked(adopted_host, best, 0)
    text = " / ".join(summary) if summary else "未探测"
    return text + ((" → 当前使用：" + ROUTE_LABELS.get(best, best)) if best else "")


# ═══════════════════════════════════════════════════════════════
#  选路
# ═══════════════════════════════════════════════════════════════

def _candidates_locked(host, kind):
    """算出本次请求按顺序尝试的路线（调用方须持有 _state_lock）。

    auto 模式的顺序：该域名上次成功的路线 → 直连 → 系统代理（存活时）→ 自定义代理。
    系统代理若"开着但端口没人监听"（Clash 退出后的残留），在 auto 下直接跳过并记一条日志；
    若用户显式选了 system 模式，则照他的意思走，只在日志里提醒一句。
    """
    mode = _mode
    if mode == MODE_DIRECT:
        return [ROUTE_DIRECT]
    if mode == MODE_SYSTEM:
        _warn_if_system_proxy_dead_locked()
        return [ROUTE_SYSTEM]
    if mode == MODE_MANUAL:
        if _proxy_url:
            return [ROUTE_MANUAL]
        _log_once_locked("manual-empty", "[网络] 自定义代理未填地址，本次按直连处理")
        return [ROUTE_DIRECT]

    order = [ROUTE_DIRECT, ROUTE_SYSTEM, ROUTE_MANUAL]
    routes = []
    remembered = (_memory.get(host) or {}).get("route")
    if remembered in order and _route_usable_locked(remembered):
        routes.append(remembered)
    for route in order:
        if route in routes:
            continue
        if route == ROUTE_SYSTEM and _system_proxy_dead_locked():
            _log_once_locked(
                "dead-proxy:" + _system_proxy_addr_locked(),
                "[网络] 系统代理 %s 无进程监听，本次改用直连（Clash 未运行？）"
                % _mask_proxy(_system_proxy_addr_locked()))
            continue
        if not _route_usable_locked(route):
            continue
        routes.append(route)
    return routes or [ROUTE_DIRECT]


def _route_usable_locked(route):
    """这条路线当前是否值得尝试（调用方须持有 _state_lock）。"""
    if route == ROUTE_DIRECT:
        return True
    if route == ROUTE_SYSTEM:
        enabled, addr = _system_proxy_locked()
        return bool(enabled and addr)
    if route == ROUTE_MANUAL:
        return bool(_proxy_url)
    return False


def _system_proxy_locked():
    """(是否启用, 地址)：Windows 读注册表，其它平台读环境变量；缓存 60 秒。"""
    global _system_proxy_cache
    now = time.monotonic()
    stamp, enabled, addr = _system_proxy_cache
    if stamp and now - stamp < SYSTEM_PROXY_CACHE_S:
        return enabled, addr
    enabled, addr = _read_system_proxy()
    _system_proxy_cache = (now, enabled, addr)
    return enabled, addr


def _read_system_proxy():
    """读系统代理设置（只读）。Windows 走注册表，其它平台走环境变量。"""
    if os.name == "nt":
        try:
            import winreg
            path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ) as key:
                try:
                    enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0]) == 1
                except Exception:
                    enabled = False
                try:
                    raw = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
                except Exception:
                    raw = ""
            if enabled and raw:
                return True, _normalize_proxy_addr(raw)
            return False, ""
        except Exception:
            return False, ""
    return _proxy_from_env()


def _proxy_from_env():
    """非 Windows 回退：环境变量 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return False, ""
    addr = str(proxies.get("https") or proxies.get("http") or proxies.get("all") or "")
    return (True, addr) if addr else (False, "")


def _normalize_proxy_addr(raw):
    """把注册表里的代理串规整成 ``http://host:port``。

    注册表可能是 ``127.0.0.1:7890``，也可能是 ``http=1.2.3.4:8080;https=5.6.7.8:8081``；
    多协议时优先 https，其次 http。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if "=" in text:
        parts = {}
        for seg in text.split(";"):
            if "=" in seg:
                key, val = seg.split("=", 1)
                parts[key.strip().lower()] = val.strip()
        text = parts.get("https") or parts.get("http") or next(iter(parts.values()), "")
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    return text


def _system_proxy_dead_locked():
    """系统代理是不是「开着但端口没人监听」（残留代理）。调用方须持有 _state_lock。"""
    enabled, addr = _system_proxy_locked()
    if not (enabled and addr):
        return False
    return not _proxy_alive(addr)


def _warn_if_system_proxy_dead_locked():
    """显式选了 system 模式但端口疑似没人监听：照走，但提醒一句。"""
    if _system_proxy_dead_locked():
        _log_once_locked(
            "system-dead:" + _system_proxy_addr_locked(),
            "[网络] 系统代理 %s 无进程监听，但设置里指定了「跟随系统代理」，仍按设置发送"
            % _mask_proxy(_system_proxy_addr_locked()))


def _system_proxy_addr_locked():
    """当前系统代理地址（未启用时为空串）。"""
    _enabled, addr = _system_proxy_locked()
    return addr


def _proxy_alive(addr):
    """TCP 连一下代理端口，判断有没有人在监听（200ms 上限）。"""
    try:
        parsed = urllib.parse.urlsplit(addr if "://" in addr else "http://" + addr)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            return False
        with socket.create_connection((host, int(port)), DEAD_PROXY_CONNECT_S):
            return True
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════
#  发送（唯一的 urlopen 调用点）
# ═══════════════════════════════════════════════════════════════

def _send_once(route, req, timeout):
    """按指定路线真实发送一次请求；本模块唯一的 urlopen 调用点（测试从这里注入替身）。"""
    return _opener_for(route).open(req, timeout=timeout)


def _opener_for(route):
    """取某条路线对应的 opener（带缓存）。

    - direct：显式 ``ProxyHandler({})``，**不读注册表也不读环境变量**，彻底免疫残留代理；
    - system：不传参数 = urllib 默认行为（读系统代理），即改造前的旧行为；
    - manual：把配置的地址同时用于 http 与 https。
    """
    with _state_lock:
        opener = _opener_cache.get(route)
        if opener is not None:
            return opener
        if route == ROUTE_DIRECT:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        elif route == ROUTE_MANUAL:
            url = _proxy_url
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": url, "https": url}))
        else:
            opener = urllib.request.build_opener()
        _opener_cache[route] = opener
        return opener


def _try_serial(routes, req, timeout):
    """串行尝试若干路线，返回 (成功路线, 响应, [(路线, 错误)])；全失败时响应为 None。"""
    errors = []
    for route in routes:
        started = time.monotonic()
        try:
            resp = _send_once(route, req, timeout)
        except Exception as exc:
            errors.append((route, exc))
            log.info("[网络] %s 不可用（%s）：%s", ROUTE_LABELS.get(route, route),
                     _brief_error(exc), _host_hint(req))
            continue
        latency = int((time.monotonic() - started) * 1000)
        _after_success(req, route, latency, errors)
        return route, resp, errors
    return "", None, errors


def _try_parallel(routes, req, timeout):
    """并行尝试至多两条路线，返回最先成功者；落败方的响应会被关闭（不泄漏连接）。

    只在读类请求上使用：写类请求绝不允许并行（见模块 docstring 的红线）。
    实现要点：显式持有 ``{future: (路线, 起始时刻)}`` 映射（不用线程池内部结构），
    先成功者即为胜者；仍在飞的 future 挂完成回调，等它落地时把响应关掉，
    既不阻塞本次返回，也不会让连接悬着。
    """
    errors = []
    winner_route, winner_resp = "", None
    winner_latency = 0
    futures = {}
    pool = ThreadPoolExecutor(max_workers=max(1, len(routes)))
    try:
        for route in routes:
            started = time.monotonic()
            futures[pool.submit(_send_once, route, req, timeout)] = (route, started)
        for future in as_completed(futures):
            route, started = futures[future]
            try:
                resp = future.result()
            except Exception as exc:
                errors.append((route, exc))
                continue
            if winner_resp is None:
                winner_resp, winner_route = resp, route
                winner_latency = int((time.monotonic() - started) * 1000)
                break
            _close_quietly(resp)   # 后到的成功响应：直接关掉，避免连接泄漏
        if winner_resp is not None:
            _after_success(req, winner_route, winner_latency, errors)
            return winner_route, winner_resp, errors
    finally:
        # 还没落地的 future：挂回调，落地时把响应关掉（不阻塞本次返回）
        for future in futures:
            if not future.done():
                _close_on_done(future)
        pool.shutdown(wait=False)
    return "", None, errors


def _close_on_done(future):
    """future 完成时关闭它的响应（失败/已关闭的忽略）；用于并行落败方兜底。"""
    def _cb(fut):
        try:
            resp = fut.result()
        except Exception:
            return
        _close_quietly(resp)
    try:
        future.add_done_callback(_cb)
    except Exception:
        pass


def _close_quietly(resp):
    """关响应，失败不抛（可能是已经关掉的、或调用方自己关过）。"""
    try:
        resp.close()
    except Exception:
        pass


def _after_success(req, route, latency_ms, errors):
    """一次请求成功后的收尾：更新记忆 + 需要时记一条"换过路"的日志。"""
    host = _host_of(req)
    adopted = _remember(host, route, latency_ms)
    if adopted or not _is_preferred(route):
        log.info("[网络] %s 改用%s成功（%dms）%s", host or _host_hint(req),
                 ROUTE_LABELS.get(route, route), latency_ms,
                 ("；先前失败：" + "、".join("%s %s" % (ROUTE_LABELS.get(r, r), _brief_error(e))
                                          for r, e in errors)) if errors else "")


def _is_preferred(route):
    """这条路线是不是当前模式的首选（首选成功不需要额外解释）。"""
    with _state_lock:
        if _mode == MODE_DIRECT:
            return route == ROUTE_DIRECT
        if _mode == MODE_SYSTEM:
            return route == ROUTE_SYSTEM
        if _mode == MODE_MANUAL:
            return route == ROUTE_MANUAL
        return route == ROUTE_DIRECT


# ═══════════════════════════════════════════════════════════════
#  按域名记忆
# ═══════════════════════════════════════════════════════════════

def _remember(host, route, latency_ms):
    """记下"这个域名走这条路线能通"；返回 True 表示与上次记的不一样（发生了换路）。"""
    host = str(host or "")
    if not host:
        return False
    with _state_lock:
        return _remember_locked(host, route, latency_ms)


def _remember_locked(host, route, latency_ms):
    """_remember 的内部版本（调用方须持有 _state_lock）。"""
    entry = _memory.get(host) or {}
    adopted = bool(entry.get("route")) and entry.get("route") != route
    _memory[host] = {
        "route": route,
        "ok_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "latency_ms": int(latency_ms or entry.get("latency_ms") or 0),
        "fails": 0,
    }
    _trim_memory_locked()
    _save_memory_locked()
    return adopted


def _remember_failure(host):
    """整条域名全部路线都失败：只累加失败次数（不改变已记住的路线）。"""
    host = str(host or "")
    if not host:
        return
    with _state_lock:
        entry = _memory.get(host)
        if entry:
            entry["fails"] = int(entry.get("fails") or 0) + 1
            _save_memory_locked()


def _trim_memory_locked():
    """条目超上限时按 ok_at 淘汰最旧的一条（调用方须持有 _state_lock）。"""
    if len(_memory) <= MEMORY_MAX_ENTRIES:
        return
    ordered = sorted(_memory.items(), key=lambda kv: str((kv[1] or {}).get("ok_at") or ""))
    for key, _val in ordered[:len(_memory) - MEMORY_MAX_ENTRIES]:
        _memory.pop(key, None)


def _load_memory():
    """从磁盘读记忆；文件缺失/损坏一律视为空记忆（绝不抛异常）。调用方须持有 _state_lock。"""
    global _memory
    _memory = {}
    if not _profile_path:
        return
    try:
        with open(_profile_path, encoding="utf-8") as fp:
            data = json.load(fp)
        if isinstance(data, dict):
            for host, entry in data.items():
                if isinstance(entry, dict) and entry.get("route") in ROUTE_LABELS:
                    _memory[str(host)] = entry
        log.info("[网络] 已载入出口记忆 %d 条", len(_memory))
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.warning("[网络] 出口记忆不可读（%s），按空记忆继续", exc)


def _save_memory_locked():
    """把记忆原子写入磁盘（同目录 tmp + os.replace，避免读到半截文件）。

    这里不 import data/atomic_io：本模块在 domain/ 最底层，反向依赖上层会形成循环。
    调用方须持有 _state_lock；写失败只记日志，不影响请求本身。
    """
    if not _profile_path:
        return
    try:
        parent = os.path.dirname(_profile_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = _profile_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
            json.dump(_memory, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, _profile_path)
    except Exception as exc:
        log.warning("[网络] 出口记忆写入失败: %s", exc)


# ═══════════════════════════════════════════════════════════════
#  自动探测限频
# ═══════════════════════════════════════════════════════════════

def probe_allowed(host) -> bool:
    """该域名现在允许自动探测吗（每域名每小时默认 3 次，手动「测试网络」不计数）。"""
    with _state_lock:
        if _probe_limit <= 0:
            return False
        stamps = [t for t in (_probe_stamps.get(str(host)) or [])
                  if time.monotonic() - t < LOG_ONCE_WINDOW_S]
        _probe_stamps[str(host)] = stamps
        return len(stamps) < _probe_limit


def note_probe(host) -> None:
    """记一次自动探测（配合 probe_allowed 使用）。"""
    with _state_lock:
        _probe_stamps.setdefault(str(host), []).append(time.monotonic())


# ═══════════════════════════════════════════════════════════════
#  小工具
# ═══════════════════════════════════════════════════════════════

def _normalize_mode(mode) -> str:
    """模式字符串归一化；非法值回退 auto 并说一句。"""
    text = str(mode or "").strip().lower()
    if text in MODES:
        return text
    if text:
        log.warning("[网络] 未知出口模式 %r，按自动处理", mode)
    return MODE_AUTO


def _host_of(req) -> str:
    """取请求的目标域名（记忆的键；不含端口号）。"""
    try:
        url = getattr(req, "full_url", "") or ""
        return str(urllib.parse.urlsplit(url).hostname or "")
    except Exception:
        return ""


def _host_hint(req) -> str:
    """日志用：请求的目标（域名 + 路径，便于定位是哪条业务）。"""
    try:
        parts = urllib.parse.urlsplit(getattr(req, "full_url", "") or "")
        return "%s%s" % (parts.hostname or "", parts.path or "")
    except Exception:
        return "请求"


def _brief_error(exc) -> str:
    """把异常压成一句话：优先用底层 errno 文案（10061 之类），便于日志定位。"""
    if isinstance(exc, urllib.error.HTTPError):
        # 服务端收到了并回了状态码：必须把码带出来，否则日志里只剩 "Not Found" 看不出是 404
        return ("HTTP %s %s" % (exc.code, getattr(exc, "msg", "") or "")).strip()
    reason = getattr(exc, "reason", None)
    if reason is not None:
        code = getattr(reason, "errno", None) or getattr(reason, "winerror", None)
        text = getattr(reason, "strerror", None) or str(reason)
        return ("%s %s" % (code, text)).strip() if code else str(text)
    code = getattr(exc, "errno", None) or getattr(exc, "winerror", None)
    return ("%s %s" % (code, exc)).strip() if code else str(exc)


def _mask_proxy(addr) -> str:
    """日志里给代理地址打码：只保留 scheme://host:port，隐去可能的用户名密码。"""
    text = str(addr or "")
    try:
        parts = urllib.parse.urlsplit(text if "://" in text else "http://" + text)
        if not parts.hostname:
            return text
        port = ":%d" % parts.port if parts.port else ""
        return "%s://%s%s" % (parts.scheme or "http", parts.hostname, port)
    except Exception:
        return text


def _first_error(errors):
    """全失败时抛哪个异常：优先第一条路线（最接近用户预期的那条）的错误。"""
    for _route, exc in errors:
        return exc
    return OSError("所有网络出口均不可用")


def _log_all_failed(host, kind, errors):
    """请求最终没成功时给一条"结论式"日志（每域名每小时最多一条，避免重试刷屏）。

    为什么需要：调用方的 except 只会打印自己的业务文案（例如"PushPlus attempt 1/3"），
    用户看不出到底是网络、代理还是服务的问题。这里把各条路的原因列出来，一眼定位。

    关键区分（否则会把排查带偏）：``HTTPError`` 意味着**服务端有响应**，网络和出口都是好的，
    属于服务端/权限问题（例：私有仓没带令牌 → 404）。这种情况绝不能写成"请检查网络或代理配置"。
    只有"真的没连上"（连接被拒 10061 / 超时 10060 / DNS 失败…）才是出口问题。
    """
    if not errors:
        return
    target = host or "请求"
    answered = [(r, e) for r, e in errors if isinstance(e, urllib.error.HTTPError)]
    unreachable = [(r, e) for r, e in errors if not isinstance(e, urllib.error.HTTPError)]
    detail = " / ".join("%s %s" % (ROUTE_LABELS.get(r, r), _brief_error(e)) for r, e in errors)

    if answered and not unreachable:
        # 所有路线都拿到了服务端响应：网络没问题，别把用户引向代理设置
        _log_once_locked(
            "httpresp:%s:%s" % (host or "-", kind),
            "[网络] %s %s %s（网络与出口正常，属服务端/权限问题）"
            % (target, kind, _brief_error(answered[0][1])),
            level=logging.WARNING)
        return
    if answered:
        # 混合：至少有一条路能到达服务端，只是这次请求整体没成功
        _log_once_locked(
            "mixed:%s:%s" % (host or "-", kind),
            "[网络] %s %s 请求未成功：%s（其中已有路线能到达服务端；"
            "若持续失败再检查设置 → 网络）" % (target, kind, detail),
            level=logging.WARNING)
        return
    _log_once_locked(
        "allfail:%s:%s" % (host or "-", kind),
        "[网络] %s %s 全部出口失败：%s → 请检查网络或代理配置（设置 → 网络）"
        % (target, kind, detail),
        level=logging.WARNING)


def _log_once_locked(key, msg, level=logging.INFO):
    """同一类提示限频输出（默认每小时一条），避免残留代理把日志刷爆。

    「从没记过」要按 None 判，别拿 0.0 当哨兵：``time.monotonic()`` 在 Windows 上是
    开机以来的秒数，于是刚开机那阵子（开机时长 < 限频窗口）``now - 0.0`` 会小于窗口，
    首条日志被自己吞掉——重启后一小时内「全部出口失败 / 请检查网络或代理配置」这类
    结论日志全都不出现，排查时看不到线索（同 ``_system_proxy_locked`` 的 ``if stamp``）。
    """
    now = time.monotonic()
    last = _log_once_at.get(key)
    if last is not None and now - last < LOG_ONCE_WINDOW_S:
        return
    _log_once_at[key] = now
    log.log(level, msg)
