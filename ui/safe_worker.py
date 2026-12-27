# -*- coding: utf-8 -*-
"""SafeWorker：后台线程基类，未捕获异常对外可见（P4 Task8）。

各 worker 现有 try/except 保留（不重复捕获），基类只兜底"未捕获异常"：
emit sig_error → 主窗口状态栏提示 + 日志，避免任务静默失败。
"""
from PyQt5.QtCore import QThread, pyqtSignal


class SafeWorker(QThread):
    """QThread 基类：run() 只兜未捕获异常；子类实现 _run() 替代 run()。"""

    sig_error = pyqtSignal(str)

    def run(self):
        try:
            self._run()
        except Exception as e:
            try:
                self.sig_error.emit(str(e))
            except Exception:
                pass