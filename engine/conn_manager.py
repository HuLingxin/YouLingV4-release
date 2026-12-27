# -*- coding: utf-8 -*-
"""统一连接管理：连接计划（ConnectPlan）与有界操作预算集中配置。

设计：
- 一次下载运行只计算一次连接计划（源顺序 + IP 顺序 + 版本号），
  所有 worker 按计划重连，避免每线程重新走完整 fallback 链扫描全部 IP。
- 计划带版本号：端点变化（换源/换 IP）时 bump_version()，
  线程本地源缓存绑定版本，版本不一致即重建连接（Phase 2 接入）。
- 预算常量集中于此，避免魔法数字散落（mootdx/pytdx connect 预算、
  逐 IP 超时、fetch 单次拉取预算）。
"""
import logging
import threading

# ── 连接预算（秒）集中配置 ──
IP_CONNECT_TIMEOUT_S = 3.0        # 单 IP connect 超时（pytdx time_out）
CONNECT_BUDGET_S = {              # 单次 connect() 整体预算
    "mootdx": 25.0,
    "pytdx": 20.0,
}
FETCH_BUDGET_S = 15.0             # 单次拉取（含分钟线单页）预算

# ── 连接事件日志（G14）：源/端点/耗时/结果落盘 logs/youling.log ──
_conn_logger = logging.getLogger("youling.conn")


def log_connect_event(source, ip, port, ok, duration_s, detail=""):
    """记录一次数据源连接事件（供排障，随 youling 日志落盘）。"""
    try:
        _conn_logger.info(
            "source=%s server=%s:%s ok=%s dur=%.2fs%s",
            source, ip, port, "yes" if ok else "no", duration_s,
            (" " + detail) if detail else "",
        )
    except Exception:
        pass


class ConnectPlan:
    """一次下载运行的连接计划：有序源类 + 有序 IP + 版本号。"""

    def __init__(self, sources=None, ips=None, version=1):
        self.sources = list(sources) if sources else []
        self.ips = list(ips) if ips else []
        self.version = version

    def bump_version(self) -> int:
        """端点/源变更时推进版本号，使旧线程源缓存失效。"""
        self.version += 1
        return self.version

    @property
    def preferred_server(self):
        """首选服务器 (ip, port)；无候选时 None。"""
        return self.ips[0] if self.ips else None


def build_connect_plan(source_classes, ips, main_src=None):
    """构建连接计划：主连接命中的源类/服务器前置。

    source_classes: 全量源类列表（如 DownloadEngine.SOURCE_CLASSES）
    ips:            候选 IP 列表（已按延迟排序）
    main_src:       主连接成功的数据源实例；None 时保持原顺序
    """
    sources = list(source_classes)
    if main_src is not None:
        main_cls = type(main_src)
        if main_cls in sources:
            sources = [main_cls] + [c for c in sources if c is not main_cls]
    ordered_ips = list(ips)
    server = getattr(main_src, "_server", None) if main_src is not None else None
    if server and server in ordered_ips:
        ordered_ips = [server] + [ip for ip in ordered_ips if ip != server]
    return ConnectPlan(sources=sources, ips=ordered_ips)


def run_bounded(target, budget_s, args=()):
    """预算内执行 target；超时返回 (False, None)。

    在 daemon 线程中运行，join 至多 budget_s 秒。
    超时后调用方必须丢弃该次尝试的结果/对象（线程可能仍在后台运行）。
    返回 (done, result)；done=False 表示超时未完成。
    """
    box = {}

    def _run():
        try:
            box["ok"] = True
            box["value"] = target(*args)
        except Exception as e:  # noqa: BLE001
            box["ok"] = True
            box["error"] = e

    th = threading.Thread(target=_run, daemon=True, name="conn-bounded")
    th.start()
    th.join(budget_s)
    if th.is_alive():
        return False, None
    if "error" in box:
        raise box["error"]
    return True, box.get("value")
