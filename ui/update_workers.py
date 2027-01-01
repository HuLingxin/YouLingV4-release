# -*- coding: utf-8 -*-
"""退出清理与一键更新后台 worker（从 main_window 拆出）。"""
import os

from PyQt5.QtCore import pyqtSignal

from config import APP_VERSION, ROOT_DIR
from ui.safe_worker import SafeWorker


class _ExitCleanupWorker(SafeWorker):
    """托盘退出清理线程：隐藏 UI 后在后台停调度器、等待任务并释放进程池。"""

    def _run(self):
        parent = self.parent()
        if parent is None:
            return
        try:
            parent._do_exit_cleanup()
        except Exception as e:
            try:
                parent._log(f"[退出] 清理异常: {e}")
            except Exception:
                pass

# ========== SettingsDialog ==========

class _OneClickUpdateWorker(SafeWorker):
    """一键更新后台线程：本地更新包或远端发布版 → 下载校验 → staging。

    只做「准备」：远端检查、下载校验、解压到 temp/update/staged。真正的文件
    替换由独立进程完成（engine.updater.spawn_helper）——程序运行中无法替换自身。
    """

    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int)
    sig_staged = pyqtSignal(str, str)

    def __init__(self, parent=None, token="", local=False):
        super().__init__(parent)
        self._token = str(token or "").strip()
        self._local = bool(local)

    def _log(self, text):
        self.sig_log.emit("[更新] " + str(text))

    def _run(self):
        from engine import updater
        root = str(ROOT_DIR)
        if self._local:
            picked = updater.pick_local_package(
                os.path.join(root, updater.UPDATES_DIR_NAME), APP_VERSION)
            if not picked:
                self._log("updates 文件夹里没有比当前版本更新的更新包")
                return
            version, zip_path = picked
            self._log("使用本地更新包: %s（%s）" % (os.path.basename(zip_path), version))
        else:
            if not self._token:
                self._log("未配置更新令牌，无法自动更新；"
                          "可把更新包放进 updates 文件夹后用「从本地更新包安装」")
                return
            self._log("正在检查最新发布版...")
            info = updater.check_latest(self._token)
            if not updater.is_newer(info.version, APP_VERSION):
                self._log("已是最新版本 %s" % APP_VERSION)
                return
            version = info.version
            name = info.asset_name or ("YouLingV4.1_%s.zip" % version.lstrip("Vv"))
            zip_path = os.path.join(root, updater.UPDATE_TEMP_REL, name)
            self._log("发现新版本 %s，开始下载..." % version)
            updater.download_asset(
                info.asset_api_url or info.asset_url, zip_path, token=self._token,
                expected_sha256=info.sha256, expected_size=info.size,
                progress=lambda done, total: self.sig_progress.emit(done, total))

        staged_dir = os.path.join(root, updater.UPDATE_TEMP_REL, "staged")
        self._log("校验更新包...")
        stage = updater.stage_package(zip_path, staged_dir)
        ready = stage.version or version
        if not updater.is_newer(ready, APP_VERSION):
            self._log("更新包版本 %s 不高于当前版本 %s，已忽略" % (ready, APP_VERSION))
            return
        self._log("更新包就绪: %s（%d 个文件）" % (ready, len(stage.files)))
        self.sig_staged.emit(ready, staged_dir)



# ========== MainWindow ==========

