# -*- coding: utf-8 -*-
"""调用级硬时限工具。

Windows 没有 signal.alarm，可移植的硬上限只有「守护线程 + join」：
超时后调用方按默认值继续，被放弃的线程以守护线程身份随进程结束。
"""
import threading
from typing import Any, Callable, TypeVar

_T = TypeVar("_T")


def call_with_deadline(
    fn: Callable[..., _T],
    timeout_seconds: float,
    *args: Any,
    default: _T = None,
    **kwargs: Any,
) -> _T:
    """在守护线程执行 fn(*args, **kwargs)，超过 timeout_seconds 返回 default。

    线程内抛出的异常会原样重新抛出，由调用方决定如何兜底。
    """
    box: dict = {}

    def _run() -> None:
        try:
            box["result"] = fn(*args, **kwargs)
        except Exception as exc:
            box["error"] = exc

    th = threading.Thread(target=_run, daemon=True, name="deadline")
    th.start()
    th.join(timeout_seconds)
    if th.is_alive():
        return default
    error = box.get("error")
    if error is not None:
        raise error
    return box.get("result", default)
