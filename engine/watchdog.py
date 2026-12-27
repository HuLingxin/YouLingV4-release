# -*- coding: utf-8 -*-
"""后台任务看门狗：按心跳检测无活动任务（P4 Task6）。

纯 Python、无 Qt 依赖；主窗口 QTimer 周期调用 check()，对下载/分钟线
连续无活动返回 degrade/abort 动作，对扫描/分析/预筛选仅返回 warn 提示，
不自动终止。盯 last_active（心跳）而非成功数：逐 IP 超时批次成功数 0
但任务在动，进度/日志心跳会刷新 last_active，不能误杀。
"""
import time

# 各类型阈值（秒）。download/minute_download：先降级、仍无活动再中止；
# 其余类型只提示不自动终止。
DEFAULT_THRESHOLDS = {
    "download":        {"degrade": 180, "abort": 600},
    "minute_download": {"degrade": 180, "abort": 600},
    "prefilter":       {"warn": 600},
    "scan":            {"warn": 600},
    "analysis":        {"warn": 600},
}

ACTION_DEGRADE = "degrade"
ACTION_ABORT = "abort"
ACTION_WARN = "warn"


class TaskWatchdog:
    """注册表心跳监控。check() 每次扫描返回 [(token, name, kind, action), ...]。

    同一 token 同一阶段只触发一次；心跳恢复（无活动小于阈值）后重置阶段，
    允许下次再次降级/提示。
    """

    def __init__(self, registry, thresholds=None, now=None):
        self._registry = registry
        self._thresholds = thresholds if thresholds is not None else DEFAULT_THRESHOLDS
        self._now = now or time.time
        self._stage = {}  # token -> 已触发阶段 1=degrade/warn 2=abort

    def forget(self, token):
        """任务注销时清除阶段记录（防 token 复用误判）。"""
        self._stage.pop(token, None)

    def check(self):
        """扫描一次注册表，返回待处理动作列表（token, name, kind, action）。"""
        now = self._now()
        active_tokens = set()
        actions = []
        for t in self._registry.active():
            token = t["token"]
            active_tokens.add(token)
            th = self._thresholds.get(t["kind"])
            if th is None:
                continue
            idle = now - t["last_active"]
            stage = self._stage.get(token, 0)
            if idle >= th.get("abort", float("inf")) and stage < 2:
                self._stage[token] = 2
                actions.append((token, t["name"], t["kind"], ACTION_ABORT))
            elif idle >= th.get("degrade", th.get("warn", float("inf"))) and stage < 1:
                self._stage[token] = 1
                if "degrade" in th:
                    actions.append((token, t["name"], t["kind"], ACTION_DEGRADE))
                else:
                    actions.append((token, t["name"], t["kind"], ACTION_WARN))
            elif idle < th.get("degrade", th.get("warn", 0)):
                if stage:
                    self._stage.pop(token, None)  # 心跳恢复 → 重置阶段
        # 清理已注销任务的阶段记录
        for token in [k for k in self._stage if k not in active_tokens]:
            self._stage.pop(token, None)
        return actions