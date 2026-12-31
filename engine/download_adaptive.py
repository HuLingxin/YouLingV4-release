# -*- coding: utf-8 -*-
"""下载并发自适应控制器。

统一日线/分钟线下载的并发调整规则：
- 健康一次：失败/超时/写盘错误均为 0 -> +2
- 失败率超过 30% 或超时过多 -> 减半
- 连续两次触发降档 -> 直接回到最低并发
- 只在批次之间生效，不在下载中途改变线程池大小
"""
from dataclasses import dataclass
import os


@dataclass(frozen=True)
class ConcurrencyProfile:
    initial: int
    min_workers: int
    max_workers: int


_PROFILES = {
    "低": {
        "daily": ConcurrencyProfile(initial=4, min_workers=4, max_workers=8),
        "minute": ConcurrencyProfile(initial=4, min_workers=4, max_workers=6),
    },
    "中": {
        "daily": ConcurrencyProfile(initial=8, min_workers=4, max_workers=12),
        "minute": ConcurrencyProfile(initial=6, min_workers=4, max_workers=8),
    },
    "高": {
        "daily": ConcurrencyProfile(initial=12, min_workers=4, max_workers=16),
        "minute": ConcurrencyProfile(initial=8, min_workers=4, max_workers=12),
    },
}


def _auto_mode() -> str:
    """自动模式：按 CPU 核数选择低/中/高档位。"""
    cpu = os.cpu_count() or 4
    if cpu <= 4:
        return "低"
    if cpu <= 8:
        return "中"
    return "高"


def resolve_perf_mode() -> str:
    """读取设置中的性能模式；未配置或读取失败时使用自动。"""
    try:
        from PyQt5.QtCore import QSettings
        from engine.app_settings import INI_FORMAT, INI_PATH
        from ui.settings_schema import get_setting   # 延迟导入，避免 engine→ui→engine 循环
        mode = get_setting(QSettings(INI_PATH, INI_FORMAT), "perf_mode")
        if mode in _PROFILES:
            return mode
    except Exception:
        pass
    return "自动"


def build_profile(kind: str, perf_mode=None, explicit_workers=None):
    """构建并发档位。

    explicit_workers 仅用于保持旧调用兼容：显式传入 num_workers 时，
    以该值作为初始值，并扩大上限到至少该值，避免破坏既有测试与调用方。
    """
    mode = perf_mode or resolve_perf_mode()
    if mode == "自动":
        mode = _auto_mode()
    base = _PROFILES.get(mode, _PROFILES["中"])[kind]
    if explicit_workers is None:
        return base
    workers = max(1, int(explicit_workers))
    return ConcurrencyProfile(
        initial=workers,
        min_workers=min(base.min_workers, workers),
        max_workers=max(base.max_workers, workers),
    )


def is_timeout_exception(exc) -> bool:
    """轻量识别超时异常，用于区分普通失败与连接超时。"""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return "timeout" in name or "timed out" in text or "timedout" in text


class DownloadConcurrencyController:
    """下载并发健康闭环：快速降档、慢速升档、批次边界生效。"""

    def __init__(self, profile: ConcurrencyProfile):
        self.min_workers = profile.min_workers
        self.max_workers = profile.max_workers
        self.current = max(
            self.min_workers,
            min(profile.initial, self.max_workers),
        )
        self._consecutive_degrade = 0

    def halve(self) -> bool:
        """看门狗手动降档；返回是否发生变化。"""
        old = self.current
        if old > self.min_workers:
            self.current = max(self.min_workers, old // 2)
            return True
        return False

    def observe(self, attempted: int, failed: int, timeouts: int = 0,
                write_errors: int = 0) -> dict:
        """根据一个完整下载批次的结果调整并发。"""
        old = self.current
        if attempted <= 0:
            return {
                "changed": False, "old": old, "new": old,
                "action": "keep", "reason": "无有效任务",
            }

        fail_rate = failed / attempted
        timeout_limit = max(3, self.current // 2)
        should_degrade = fail_rate > 0.30 or timeouts >= timeout_limit

        if should_degrade:
            self._consecutive_degrade += 1
            if self._consecutive_degrade >= 2:
                new = self.min_workers
                action = "force_min"
                reason = "连续两批异常，降至最低并发"
            else:
                new = max(self.min_workers, old // 2)
                action = "down"
                reason = "失败率或超时过高，并发减半"
        elif failed == 0 and timeouts == 0 and write_errors == 0:
            self._consecutive_degrade = 0
            if old < self.max_workers:
                new = min(self.max_workers, old + 2)
                action = "up"
                reason = "本批健康，并发 +2"
            else:
                new = old
                action = "at_max"
                reason = "已达到当前档位上限"
        else:
            self._consecutive_degrade = 0
            new = old
            action = "keep"
            reason = "存在非致命失败，保持当前并发"

        self.current = new
        return {
            "changed": old != new, "old": old, "new": new,
            "action": action, "reason": reason,
        }
