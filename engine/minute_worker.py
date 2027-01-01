# -*- coding: utf-8 -*-
"""分钟线下载后台线程（QThread），与 DownloadWorker 同样式：锁/信号。

auto_repair=True 时：先构建缺口计划 → 定点 repair → 失败备案并全量保底。
"""
from PyQt5.QtCore import QThread, pyqtSignal
from datetime import datetime, timedelta
import time

from engine.downloader import try_acquire_download, release_download


class MinuteDownloadWorker(QThread):
    sig_progress = pyqtSignal(int, int)
    sig_log = pyqtSignal(str)
    sig_finished = pyqtSignal(dict)
    sig_chunk = pyqtSignal(int, int, str, str)   # 自动分块：第 i/总块数, 起止日期
    sig_heartbeat = pyqtSignal()                  # 看门狗心跳：不节流，UI 进度才节流

    # 大跨度自动分块：目的=降低单次内存峰值、允许块间停止/接续，不改变总下载量。
    _CHUNK_TRADE_DAYS = 20

    def __init__(self, data_dir, periods, depth_days=22, start_date="", end_date="",
                 auto_repair=False, repair_depth=60, post_audit=False, parent=None,
                 stock_list=None, use_global_lock=True):
        super().__init__(parent)
        self.data_dir, self.periods = data_dir, periods
        self.depth_days, self.start_date, self.end_date = depth_days, start_date, end_date
        self.auto_repair, self.repair_depth = auto_repair, repair_depth
        # 仅下载指定股票（"仅当前股票"）：不传=全市场，保持旧行为
        self.stock_list = list(stock_list) if stock_list else None
        # 小范围自动分时补数用 False：不占全市场下载锁，不能挡住用户手动「数据→分钟线」
        self._use_global_lock = bool(use_global_lock)
        self._chunks = self._split_date_chunks()
        # 一键维护「分钟线之后做审查/去重」：True 时在下载/修复完成后顺延执行
        self.post_audit = post_audit
        self._engine = None
        self._last_progress_emit = 0.0

    def _emit_progress(self, c, t):
        """进度 UI 最多 2 次/秒；sig_heartbeat 每个进度都发（看门狗不能因节流误判）。
        首尾与连接阶段(-1)必须发，保证进度条/连接提示不留旧值。"""
        try:
            self.sig_heartbeat.emit()
            now = time.monotonic()
            if c < 0 or (t and c >= t) or (now - self._last_progress_emit) >= 0.5:
                self._last_progress_emit = now
                self.sig_progress.emit(c, t)
        except Exception:
            pass

    def _split_date_chunks(self):
        """把显式日期区间按交易日切成 <=20 日的小块；无区间/小块返回 []（走原逻辑）。"""
        if not self.start_date or not self.end_date:
            return []
        try:
            sd = datetime.strptime(self.start_date, "%Y%m%d")
            ed = datetime.strptime(self.end_date, "%Y%m%d")
        except Exception:
            return []
        if sd > ed:
            return []
        try:
            from domain.calendar import is_trade_day
        except Exception:
            return []
        days = []
        d = sd
        while d <= ed:
            try:
                if is_trade_day(d):
                    days.append(d)
            except Exception:
                pass
            d += timedelta(days=1)
        if len(days) <= self._CHUNK_TRADE_DAYS:
            return []
        chunks = []
        for i in range(0, len(days), self._CHUNK_TRADE_DAYS):
            chunks.append((days[i].strftime("%Y%m%d"),
                           days[min(i + self._CHUNK_TRADE_DAYS - 1, len(days) - 1)].strftime("%Y%m%d")))
        return chunks

    @staticmethod
    def _merge_chunk_result(acc, r):
        """合并多个块的统计（success/skipped/failed/no_data、coverage、fail_codes）。"""
        if acc is None:
            return r
        if r.get("error"):
            acc["error"] = "; ".join(x for x in (acc.get("error"), str(r["error"])) if x)
        for period, st in (r.get("periods") or {}).items():
            a = acc.setdefault("periods", {}).setdefault(period, {
                "success": 0, "skipped": 0, "failed": 0, "no_data": 0,
                "coverage": {}, "fail_codes": []})
            for k in ("success", "skipped", "failed", "no_data"):
                a[k] = int(a.get(k, 0) or 0) + int(st.get(k, 0) or 0)
            ca = a.setdefault("coverage", {})
            cs = st.get("coverage") or {}
            for k in ("min_date", "max_date"):
                v = cs.get(k)
                if not v:
                    continue
                if not ca.get(k) or (v < ca[k] if k == "min_date" else v > ca[k]):
                    ca[k] = v
            fc = st.get("fail_codes") or []
            if isinstance(fc, (list, tuple)):
                a["fail_codes"] = list(dict.fromkeys(list(a.get("fail_codes") or []) + list(fc)))
        return acc

    def _run_download_chunked(self):
        """逐块调用原有 download；本地文件/台账仍是断点，所以每块都按缺口重新规划。"""
        acc = None
        for idx, (s, e) in enumerate(self._chunks, 1):
            if self._engine is not None and getattr(self._engine, "_stop", None) is not None \
                    and self._engine._stop.is_set():
                break
            self.sig_chunk.emit(idx, len(self._chunks), s, e)
            self.sig_log.emit(f"[分钟] 自动分块 {idx}/{len(self._chunks)}: {s}~{e}")
            r = self._engine.download(self.periods, self.depth_days, s, e,
                                      stock_list=self.stock_list)
            acc = self._merge_chunk_result(acc, r)
            if r.get("error"):
                break
        if acc is None:
            return {"periods": {}, "error": None}
        return acc

    def run(self):
        if self._use_global_lock and not try_acquire_download("minute"):
            self.sig_log.emit("[分钟] 已有下载在进行，本次跳过")
            self.sig_finished.emit({"error": "busy"})
            return
        try:
            from engine.minute_downloader import MinuteDownloader
            self._engine = MinuteDownloader(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit(m),
                on_progress=self._emit_progress)
            # 第1步资源预算：全市场分钟下载最多 2 线程（比原 perf 档低，换 UI 不卡；不影响数据正确性）
            try:
                self._engine.num_workers = min(int(self._engine.num_workers or 0) or 2, 2)
            except Exception:
                pass
            # 空闲自动加速（设置项默认开）：busy 2；键鼠空闲且 CPU 不高时闸门放到 8
            try:
                from engine.app_settings import qsettings
                _idle_on = bool(qsettings().value(
                    "task/minute_download/idle_boost", True, type=bool))
                self._engine.enable_idle_speed(_idle_on, busy=2, idle_max=8)
                self._engine.begin_idle_gate()
            except Exception:
                pass
            if self.auto_repair:
                result = self._run_auto_repair()
            elif self._chunks:
                # 大跨度：按 20 个交易日分块，一块跑完落盘再做下一块（可中断、内存低）
                result = self._run_download_chunked()
            else:
                result = self._engine.download(self.periods, self.depth_days,
                                               self.start_date, self.end_date,
                                               stock_list=self.stock_list)
            if self.post_audit and not result.get("error"):
                result["audit"] = self._run_post_audit()
            self.sig_finished.emit(result)
        except Exception as e:
            self.sig_log.emit(f"[分钟] 下载异常: {e}")
            self.sig_finished.emit({"error": str(e)})
        finally:
            try:
                if self._engine is not None:
                    self._engine.end_idle_gate()
            except Exception:
                pass
            if self._use_global_lock:
                release_download()

    def _run_auto_repair(self):
        from engine.minute_sync import (build_minute_repair_plan,
                                        plan_has_issues, format_plan_summary)
        codes_by_period, summary = build_minute_repair_plan(
            self.data_dir, self.periods, depth_days=self.depth_days,
            repair_depth=self.repair_depth,
            on_log=lambda m: self.sig_log.emit(m),
            # 规划阶段（全市场读盘）按 10% 上报，刷新任务心跳防看门狗误杀
            on_progress=self._emit_progress)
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
