# -*- coding: utf-8 -*-
"""分钟线下载后台线程（QThread），与 DownloadWorker 同样式：锁/信号。

auto_repair=True 时：先构建缺口计划 → 定点 repair → 失败备案并全量保底。
"""
from PyQt5.QtCore import QThread, pyqtSignal

from engine.downloader import try_acquire_download, release_download


class MinuteDownloadWorker(QThread):
    sig_progress = pyqtSignal(int, int)
    sig_log = pyqtSignal(str)
    sig_finished = pyqtSignal(dict)

    def __init__(self, data_dir, periods, depth_days=22, start_date="", end_date="",
                 auto_repair=False, repair_depth=60, post_audit=False, parent=None):
        super().__init__(parent)
        self.data_dir, self.periods = data_dir, periods
        self.depth_days, self.start_date, self.end_date = depth_days, start_date, end_date
        self.auto_repair, self.repair_depth = auto_repair, repair_depth
        # 一键维护「分钟线之后做审查/去重」：True 时在下载/修复完成后顺延执行
        self.post_audit = post_audit
        self._engine = None

    def run(self):
        if not try_acquire_download():
            self.sig_log.emit("[分钟] 已有下载在进行，本次跳过")
            self.sig_finished.emit({"error": "busy"})
            return
        try:
            from engine.minute_downloader import MinuteDownloader
            self._engine = MinuteDownloader(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit(m),
                on_progress=lambda c, t: self.sig_progress.emit(c, t))
            if self.auto_repair:
                result = self._run_auto_repair()
            else:
                result = self._engine.download(self.periods, self.depth_days,
                                               self.start_date, self.end_date)
            if self.post_audit and not result.get("error"):
                result["audit"] = self._run_post_audit()
            self.sig_finished.emit(result)
        except Exception as e:
            self.sig_log.emit(f"[分钟] 下载异常: {e}")
            self.sig_finished.emit({"error": str(e)})
        finally:
            release_download()

    def _run_auto_repair(self):
        from engine.minute_sync import (build_minute_repair_plan,
                                        plan_has_issues, format_plan_summary)
        codes_by_period, summary = build_minute_repair_plan(
            self.data_dir, self.periods, depth_days=self.depth_days,
            repair_depth=self.repair_depth,
            on_log=lambda m: self.sig_log.emit(m),
            # 规划阶段（全市场读盘）按 10% 上报，刷新任务心跳防看门狗误杀
            on_progress=lambda c, t: self.sig_progress.emit(c, t))
        if not plan_has_issues(summary):
            from engine.minute_ledger import clear_minute_fallback
            if clear_minute_fallback(self.data_dir):
                self.sig_log.emit("[分钟] 分钟线已无缺口，自动清理失败备案")
            self.sig_log.emit("[分钟] 本地分钟线已覆盖最近窗口，无需下载")
            return {"mode": "skip", "periods": {}, "error": None}
        self.sig_log.emit("[分钟] 缺口规划: " + format_plan_summary(summary))
        result = self._engine.repair_with_fallback(
            codes_by_period, depth_days=self.depth_days,
            repair_depth=self.repair_depth, periods=self.periods)
        return self._normalize_repair_result(result)

    def _run_post_audit(self):
        """分钟线补齐后的完整性审查与去重（沿用下载器同口径，顺延到分钟线之后）。"""
        try:
            from engine.data_health import run_post_download_audit
            self.sig_log.emit("[审查] 分钟线已补齐，开始完整性审查与去重...")
            audit = run_post_download_audit(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit("[审查] " + m),
                minute_depth_days=self.depth_days,
                minute_repair_depth=self.repair_depth,
                minute_periods=tuple(self.periods or (1,)))
            dedupe = audit.get("dedupe") or {}
            if dedupe.get("rewritten") or dedupe.get("duplicates_removed"):
                self.sig_log.emit(
                    "[审查] 去重: 扫描 %d，重写 %d，清除重复 %d，错误 %d" % (
                        dedupe.get("scanned", 0), dedupe.get("rewritten", 0),
                        dedupe.get("duplicates_removed", 0), dedupe.get("errors", 0)))
            self.sig_log.emit("[审查] 完成: %s" % audit["report"].summary().replace("\n", " | "))
            return {"dedupe": dedupe}
        except Exception as e:
            self.sig_log.emit(f"[审查] 异常: {e}")
            return {}

    def _normalize_repair_result(self, result):
        out = {"mode": "repair", "periods": {}, "error": result.get("error")}
        for period, st in (result.get("periods") or {}).items():
            out["periods"][period] = {
                "success": st.get("ok", 0),
                "skipped": st.get("unchanged", 0),
                "failed": st.get("fail", 0),
                "no_data": 0,
                "coverage": {},
                "fail_codes": st.get("fail_codes") or [],
            }
        return out

    def abort(self):
        if self._engine is not None:
            self._engine.abort()
