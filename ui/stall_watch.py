# -*- coding: utf-8 -*-
"""主线程卡顿检测（P4 Task7）：只记录现场，不自动恢复。

主窗口 QTimer 每 1s 刷新心跳；独立 daemon 线程每 5s 检查心跳距今是否
超过阈值（默认 10s），超过则抓主线程堆栈写日志。心跳与检测都用
time.monotonic()（不受系统改时间影响），并用 is_suspend_gap() 识别整机
休眠/进程挂起，避免睡醒后把断档误报成卡顿。纯函数放本模块便于测试。
"""
import sys
import threading

# 监控线程轮询间隔（秒）。主窗口 sleep 与 is_suspend_gap 的判定共用同一基准。
POLL_INTERVAL_S = 5.0


def is_stalled(last_tick: float, now: float, threshold: float = 10.0) -> bool:
    """主线程心跳距今超过阈值 → 判定疑似卡顿。"""
    return (now - last_tick) > threshold


def is_suspend_gap(loop_gap: float, cpu_gap: float,
                   interval: float = POLL_INTERVAL_S,
                   tolerance: float = 2.0, slack: float = 1.0,
                   cpu_ratio: float = 0.2) -> bool:
    """缺口是否由「整机休眠 / 进程被挂起」造成，而非主线程卡死。

    监控线程自己也有 sleep(interval) 节拍：只有整个进程一起停摆，它的循环间隔才会
    被拉长（`loop_gap`）。再加一道 CPU 证据区分两种“停摆”：

    - 休眠/挂起：wall 时间在走、进程几乎没消耗 CPU（`cpu_gap` 远小于 `loop_gap`）；
    - 真正卡死（如主线程持 GIL 的长计算）：进程 CPU 会随 `loop_gap` 一起涨。

    所以只有“监控线程也被拖慢 + 期间几乎不耗 CPU”才判挂起。其它线程（扫描/下载）
    占用的 CPU 会抬高 `cpu_gap`，只会让判定更保守（倾向照常上报），不会掩盖真实卡顿。

    边界：整机被拖慢但几乎不耗 CPU 的场景（极端缺页、整机卡死）会被当作挂起跳过这
    一轮；下一轮监控恢复正常后，主线程若仍无心跳仍会照常上报。
    """
    if loop_gap <= interval * tolerance + slack:
        return False
    return cpu_gap < loop_gap * cpu_ratio


def capture_main_thread_stack() -> str:
    """抓取主线程调用栈摘要（只读，不影响运行）。"""
    frames = sys._current_frames()
    main_ident = threading.main_thread().ident
    frame = next((f for ident, f in frames.items() if ident == main_ident), None)
    if frame is None:
        return ""
    lines = []
    f = frame
    while f is not None:
        lines.append("%s:%d %s" % (f.f_code.co_filename, f.f_lineno, f.f_code.co_name))
        f = f.f_back
    return "\n".join(lines)
