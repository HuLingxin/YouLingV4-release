# -*- coding: utf-8 -*-
"""后台任务注册表：统一任务账本（注册/注销/心跳/僵尸回收）。

线程安全；长任务（QThread worker / 调度器任务）启动时 register，结束注销；
周期性 heartbeat 供看门狗判断存活；僵尸注册项（心跳超时且线程已死）由
reap_zombies 回收，避免残留注册占用配额（P3 并发门控复用本注册表）。
"""
import threading
import time

# 并发门控默认参数（主窗口与调度器共用）
TASK_BUDGET = 6
TASK_GATED_KINDS = ("download", "minute_download", "scan",
                    "prefilter", "analysis", "repair")


class TaskRegistry:
    """任务注册表（进程内默认单例；测试可另建实例）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._tasks = {}
        self._seq = 0

    def register(self, name, kind="general", weight=1, priority=0, thread=None):
        """登记一个后台任务（不设预算），返回 token（注销/心跳用）。"""
        return self.try_acquire(name, kind=kind, weight=weight,
                                priority=priority, thread=thread)

    def try_acquire(self, name, kind="general", weight=1, priority=0, thread=None,
                    budget=None, gated_kinds=()):
        """配额内登记：重任务（kind 在 gated_kinds 内）受全局预算限制。

        预算足够则登记成功返回 token；不足返回 None（不登记，调用方应放弃启动）。
        轻任务不受门控；重任务权重之和不超过 budget。
        """
        with self._lock:
            if budget is not None and kind in gated_kinds:
                used = sum(t["weight"] for t in self._tasks.values()
                           if t["kind"] in gated_kinds)
                if used + weight > budget:
                    return None
            self._seq += 1
            token = self._seq
            self._tasks[token] = {
                "name": name,
                "kind": kind,
                "weight": weight,
                "priority": priority,
                "thread": thread,
                "started": time.time(),
                "last_active": time.time(),
            }
            return token

    def unregister(self, token):
        """注销任务（幂等）。"""
        with self._lock:
            self._tasks.pop(token, None)

    def heartbeat(self, token):
        """任务自报心跳（看门狗据此判断存活）。"""
        with self._lock:
            t = self._tasks.get(token)
            if t is not None:
                t["last_active"] = time.time()

    def active(self):
        """当前在跑任务快照（含 token 的副本，调用方修改不影响注册表）。"""
        with self._lock:
            return [dict(t, token=k) for k, t in self._tasks.items()]

    def active_weight(self):
        """当前占用配额权重（P3 并发门控用）。"""
        with self._lock:
            return sum(t["weight"] for t in self._tasks.values())

    def zombies(self, timeout=300.0):
        """心跳超时且线程已不 running 的注册项，返回 [(token, name), ...]。"""
        now = time.time()
        with self._lock:
            out = []
            for k, t in self._tasks.items():
                if now - t["last_active"] <= timeout:
                    continue
                th = t.get("thread")
                if th is not None and self._thread_running(th):
                    continue
                out.append((k, t["name"]))
            return out

    def reap_zombies(self, timeout=300.0):
        """回收僵尸注册项，返回被回收的 token 列表。"""
        removed = [k for k, _ in self.zombies(timeout)]
        if not removed:
            return []
        with self._lock:
            for k in removed:
                self._tasks.pop(k, None)
        return removed

    @staticmethod
    def _thread_running(th) -> bool:
        try:
            return bool(th.isRunning())
        except Exception:
            try:
                return bool(th.is_alive())
            except Exception:
                return False


# 进程内默认单例（主窗口/调度器共用）
registry = TaskRegistry()