# -*- coding: utf-8 -*-
"""分钟线下载的独立进程 worker（第 3 步：把批量下载移出 UI 进程的 GIL）。

父进程的 MinuteDownloadProcessWorker 只是 QThread 中的“通信线程”：它不做任何
下载/解析/写盘，只轮询 Pipe 消息并转发 Qt 信号。真正的下载在 multiprocessing
子进程里调用现有 MinuteDownloadWorker.run()，因此复用全部原下载/分块/断点逻辑。
"""
import multiprocessing as mp
import threading

from PyQt5.QtCore import QThread, pyqtSignal


def _child_entry(msg_conn, ctrl_conn, kwargs):
    """子进程入口：构造原 MinuteDownloadWorker 并 run()，把 Qt 信号转成 Pipe 消息。"""
    try:
        from PyQt5.QtCore import QCoreApplication
        QCoreApplication.instance() or QCoreApplication([])
        from engine.minute_worker import MinuteDownloadWorker
        w = MinuteDownloadWorker(use_global_lock=False, **kwargs)
        w.sig_progress.connect(lambda c, t: msg_conn.send(("progress", c, t)))
        w.sig_log.connect(lambda m: msg_conn.send(("log", m)))
        w.sig_heartbeat.connect(lambda: msg_conn.send(("heartbeat",)))
        w.sig_chunk.connect(lambda i, n, s, e: msg_conn.send(("chunk", i, n, s, e)))
        sent = {"done": False}

        def _fin(r):
            sent["done"] = True
            msg_conn.send(("finished", r))

        w.sig_finished.connect(_fin)

        def _watch():
            while True:
                try:
                    if ctrl_conn.poll(0.2):
                        m = ctrl_conn.recv()
                        if m == "abort":
                            w.abort()
                            return
                except (EOFError, OSError):
                    return

        threading.Thread(target=_watch, daemon=True).start()
        w.run()
        if not sent["done"]:
            msg_conn.send(("finished", {"error": "子进程未返回结果"}))
    except Exception as e:  # 子进程异常也要给父进程一个 finished，避免 UI 永远等
        try:
            msg_conn.send(("log", f"[分钟] 下载子进程异常: {e}"))
            msg_conn.send(("finished", {"error": str(e)}))
        except Exception:
            pass


class MinuteDownloadProcessWorker(QThread):
    """与 MinuteDownloadWorker 同信号接口；下载在独立 Python 进程执行。"""
    sig_progress = pyqtSignal(int, int)
    sig_log = pyqtSignal(str)
    sig_chunk = pyqtSignal(int, int, str, str)
    sig_finished = pyqtSignal(dict)
    sig_heartbeat = pyqtSignal()

    def __init__(self, data_dir, periods, depth_days=22, start_date="", end_date="",
                 auto_repair=False, repair_depth=60, post_audit=False, parent=None,
                 stock_list=None, use_global_lock=True):
        super().__init__(parent)
        self._kwargs = dict(
            data_dir=data_dir, periods=list(periods), depth_days=depth_days,
            start_date=start_date, end_date=end_date, auto_repair=auto_repair,
            repair_depth=repair_depth, post_audit=post_audit,
            stock_list=list(stock_list) if stock_list else None,
        )
        self._use_global_lock = bool(use_global_lock)
        self._ctrl_parent = None
        self._proc = None

    def run(self):
        # 父进程仍持全市场下载锁：防止旧的进程内 worker / 其他自动下载同时写同一批文件。
        from engine.downloader import try_acquire_download, release_download
        if self._use_global_lock and not try_acquire_download("minute"):
            self.sig_log.emit("[分钟] 已有下载在进行，本次跳过")
            self.sig_finished.emit({"error": "busy"})
            return
        try:
            self._run_process()
        finally:
            if self._use_global_lock:
                release_download()

    def _run_process(self):
        ctx = mp.get_context("spawn")
        # Pipe(duplex=False) 返回 (recv, send)
        ctrl_child, ctrl_parent = ctx.Pipe(duplex=False)
        msg_parent, msg_child = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_child_entry, args=(msg_child, ctrl_child, self._kwargs),
                           daemon=True)
        try:
            proc.start()
            ctrl_child.close()
            msg_child.close()
            self._ctrl_parent = ctrl_parent
            self._proc = proc
            got_finished = False
            while True:
                if msg_parent.poll(0.1):
                    m = msg_parent.recv()
                    kind = m[0]
                    if kind == "progress":
                        self.sig_progress.emit(m[1], m[2])
                    elif kind == "log":
                        self.sig_log.emit(m[1])
                    elif kind == "heartbeat":
                        self.sig_heartbeat.emit()
                    elif kind == "chunk":
                        self.sig_chunk.emit(m[1], m[2], m[3], m[4])
                    elif kind == "finished":
                        got_finished = True
                        self.sig_finished.emit(m[1] if isinstance(m[1], dict) else {})
                        break       # 收到 finished 立刻结束；不能等 pipe EOF，否则 recv 抛 EOFError 会重发错误 finished
                if proc.exitcode is not None and not msg_parent.poll():
                    break
            try:
                proc.join(2)
            except Exception:
                pass
            if not got_finished:
                self.sig_log.emit("[分钟] 下载子进程异常退出")
                self.sig_finished.emit({"error": "子进程异常退出"})
        except Exception as e:
            self.sig_log.emit(f"[分钟] 下载子进程启动失败: {e}")
            self.sig_finished.emit({"error": str(e)})
        finally:
            try:
                ctrl_parent.close()
            except Exception:
                pass

    def abort(self):
        """父进程停止：通过控制 Pipe 让子进程里的下载引擎 abort（当前股票结束后停）。"""
        try:
            if self._ctrl_parent is not None:
                self._ctrl_parent.send("abort")
        except Exception:
            pass

    def force_stop(self, grace_s=1.0, kill_wait_s=1.0):
        """退出超时兜底：再 abort，宽限后 terminate → kill 子进程。

        正常“停止”按钮仍走 abort（当前股票做完）；只有退出等待超时才走到这里。
        子进程写盘是临时文件+原子替换，强制结束不会留下半截文件；下载断点仍在本地文件里。
        """
        try:
            self.abort()
        except Exception:
            pass
        proc = getattr(self, "_proc", None)
        if proc is None:
            return
        try:
            if proc.is_alive():
                proc.join(float(grace_s))
            if proc.is_alive():
                try:
                    self.sig_log.emit("[分钟] 退出超时，强制结束下载子进程")
                except Exception:
                    pass
                try:
                    proc.terminate()
                except Exception:
                    pass
                proc.join(float(kill_wait_s))
            if proc.is_alive():
                try:
                    proc.kill()
                except Exception:
                    pass
                proc.join(1.0)
        except Exception:
            pass
