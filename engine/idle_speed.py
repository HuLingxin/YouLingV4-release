# -*- coding: utf-8 -*-
"""分钟线下载：空闲自动加速闸门。

主判断：Windows 键鼠最后输入时间（GetLastInputInfo）。
- 连续 60 秒无键鼠输入、且 CPU 不高 → 放开到 idle 并发（默认 8）；
- 最近 3 秒有键鼠输入 → 立刻回到 busy 并发（默认 2）；
- 系统 CPU 过高（>=80%，或从高位未降到 70% 以下）→ 即使键鼠空闲也不加速。

闸门只控制“同时在下载的股票数”：已发出的请求不中断，减少 limit 后新任务自然等待。
不改账本/断点/原子写等下载语义。
"""
import ctypes
import threading
import time
from ctypes import wintypes


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class _FILETIME(ctypes.Structure):
    _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]


def idle_seconds() -> float:
    """距离上次键鼠输入的秒数；取不到时返回 0（保守：视为正在使用）。"""
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        k32 = ctypes.windll.kernel32
        try:
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            tick = int(k32.GetTickCount64()) & 0xFFFFFFFF
        except Exception:
            tick = int(k32.GetTickCount()) & 0xFFFFFFFF
        return max(0.0, ((tick - int(info.dwTime)) & 0xFFFFFFFF) / 1000.0)
    except Exception:
        return 0.0


def _filetime_value(ft: _FILETIME) -> int:
    return (int(ft.high) << 32) | int(ft.low)


class _CpuSampler:
    """两次 GetSystemTimes 差分算整机 CPU 使用率（不依赖 psutil）。"""

    def __init__(self):
        self._prev = None

    def percent(self):
        try:
            idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return None
            cur = (_filetime_value(idle), _filetime_value(kernel), _filetime_value(user))
            prev = self._prev
            self._prev = cur
            if prev is None:
                return None
            total = (cur[1] - prev[1]) + (cur[2] - prev[2])
            idle_delta = cur[0] - prev[0]
            if total <= 0:
                return None
            return max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / float(total))))
        except Exception:
            return None


class IdleSpeedGate:
    """动态并发上限：idle 时放到 idle_limit，用户操作时降到 busy_limit。"""

    def __init__(self, busy_limit=2, idle_limit=8, on_log=None,
                 idle_enter_s=60.0, idle_exit_s=3.0,
                 cpu_high=80.0, cpu_low=70.0, sample_s=2.0):
        self.busy_limit = max(1, int(busy_limit))
        self.idle_limit = max(self.busy_limit, int(idle_limit))
        self._on_log = on_log
        self._idle_enter_s = float(idle_enter_s)
        self._idle_exit_s = float(idle_exit_s)
        self._cpu_high = float(cpu_high)
        self._cpu_low = float(cpu_low)
        self._sample_s = max(0.5, float(sample_s))
        self._cond = threading.Condition()
        self._limit = self.busy_limit
        self._active = 0
        self._closed = False
        self._stop = threading.Event()
        self._thread = None
        self._cpu_sampler = _CpuSampler()
        self._cpu_guard = False
        self._backoff_until = 0.0

    @property
    def limit(self):
        with self._cond:
            return self._limit

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop,
                                        name="minute-idle-speed", daemon=True)
        self._thread.start()

    def _log(self, msg):
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def _set_limit(self, new, reason):
        new = max(1, min(self.idle_limit, int(new)))
        with self._cond:
            old = self._limit
            if old == new:
                return
            self._limit = new
            self._cond.notify_all()
        self._log(f"[分钟] {reason} 并发 {old} → {new}")

    def _loop(self):
        while not self._stop.wait(self._sample_s):
            try:
                idle = idle_seconds()
                cpu = self._cpu_sampler.percent()
                cur = self.limit
                if idle < self._idle_exit_s:
                    # 用户回来了：立刻降到低速；已发出的请求不打断
                    self._cpu_guard = False
                    self._set_limit(self.busy_limit, "检测到键鼠输入，回到低速")
                    continue
                # CPU 保护：高时压住，回落到低位才解除（防 75% 附近抖动）
                if cpu is not None and cpu >= self._cpu_high:
                    self._cpu_guard = True
                elif cpu is not None and cpu <= self._cpu_low:
                    self._cpu_guard = False
                if self._cpu_guard:
                    self._set_limit(self.busy_limit, f"CPU 偏高({cpu:.0f}%)，暂不加速")
                    continue
                if time.monotonic() < self._backoff_until:
                    self._set_limit(self.busy_limit, "下载失败/超时保护中，暂不加速")
                    continue
                if idle >= self._idle_enter_s:
                    self._set_limit(self.idle_limit, "键鼠空闲，空闲加速")
                # idle 在 3~60 秒之间：保持当前档，避免临界抖动
            except Exception:
                pass

    def backoff(self, seconds=600.0):
        """自适应批次失败/超时：空闲档也暂时压回 busy，过保护期且仍空闲再试。"""
        with self._cond:
            self._backoff_until = time.monotonic() + max(1.0, float(seconds))
        self._set_limit(self.busy_limit, "下载失败/超时，暂时回到低速")

    def acquire(self, stop_event=None) -> bool:
        """占用一个下载名额；关闭/取消时返回 False。"""
        with self._cond:
            while self._active >= self._limit:
                if self._closed or self._stop.is_set() or (
                        stop_event is not None and stop_event.is_set()):
                    return False
                self._cond.wait(0.2)
            if self._closed or self._stop.is_set() or (
                    stop_event is not None and stop_event.is_set()):
                return False
            self._active += 1
            return True

    def release(self):
        with self._cond:
            if self._active > 0:
                self._active -= 1
                self._cond.notify_all()

    def close(self):
        with self._cond:
            self._closed = True
            self._stop.set()
            self._cond.notify_all()
        t = self._thread
        if t is not None and t.is_alive():
            try:
                t.join(timeout=2.0)
            except Exception:
                pass
