# -*- coding: utf-8 -*-
"""全市场分钟线下载：复用日线下载的连接/IP/线程源机制，独立并发与增量逻辑。"""
import os
import threading
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

import pandas as pd

from data.minute_store import (minute_path, read_minute_file, write_minute_file,
                               row_to_minute_record, minute_ts_date, MINUTE_PERIODS,
                               encode_minute_ts)
from engine.downloader import (_resolve_ips, _get_thread_source, _clear_thread_source,
                               _cleanup_thread_sources, _is_a_share, _market_sub,
                               MootdxSource, PyTdxSource, EltdxSource)
from engine.conn_manager import build_connect_plan
from engine.download_adaptive import (
    build_profile, DownloadConcurrencyController, is_timeout_exception)
from engine.minute_ledger import (clear_minute_fallback, order_periods,
                                  record_minute_period)

_BARS_PER_DAY = {1: 240, 15: 16}
_TDX_CATEGORY = {1: 8, 15: 1}  # 周期 -> TDX category(8=1分,1=15分)


class MinuteDownloader:
    def __init__(self, data_dir, on_log=None, on_progress=None,
                 num_workers=None, source_order=None, perf_mode=None):
        self.data_dir = data_dir
        self.on_log = on_log or (lambda m: None)
        self.on_progress = on_progress or (lambda c, t: None)
        self._worker_controller = DownloadConcurrencyController(
            build_profile("minute", perf_mode=perf_mode, explicit_workers=num_workers)
        )
        self.num_workers = self._worker_controller.current
        self._timeout_failures = 0
        self._stop = threading.Event()
        self._connect_failed_until = 0.0
        self._connect_lock = threading.Lock()
        self._plan = None  # 主连接成功后构建的连接计划
        # 空闲自动加速（默认关，由 MinuteDownloadWorker 按设置启用）
        self._idle_speed_enabled = False
        self._idle_busy = 2
        self._idle_max = 8
        self._idle_gate = None

    def abort(self):
        self._stop.set()

    def halve_workers(self):
        """看门狗降级：并发减半（下限 4）。"""
        old = self.num_workers
        if self._worker_controller.halve():
            self.num_workers = self._worker_controller.current
            self._log(f"看门狗降级: workers {old} -> {self.num_workers}")
            return True
        return False

    def _observe_workers(self, label, attempted, failed, timeouts, write_errors=0):
        """批次结束后更新自适应并发，并输出一条精简日志。

        空闲加速开启时有效并发只由 IdleSpeedGate 决定：这里不再改 num_workers
        和它抢；批次失败/超时只通知闸门短暂回到低速（失败保护）。
        """
        result = self._worker_controller.observe(
            attempted=attempted, failed=failed,
            timeouts=timeouts, write_errors=write_errors)
        old = result["old"]
        gate = getattr(self, "_idle_gate", None)
        if gate is not None and self._idle_speed_enabled:
            if result.get("action") in ("down", "force_min"):
                try:
                    gate.backoff(600.0)
                except Exception:
                    pass
            if result["changed"]:
                self._log(
                    f"[自适应并发] {label} 成功/失败/超时/写错 "
                    f"{attempted - failed}/{failed}/{timeouts}/{write_errors} "
                    f"-> 并发由空闲闸门控制（建议 {old} -> {result['new']}）")
            return result
        self.num_workers = self._worker_controller.current
        if result["changed"]:
            self._log(
                f"[自适应并发] {label} 成功/失败/超时/写错 "
                f"{attempted - failed}/{failed}/{timeouts}/{write_errors} "
                f"-> 并发 {old} -> {result['new']}")
        return result

    def _log(self, msg):
        self.on_log("[\u5206\u949f] " + msg)

    def enable_idle_speed(self, enabled=True, busy=2, idle_max=8):
        """设置空闲自动加速：空闲 8 并发、有键鼠输入/CPU 高时回 2 并发。"""
        self._idle_speed_enabled = bool(enabled)
        self._idle_busy = max(1, int(busy or 2))
        self._idle_max = max(self._idle_busy, int(idle_max or 8))

    def begin_idle_gate(self):
        """下载期间启动动态并发闸；不改正常断点/下载语义。"""
        if not self._idle_speed_enabled or self._idle_gate is not None:
            return
        try:
            from engine.idle_speed import IdleSpeedGate
            gate = IdleSpeedGate(self._idle_busy, self._idle_max,
                                 on_log=self._log)
            self._idle_gate = gate
            gate.start()
        except Exception:
            self._idle_gate = None

    def end_idle_gate(self):
        gate = getattr(self, "_idle_gate", None)
        self._idle_gate = None
        if gate is not None:
            try:
                gate.close()
            except Exception:
                pass

    def _pool_workers(self):
        n = max(1, int(self.num_workers or 1))
        if self._idle_speed_enabled:
            # 线程池要能容纳空闲档；真正并发由闸门控制（平时 2，空闲 8）
            n = max(n, self._idle_max)
        return n

    def download(self, periods=(1, 15), depth_days=22, start_date="", end_date="",
                 stock_list=None):
        self._stop.clear()
        result = {"periods": {}, "error": None}
        for period in periods:
            if self._stop.is_set():
                break
            result["periods"][period] = self._download_period(
                period, depth_days, start_date, end_date, stock_list)
        errors = [
            str(period_result.get("error"))
            for period_result in result["periods"].values()
            if period_result.get("error")
        ]
        result["error"] = "; ".join(errors) if errors else None
        self._write_dl_manifest(result, end_date)
        return result

    def _write_dl_manifest(self, result, end_date=""):
        """分钟线下载完成后写入 manifest 的 minute 段（best-effort）。"""
        try:
            from engine.download_manifest import write_manifest
            periods = {}
            for k, v in (result.get("periods") or {}).items():
                periods[str(k)] = {
                    "success": v.get("success", 0),
                    "failed": v.get("failed", 0),
                    "skipped": v.get("skipped", 0),
                    "no_data": v.get("no_data", 0),
                    "fail_codes": (v.get("fail_codes") or [])[:50],
                }
            write_manifest(self.data_dir, {
                "section": "minute",
                "date": end_date or "",
                "mode": "minute",
                "success": sum(v.get("success", 0) for v in (result.get("periods") or {}).values()),
                "failed": sum(v.get("failed", 0) for v in (result.get("periods") or {}).values()),
                "periods": periods,
            })
        except Exception as e:
            self._log(f"分钟线下载记录写入失败: {e}")

    def _connect_source(self):
        from engine.downloader import _CONNECT_COOLDOWN_S
        with self._connect_lock:
            if self._connect_failed_until > time.time():
                return None
        ips = _resolve_ips()
        self._log(f"已发现 {len(ips)} 个 TDX IP")
        self.on_progress(-1, 100)  # 连接阶段（与日线同一进度协议）
        for idx, cls in enumerate((EltdxSource, MootdxSource, PyTdxSource)):
            self._log(f"尝试 {cls.name} (第{idx+1}个)...")
            self.on_progress(idx * 25, 100)
            try:
                src = cls(ips=ips)
                if src.connect():
                    with self._connect_lock:
                        self._connect_failed_until = 0.0
                    self._log(f"{cls.name} 连接成功")
                    self.on_progress(50, 100)
                    self._plan = build_connect_plan((EltdxSource, MootdxSource, PyTdxSource), ips, src)
                    self._report_source_success(src)
                    return src
            except Exception:
                continue
        with self._connect_lock:
            self._connect_failed_until = time.time() + _CONNECT_COOLDOWN_S
        return None

    def _report_source_success(self, src) -> None:
        """真实连接成功后回报池（正反馈，只记正面证据）。"""
        server = (getattr(src, "server", None)
                 or getattr(src, "_server", None))
        if not server:
            return
        try:
            from engine.tdx_server_pool import get_pool
            get_pool().mark_success(*server, getattr(src, "name", ""))
        except Exception:
            pass

    def _rotate_source(self):
        """健康闭环：标记当前服务器冷却、重建计划并重连主源；全失败时重探池。"""
        plan = getattr(self, "_plan", None)
        if plan is not None and plan.preferred_server:
            try:
                from engine.tdx_server_pool import get_pool
                get_pool().mark_failed(*plan.preferred_server)
            except Exception:
                pass
        self._plan = None
        _cleanup_thread_sources()
        src = self._connect_source()
        if src is None:
            try:
                from engine.tdx_server_pool import get_pool
                get_pool().refresh()  # 全部冷却/失败 → 并发重探
            except Exception:
                pass
            with self._connect_lock:
                self._connect_failed_until = 0.0  # 重探后立即重试，不等冷却
            src = self._connect_source()
        if src is not None:
            self._log(f"换源成功: {getattr(src, 'name', '?')} "
                      f"{getattr(src, 'server', None) or getattr(src, '_server', None)}")
        else:
            self._log("换源失败，保持现有连接")
        return src

    def _local_stock_queue(self):
        """从本地日线 .day 文件构建股票队列（与日线下载一致）；无本地数据返回空。"""
        queue = []
        for mkt in ("sh", "sz"):
            lday = os.path.join(self.data_dir, "vipdoc", mkt, "lday")
            if not os.path.isdir(lday):
                continue
            for fname in sorted(os.listdir(lday)):
                if not fname.endswith(".day"):
                    continue
                code = fname[2:8] if fname[:2] in ("sh", "sz") else fname[:6]
                if not _is_a_share(code):
                    continue
                # 排除指数文件（sh000001 上证指数 / sz399001 深证成指）
                if (mkt == "sh" and code.startswith(("000", "999"))) or \
                        (mkt == "sz" and code.startswith(("399", "899"))):
                    continue
                queue.append((code, mkt))
        return queue

    @staticmethod
    def _minute_bars_for_range(period, start_date, end_date):
        """按日历起止日期估算需拉取的分钟线根数，保留余量。"""
        try:
            s = datetime.strptime(start_date, "%Y%m%d")
            e = datetime.strptime(end_date, "%Y%m%d")
            days = max((e - s).days + 1, 1)
        except Exception:
            days = 22
        bars_per_day = _BARS_PER_DAY.get(period, 240)
        return min(max(days * bars_per_day, bars_per_day), 200000)

    def _download_period(self, period, depth_days, start_date, end_date, stock_list):
        src = self._connect_source()
        if src is None:
            return {"success": 0, "skipped": 0, "failed": 0, "no_data": 0,
                    "coverage": {}, "fail_codes": [], "error": "连接失败"}
        try:
            # 连接计划由 _connect_source 统一构建（主源/端点前置），worker 按计划重连
            if stock_list is None:
                queue = self._local_stock_queue()
                if not queue:
                    stocks = src.get_stock_list()
                    if stocks is None or len(stocks) == 0:
                        return {"success": 0, "skipped": 0, "failed": 0, "no_data": 0,
                                "coverage": {}, "fail_codes": [], "error": "股票列表为空"}
                    stocks["code"] = stocks["code"].astype(str).str.zfill(6)
                    stocks = stocks[stocks["code"].apply(_is_a_share)].copy()
                    queue = [(row["code"], _market_sub(row["code"])) for _, row in stocks.iterrows()]
            else:
                queue = list(stock_list)
            use_date_range = bool(start_date and end_date)
            if use_date_range:
                count = self._minute_bars_for_range(period, start_date, end_date)
            else:
                count = depth_days * _BARS_PER_DAY.get(period, 240)
            self._log(f"周期 {period}分: {len(queue)} 只, 拉取上限 {count} 根/只")
            total = len(queue)
            self.on_progress(0, total)
            success = skipped = failed = no_data = 0
            self._timeout_failures = 0
            fail_codes = []
            pool = ThreadPoolExecutor(max_workers=self._pool_workers())
            try:
                futures = {}
                for code, mkt in queue:
                    if self._stop.is_set():
                        break
                    futures[pool.submit(
                        self._download_one, code, mkt, period, count,
                        start_date if use_date_range else "",
                        end_date if use_date_range else "",
                        "fill" if use_date_range else "append")] = code
                for f in as_completed(futures):
                    if self._stop.is_set():
                        break
                    code = futures[f]
                    try:
                        r = f.result()
                        if r == "ok":
                            success += 1
                        elif r == "skip":
                            skipped += 1
                        elif r == "no_data":
                            no_data += 1
                        else:
                            failed += 1
                            fail_codes.append(code)
                    except Exception as exc:
                        failed += 1
                        fail_codes.append(code)
                        if is_timeout_exception(exc):
                            self._timeout_failures += 1
                    self.on_progress(success + skipped + failed + no_data, total)
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            # 健康闭环：批次结束后更新自适应并发，失败率高时换源重试
            attempted = success + failed
            self._observe_workers(
                f"分钟线 {period}分", attempted, failed,
                self._timeout_failures)
            if (not self._stop.is_set() and attempted > 0
                    and failed / attempted > 0.3 and fail_codes):
                self._log(f"周期 {period}分 失败率过高 ({failed}/{attempted})，"
                          f"换主连接后重试 {len(fail_codes)} 只...")
                self._rotate_source()
                for code in list(fail_codes):
                    if self._stop.is_set():
                        break
                    r = self._download_one(
                        code, _market_sub(code), period, count,
                        start_date if use_date_range else "",
                        end_date if use_date_range else "",
                        "fill" if use_date_range else "append")
                    if r == "ok":
                        success += 1
                        failed -= 1
                        fail_codes.remove(code)
                    elif r in ("skip", "no_data"):
                        skipped += 1 if r == "skip" else 0
                        no_data += 1 if r == "no_data" else 0
                        failed -= 1
                        fail_codes.remove(code)
                    self.on_progress(success + skipped + failed + no_data, total)
            return {"success": success, "skipped": skipped, "failed": failed,
                    "no_data": no_data, "coverage": self._coverage(period),
                    "fail_codes": fail_codes, "error": None}
        finally:
            try:
                src.disconnect()
            except Exception:
                pass
            _cleanup_thread_sources()

    def _download_one(self, code, market, period, count, start_date="", end_date="",
                      merge_mode="append", replace_dates=None):
        """空闲加速闸门包住真正的下载；取消/关闭时不再开新任务。"""
        gate = getattr(self, "_idle_gate", None)
        if gate is None:
            return self._download_one_inner(code, market, period, count,
                                            start_date, end_date,
                                            merge_mode, replace_dates)
        if not gate.acquire(self._stop):
            return "fail"
        try:
            return self._download_one_inner(code, market, period, count,
                                            start_date, end_date,
                                            merge_mode, replace_dates)
        finally:
            gate.release()

    def _download_one_inner(self, code, market, period, count, start_date="", end_date="",
                            merge_mode="append", replace_dates=None):
        """下载单只分钟线。

        merge_mode:
          - "append"（默认）：仅追加比已有最新 ts 更新的记录，与旧行为一致
          - "fill"：跳过已存在 ts，补上最近窗口内的中间缺口
        replace_dates: 指定日期集合；这些日期内的已存在记录会被覆盖。
        """
        if self._stop.is_set():
            return "fail"
        with self._connect_lock:
            if self._connect_failed_until > time.time():
                return "fail"
        plan = getattr(self, "_plan", None)
        ips = plan.ips if plan is not None else _resolve_ips()
        src = _get_thread_source(ips, plan.sources if plan is not None else None, plan)
        if src is None:
            return "fail"
        if getattr(src, "_connection_dirty", False):
            _clear_thread_source()
            return "fail"
        path = minute_path(self.data_dir, code, period)
        existing = read_minute_file(path)
        last_ts = max(existing.keys()) if existing else 0
        df = src.fetch_minute_bars_paged(code, market, _TDX_CATEGORY[period], count)
        if df is None or len(df) == 0:
            if getattr(src, "_connection_dirty", False):
                _clear_thread_source()
                return "fail"
            return "no_data" if not existing else "skip"
        if start_date and end_date:
            try:
                df["_ymd"] = pd.to_datetime(df["datetime"]).dt.strftime("%Y%m%d")
                df = df[(df["_ymd"] >= start_date) & (df["_ymd"] <= end_date)]
            except Exception:
                pass
        added = 0
        replace_set = set(replace_dates or [])
        for _, row in df.iterrows():
            ts = encode_minute_ts(pd.to_datetime(row["datetime"]))
            ts_date = minute_ts_date(ts)
            if ts in existing and ts_date not in replace_set:
                continue
            if merge_mode == "append" and ts <= last_ts:
                continue
            existing[ts] = row_to_minute_record(row)
            added += 1
        if added:
            write_minute_file(path, existing)
            return "ok"
        return "skip"

    def repair(self, codes_by_period: dict, depth_days: int = 22,
               repair_depth: Optional[int] = None,
               on_period_done=None) -> dict:
        """定点补缺：按 period 分组，用 merge_mode="fill" 补缺口。

        codes_by_period: {period: [code, ...]} 或
                         {period: {"codes": [...], "deep_codes": [...]}}
        - codes: 窗口内缺口 → 拉 depth_days 根/日
        - deep_codes: 窗口外历史缺口 → 拉 repair_depth（默认 60）根/日
        周期顺序固定「1 分优先、15 分稍后」（见 order_periods）：1 分是分时/1 分页
        的数据源且数据量最大，必须先跑完；被中断时剩余周期留给下一次续跑
        （本地文件本身就是断点）。
        on_period_done(period, stats, aborted)：每个周期补完即回调（用于记账）。
        返回: {"periods": {period: {"ok": n, "fail": n, "unchanged": n,
                                            "fail_codes": [...]}}}
        """
        self._stop.clear()
        result = {"periods": {}}
        order = order_periods(codes_by_period)
        for period in order:
            if self._stop.is_set():
                break
            period = int(period)
            spec = (codes_by_period or {}).get(period)
            if isinstance(spec, dict):
                codes = list(spec.get("codes") or [])
                deep_codes = list(spec.get("deep_codes") or [])
                mismatch_dates = dict(spec.get("mismatch_dates") or {})
            else:
                codes = list(spec or [])
                deep_codes = []
                mismatch_dates = {}
            ok = fail = unchanged = 0
            fail_codes = []
            jobs = [(c, False, mismatch_dates.get(c, [])) for c in codes]
            jobs += [(c, True, mismatch_dates.get(c, [])) for c in deep_codes]
            jobs += [(c, False, dates) for c, dates in mismatch_dates.items()
                     if c not in set(codes) and c not in set(deep_codes)]

            def _run_one(job):
                """单个补缺任务：按需覆盖指定日期，返回 (code, 'ok'|'skip'|'no_data'|'fail')。"""
                code, is_deep, replace_dates = job
                depth = (repair_depth or 60) if is_deep else depth_days
                count = depth * _BARS_PER_DAY.get(period, 240)
                if replace_dates:
                    return code, self._download_one(
                        code, _market_sub(code), period, count,
                        merge_mode="fill", replace_dates=replace_dates)
                return code, self._download_one(
                    code, _market_sub(code), period, count, merge_mode="fill")

            total = len(jobs)
            done = 0
            self._log(f"{period}分补缺开始: {total} 只")
            self.on_progress(0, total)
            # 并行补缺：并发跑任务并逐条回报进度，避免全市场大缺口时
            # 串行数小时且无心跳被看门狗误判中止。
            pool = ThreadPoolExecutor(max_workers=self._pool_workers())
            try:
                futures = {}
                for job in jobs:
                    if self._stop.is_set():
                        break
                    futures[pool.submit(_run_one, job)] = job[0]
                for fut in as_completed(futures):
                    if self._stop.is_set():
                        break
                    code = futures[fut]
                    try:
                        _code, r = fut.result()
                    except Exception as exc:
                        r = "fail"
                        if is_timeout_exception(exc):
                            self._timeout_failures += 1
                    if r == "ok":
                        ok += 1
                    elif r in ("skip", "no_data"):
                        unchanged += 1
                    else:
                        fail += 1
                        fail_codes.append(code)
                    done += 1
                    self.on_progress(done, total)
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            if ok + fail > 0:
                self._observe_workers(
                    f"分钟线 {period}分补缺", ok + fail, fail,
                    self._timeout_failures)
            stats = {
                "ok": ok, "fail": fail, "unchanged": unchanged,
                "fail_codes": sorted(fail_codes),
            }
            result["periods"][period] = stats
            if on_period_done is not None:
                try:
                    on_period_done(period, stats, self._stop.is_set())
                except Exception as e:
                    self._log(f"{period}分补缺记账失败: {e}")
        pending = [int(p) for p in order if int(p) not in result["periods"]]
        if pending:
            self._log("补缺被中断，未处理周期顺延到下一次: "
                      + ", ".join(f"{p}分" for p in pending))
        return result

    def repair_with_fallback(self, codes_by_period, depth_days=22,
                             repair_depth=None, periods=(1, 15)):
        """先按缺口 repair；仍失败的股票记录备案并走全量下载保底。

        每个周期补完即写入进度台账（同日断点续跑靠它跳过已完成周期）；
        全部补齐（无失败）时自动清掉失败代码备案，避免长期占用磁盘。
        """
        result = self.repair(codes_by_period, depth_days=depth_days,
                             repair_depth=repair_depth,
                             on_period_done=self._record_minute_progress)
        fail_codes = sorted({
            c for st in (result.get("periods") or {}).values()
            for c in (st.get("fail_codes") or [])
        })
        if not fail_codes:
            if clear_minute_fallback(self.data_dir):
                self._log("分钟线已无失败，自动清理失败备案")
            return result
        self._log(f"repair 仍有 {len(fail_codes)} 只失败，记录备案并走全量保底下载")
        self._save_minute_fallback(fail_codes)
        result["fallback"] = self.download(
            order_periods(periods), depth_days,
            stock_list=[(c, _market_sub(c)) for c in fail_codes])
        remains = sorted({
            c for st in ((result.get("fallback") or {}).get("periods") or {}).values()
            for c in (st.get("fail_codes") or [])
        })
        if not remains:
            if clear_minute_fallback(self.data_dir):
                self._log("全量保底后已无失败，自动清理失败备案")
        else:
            self._save_minute_fallback(remains)
        return result

    def _record_minute_progress(self, period, stats, aborted=False):
        """周期补缺记账：写进度台账（断点续跑用），失败只记日志。"""
        record_minute_period(
            self.data_dir, period, ok=stats.get("ok", 0),
            fail=stats.get("fail", 0), unchanged=stats.get("unchanged", 0),
            aborted=aborted)

    def _save_minute_fallback(self, fail_codes):
        """把修复失败备案写入 manifest（独立 section），便于下次优先重试。"""
        try:
            from engine.download_manifest import write_manifest
            write_manifest(self.data_dir, {
                "section": "minute_fallback",
                "repair_fail_codes": fail_codes[:200],
                "repair_fail_count": len(fail_codes),
                "date": datetime.now().strftime("%Y%m%d"),
            })
        except Exception as e:
            self._log(f"分钟线修复失败备案写入失败: {e}")

    def _coverage(self, period):
        min_ts = max_ts = None
        for mkt in ("sh", "sz"):
            subdir, ext = MINUTE_PERIODS[period]
            d = os.path.join(self.data_dir, "vipdoc", mkt, subdir)
            if not os.path.isdir(d):
                continue
            for fn in os.listdir(d):
                if not fn.endswith(ext):
                    continue
                try:
                    recs = read_minute_file(os.path.join(d, fn))
                    if recs:
                        ks = sorted(recs.keys())
                        min_ts = ks[0] if min_ts is None else min(min_ts, ks[0])
                        max_ts = ks[-1] if max_ts is None else max(max_ts, ks[-1])
                except Exception:
                    continue
        return {"min_date": minute_ts_date(min_ts) if min_ts else "",
                "max_date": minute_ts_date(max_ts) if max_ts else ""}
