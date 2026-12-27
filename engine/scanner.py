
"""扫描引擎 — 唯一的选股管道。

所有选股操作（回测、实盘、盘后、分析）都通过 Scanner.run() 完成。
只改参数，不改逻辑。
"""
import os
import pickle
import threading
from concurrent.futures.process import BrokenProcessPool as _BrokenPool

from domain.stock import Signal
from domain.strategy import Strategy
from data.provider import DataProvider
from config import (DEFAULT_MAX_BARS_PREFILTER, DEFAULT_MAX_BARS_SCAN,
                    DEFAULT_MIN_BARS, DEFAULT_STOCK_READ_TIMEOUT_S,
                    DEFAULT_L1_CHUNK_TIMEOUT_S)
from deadline import call_with_deadline


# 标注固定加权（右键"加入正确/加入错误"后生效）
ANNOTATION_BONUS = 5.0
ANNOTATION_PENALTY = 5.0


class Scanner:
    """选股扫描引擎。"""

    def __init__(self, provider: DataProvider, adj_mode: str = "none"):
        self.provider = provider
        self._adj_mode = adj_mode
        self._l1_pool = None  # L1 多进程池(复用)
        self._l1_pool_key = None
        self._l1_pool_disabled = False  # 数据源不可 pickle 时回退线程池
        self._l1_lock = threading.Lock()  # 池创建/复用竞态保护(调度器与手动扫描可能并发)
        self._last_rt_missing = []  # 最近一次扫描中「实时缺失、无法判定」的代码

    def realtime_missing(self) -> list:
        """最近一次 run() 里实时行情缺失（无法判定）的代码列表。"""
        return list(self._last_rt_missing)

    @staticmethod
    def _l1_workers():
        """L1 并发数: 物理核一半, 2~4 之间。"""
        return min(4, max(2, os.cpu_count() // 2 or 2))

    @staticmethod
    def _load_annotation_map(strategy_name: str) -> dict:
        """读取策略标注：{code: label}，同 code 以最近标注为准。"""
        try:
            from engine.strategy_manager import StrategyManager
            from config import STRATEGY_DIR
            mgr = StrategyManager(STRATEGY_DIR)
            result = {}
            for a in mgr.get_annotations(strategy_name):
                result[a["code"]] = a["label"]
            return result
        except Exception:
            return {}

    @staticmethod
    def _apply_annotation_weight(sig, ann_map: dict) -> None:
        """按标注固定加减分：正确 +bonus / 错误 -penalty，截断 0-100。"""
        if not ann_map or sig.code not in ann_map:
            return
        label = ann_map[sig.code]
        if label == "正确":
            sig.score = min(100.0, sig.score + ANNOTATION_BONUS)
        elif label == "错误":
            sig.score = max(0.0, sig.score - ANNOTATION_PENALTY)


    @staticmethod
    def _load_profile(strategy_name: str):
        """读取策略画像 profile.json（标注样本达标后自动生成）。"""
        try:
            from engine.strategy_manager import StrategyManager
            from config import STRATEGY_DIR
            return StrategyManager(STRATEGY_DIR).get_profile(strategy_name)
        except Exception:
            return None

    @staticmethod
    def _apply_profile_adjust(sig, features: dict, profile) -> None:
        """画像校准：特征落在正确样本区间 +1、错误样本区间 -1（每特征一次）。"""
        if not profile or not features:
            return
        feats = profile.get("features") or {}
        adj = 0
        for key, cfg in feats.items():
            if key not in features:
                continue
            v = features[key]
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            cor = cfg.get("correct") or {}
            wr = cfg.get("wrong") or {}
            in_cor = bool(cor) and cor["q1"] <= v <= cor["q3"]
            in_wr = bool(wr) and wr["q1"] <= v <= wr["q3"]
            if in_cor and not in_wr:
                adj += 1
            elif in_wr and not in_cor:
                adj -= 1
        if adj:
            sig.score = min(100.0, max(0.0, sig.score + adj))


    def _strategy_module_path(self, strategy) -> str:
        """策略模块文件路径：优先 sys.modules，兜底 strategies/{name}/strategy.py。"""
        import sys as _sys
        mod = _sys.modules.get(strategy.__class__.__module__)
        path = getattr(mod, "__file__", "") if mod else ""
        if not path:
            from config import STRATEGY_DIR
            path = os.path.join(str(STRATEGY_DIR), strategy.name, "strategy.py")
        return path

    def warm_l1_pool(self, strategy, log_callback=None) -> bool:
        """预热 L1 多进程池（后台线程调用），首次扫描免 spawn 等待。

        返回是否已建/复用池；策略文件不存在或数据源不可传递时返回 False。
        """
        path = self._strategy_module_path(strategy)
        if not path or not os.path.exists(path):
            return False
        if not self._mp_available(log_callback):
            return False
        try:
            self._get_l1_pool(path, strategy.__class__.__name__,
                              self._l1_workers(), self._effective_adj_mode(False))
        except Exception:
            return False
        return True

    def _mp_available(self, log_callback=None) -> bool:
        """L1 多进程是否可用：预检数据源能否交给子进程。

        不能 pickle 的引擎（构造即建线程锁、持有活动 socket）不启动进程池，
        直接走线程池，并把原因一次说清——旧行为只报「多进程不可用(TypeError)」，
        用户看不出是哪来的、要不要处理。测试替身用的策略文件不存在时，
        由 _run_l1 原有的 _mod_path 判断兜住，不在这里假装可用。
        """
        if self._l1_pool_disabled:
            return False
        try:
            pickle.dumps(self.provider)
        except Exception as e:
            self._l1_pool_disabled = True
            if log_callback:
                log_callback(
                    "[L1] 当前数据源不支持多进程传递（%s: %s），改用线程池"
                    "（选股结果一致，仅并行度下降）" % (e.__class__.__name__, e))
            return False
        return True

    def _get_l1_pool(self, module_path, class_name, workers, adj_mode):
        """获取/创建 L1 多进程池；策略变化时重建，数据源不可 pickle 时禁用。"""
        with self._l1_lock:
            key = (module_path, class_name, adj_mode)
            if self._l1_pool is not None and self._l1_pool_key == key:
                return self._l1_pool
            if self._l1_pool is not None:
                try:
                    self._l1_pool.shutdown(wait=False)
                except Exception:
                    pass
                self._l1_pool = None
            from concurrent.futures import ProcessPoolExecutor
            import l1_worker
            pool = ProcessPoolExecutor(
                max_workers=workers,
                initializer=l1_worker.init,
                initargs=(
                    module_path, class_name, self.provider,
                    DEFAULT_MIN_BARS, DEFAULT_MAX_BARS_PREFILTER,
                    adj_mode,
                ),
            )
            self._l1_pool = pool
            self._l1_pool_key = key
            return pool

    def shutdown_l1_pool(self):
        """退出时释放 L1 多进程池，避免残留子进程。"""
        with self._l1_lock:
            if self._l1_pool is not None:
                try:
                    self._l1_pool.shutdown(wait=False)
                except Exception:
                    pass
                self._l1_pool = None

    def _effective_adj_mode(self, with_realtime: bool) -> str:
        """实际扫描复权口径：盘中实时不支持后复权，自动降级为前复权。"""
        adj = self._adj_mode
        if with_realtime and adj == "hfq":
            return "qfq"
        return adj


    def _ensure_name_table(self, log_callback=None):
        """扫描前确保名称表（ST/摘帽判定）较新。

        联网引擎自动在线刷新并写回本地缓存；
        纯本地 TDX 不可联网，仅在名称表滞后时提示用户。
        """
        provider = getattr(self, "provider", None)
        if provider is None or not hasattr(provider, "refresh_stock_names"):
            return
        try:
            r = provider.refresh_stock_names()
        except Exception:
            return
        if not isinstance(r, dict):
            return
        reason = r.get("reason", "")
        if reason in ("up_to_date", "cooldown"):
            return
        if r.get("ok") and reason == "online":
            if log_callback:
                log_callback(f"[Scanner] 名称表已联网刷新 {r.get('count')} 只，ST/摘帽按最新名称判定")
            return
        if reason == "offline" and r.get("stale"):
            # 纯本地引擎：本地名称表缺失/不全时用在线源补齐一次
            # （本入口只在扫描线程里跑，允许联网；失败按下方原提示处理）
            rescue = getattr(provider, "rescue_name_map_online", None)
            nm = rescue() or {} if callable(rescue) else {}
            if nm:
                if log_callback:
                    log_callback(f"[Scanner] 名称表已联网补齐 {len(nm)} 只，ST/摘帽按最新名称判定")
                return
        if r.get("stale") and log_callback:
            days = r.get("days_behind")
            gap = f"，名称表较本地行情滞后约 {days} 天" if days else ""
            lack = "" if r.get("count_local", 1) else "（本地没有名称表）"
            if reason == "offline":
                log_callback("[Scanner] 警告：本地股票名称表较旧" + gap + lack
                             + "，ST/摘帽状态可能不准（联网引擎维护会自动更新，或打开通达信客户端下载一次行情）")
            elif reason == "online_unavailable":
                log_callback("[Scanner] 警告：联网刷新名称表失败" + gap + "，稍后扫描自动重试")

    def _get_stock_pool(self, prefixes, exclude_st, exclude_xst, log_callback):
        """获取并过滤股票池，返回 ([(code,fpath),...], total)。"""
        all_stocks = self.provider.get_stock_list(prefixes)
        if not all_stocks:
            if log_callback:
                log_callback("[Scanner] 股票池为空：本地数据目录不可用时请把「数据源」切到 PyTdx"
                             "（在线拉全量名单 + 在线日线），或先做一次数据下载再扫描")
            return [], 0

        # ST/*ST 过滤（通过股票名称判断）
        if exclude_st or exclude_xst:
            self._ensure_name_table(log_callback)
            name_map = self.provider.get_stock_name_map()
            filtered = []
            for code, fpath in all_stocks:
                name = name_map.get(code, "")
                if exclude_st and exclude_xst:
                    if "ST" in name or "*ST" in name:
                        continue
                elif exclude_st:
                    if name.startswith("ST") or name.startswith("*ST"):
                        continue
                elif exclude_xst:
                    if "*ST" in name:
                        continue
                filtered.append((code, fpath))
            if log_callback and len(filtered) < len(all_stocks):
                log_callback(f"[Scanner] 排除 ST/*ST: {len(all_stocks) - len(filtered)} 只, 剩余 {len(filtered)} 只")
            all_stocks = filtered
            if not all_stocks:
                if log_callback:
                    log_callback("[Scanner] ST过滤后股票池为空")
                return [], 0

        total = len(all_stocks)
        if log_callback:
            log_callback(f"[Scanner] 股票池: {total} 只")
        return all_stocks, total

    def _run_l1(self, strategy, adj_mode, all_stocks, total,
                log_callback, progress_callback, cancel_event,
                target_date=None):
        """执行 L1 全市场粗筛，返回通过项 [(code,fpath),...]。

        target_date 非空时，各股 K 线先截至该日再预筛，
        使预筛观察窗口与 L2 evaluate 的 target_date 保持一致（
        历史日期扫描时避免用“今日尾部窗口”错误筛选）。
        """
        if log_callback:
            log_callback(f"[L1] 极速初筛 {total} 只...")
        candidates = []
        done = 0
        degraded_total = 0
        _workers = self._l1_workers()
        # 优先多进程跳过 GIL; 失败(如数据源不可 pickle)自动回退线程池
        used_mp = False
        _mp_attempts = 0
        while (not used_mp and _mp_attempts < 2 and not self._l1_pool_disabled
               and (cancel_event is None or not cancel_event.is_set())):
            _mp_attempts += 1
            if not self._mp_available(log_callback):
                break
            try:
                from concurrent.futures import as_completed
                import l1_worker
                _mod_path = self._strategy_module_path(strategy)
                if os.path.exists(_mod_path):
                    _mp = self._get_l1_pool(_mod_path, strategy.__class__.__name__, _workers, adj_mode)
                    _chunks = [all_stocks[i:i + 200] for i in range(0, len(all_stocks), 200)]
                    _futs = {_mp.submit(l1_worker.run_batch, c, target_date): c for c in _chunks}
                    for _fut in as_completed(_futs):
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        try:
                            _batch, _degraded = _fut.result(timeout=DEFAULT_L1_CHUNK_TIMEOUT_S)
                        except TimeoutError:
                            _fut.cancel()
                            if log_callback:
                                log_callback("[L1] 批次超时，跳过该块")
                            continue
                        degraded_total += _degraded
                        for item, _ok in _batch:
                            done += 1
                            if _ok:
                                candidates.append(item)
                            if progress_callback and done % 500 == 0:
                                progress_callback(done, total, item[0])
                    used_mp = True
            except _BrokenPool:
                # 子进程异常退出: 重建池重试一次
                self._l1_pool_disabled = False
                if self._l1_pool is not None:
                    try:
                        self._l1_pool.shutdown(wait=False)
                    except Exception:
                        pass
                    self._l1_pool = None
                if log_callback:
                    log_callback(f"[L1] 多进程池异常，重建重试({_mp_attempts})")
            except Exception as _mp_err:
                self._l1_pool_disabled = True
                if self._l1_pool is not None:
                    try:
                        self._l1_pool.shutdown(wait=False)
                    except Exception:
                        pass
                    self._l1_pool = None
                if log_callback:
                    log_callback("[L1] 多进程启动失败（%s: %s），改用线程池"
                                 "（选股结果一致，仅并行度下降）"
                                 % (_mp_err.__class__.__name__, _mp_err))
        if not used_mp:
            _degraded_before = self.provider.factor_download_failures()
            from concurrent.futures import ThreadPoolExecutor, as_completed
            def _l1_work(item):
                code, _fpath = item

                def _work():
                    _df = self.provider.get_kline(code, DEFAULT_MAX_BARS_PREFILTER, adjust=adj_mode)
                    if _df is None or len(_df) < DEFAULT_MIN_BARS:
                        return False
                    if target_date and str(_df.iloc[-1]["date"]) > target_date:
                        _df = _df[_df["date"] <= target_date].tail(DEFAULT_MAX_BARS_PREFILTER)
                        if _df is None or len(_df) < DEFAULT_MIN_BARS:
                            return False
                    return bool(strategy.prefilter(_df))

                try:
                    return bool(call_with_deadline(_work, DEFAULT_STOCK_READ_TIMEOUT_S, default=False))
                except Exception:
                    return False
            with ThreadPoolExecutor(max_workers=_workers) as _ex:
                _futs = {_ex.submit(_l1_work, item): item for item in all_stocks}
                for _fut in as_completed(_futs):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    item = _futs[_fut]
                    try:
                        _ok = _fut.result(timeout=DEFAULT_STOCK_READ_TIMEOUT_S)
                    except TimeoutError:
                        _ok = False
                    except Exception:
                        _ok = False
                    done += 1
                    if _ok:
                        candidates.append(item)
                    if progress_callback and done % 500 == 0:
                        progress_callback(done, total, item[0])
            degraded_total += self.provider.factor_download_failures() - _degraded_before
        if log_callback:
            log_callback(f"[L1] 完成: {len(candidates)}/{total} 通过")
        if log_callback and degraded_total:
            log_callback(f"[L1] 因子下载失败/冷却: {degraded_total} 只按不复权参与预筛")
        return candidates

    def prefilter_codes(self, strategy: Strategy, prefixes: list = None,
                        exclude_st: bool = True, exclude_xst: bool = True,
                        log_callback=None, progress_callback=None,
                        cancel_event=None) -> list:
        """仅执行 L1 全市场粗筛，返回通过项 [(code,fpath),...]（不进入 L2）。"""
        if prefixes is None:
            prefixes = ["60", "00", "30", "68"]
        adj_mode = self._effective_adj_mode(False)
        all_stocks, total = self._get_stock_pool(
            prefixes, exclude_st, exclude_xst, log_callback)
        if not all_stocks:
            return []
        return self._run_l1(strategy, adj_mode, all_stocks, total,
                            log_callback, progress_callback, cancel_event)


    def run(
        self,
        target_date: str,
        strategy: Strategy,
        check_bottom: bool = True,
        prefixes: list = None,
        with_realtime: bool = False,
        skip_l1: bool = False,
        progress_callback=None,
        log_callback=None,
        codes: list = None,
        exclude_st: bool = True,
        exclude_xst: bool = True,
        cancel_event=None,
        quiet: bool = False,
    ) -> list[Signal]:
        """执行选股扫描。

        Args:
            target_date: 目标日期 YYYYMMDD
            strategy: 策略实例
            prefixes: 板块过滤，如 ["60","00","30","68"]
            with_realtime: True 时执行 L3 实时确认（盘中）
            progress_callback: fn(current, total, code) 进度回调
            log_callback: fn(msg) 日志回调
            quiet: True 时抑制 L2/L3 中间进度日志（调度器推送用，只留汇总）

        Returns:
            Signal 列表，按评分降序排列。
        """
        if prefixes is None:
            prefixes = ["60", "00", "30", "68"]

        self._last_rt_missing = []
        adj_mode = self._effective_adj_mode(with_realtime)
        if adj_mode != self._adj_mode and log_callback and not quiet:
            log_callback("[Scanner] 盘中实时不支持后复权(hfq)，自动降级为前复权(qfq)")

        # ── 快速通道：codes 参数直接跳过 L1，进 L2 ──
        if codes:
            return self._run_on_codes(codes, target_date, strategy, with_realtime,
                                      progress_callback, log_callback,
                                      exclude_st, exclude_xst, cancel_event,
                                      check_bottom=check_bottom,
                                      adj_mode=adj_mode, quiet=quiet)

        # ── Step 0: 获取股票池 ──
        all_stocks, total = self._get_stock_pool(
            prefixes, exclude_st, exclude_xst, log_callback)
        if not all_stocks:
            return []

        # ── L1: 全市场快筛（回测跳过 — 对齐 V3.2）──
        if not skip_l1:
            candidates = self._run_l1(
                strategy, adj_mode, all_stocks, total,
                log_callback, progress_callback, cancel_event,
                target_date=target_date)
            if not candidates:
                return []
        else:
            # 回测模式：跳过预筛选，全量进 L2
            candidates = all_stocks
            if log_callback:
                log_callback(f"[L1] 回测模式 — 跳过预筛选，{total} 只直接进入评估")

        # ── L2: 深度回溯 ──
        if cancel_event is not None and cancel_event.is_set():
            if log_callback:
                log_callback("[扫描] 已取消")
            return []
        if log_callback:
            log_callback(f"[L2] 深度回溯 {len(candidates)} 只...")
        _l2_degraded_before = self.provider.factor_download_failures()
        rt_map = {}
        if with_realtime:
            rt_map = self.provider.get_realtime_quotes([c for c, _f in candidates]) or {}
            if log_callback:
                log_callback(f"[L2] 实时行情: {len(rt_map)}/{len(candidates)} 只")
        signals = []
        no_data = 0
        ann_map = self._load_annotation_map(strategy.name)
        profile = self._load_profile(strategy.name)
        for idx, (code, fpath) in enumerate(candidates):
            if cancel_event is not None and cancel_event.is_set():
                if log_callback:
                    log_callback("[L2] 已取消")
                break
            df = call_with_deadline(
                self.provider.get_kline, DEFAULT_STOCK_READ_TIMEOUT_S,
                code, DEFAULT_MAX_BARS_SCAN,
                adjust=adj_mode, default=None)
            if progress_callback:
                progress_callback(idx + 1, len(candidates), code)
            if df is None or len(df) < DEFAULT_MIN_BARS:
                no_data += 1
                continue
            # 盘中：拼接实时行情到 DataFrame（.day 文件无今日数据）
            if with_realtime:
                rt = rt_map.get(code)
                if rt:
                    df = self._stitch_realtime(df, code, rt, target_date)

            try:
                sig = strategy.evaluate(code, df, target_date, check_bottom=check_bottom)
                if sig:
                    if hasattr(strategy, "scorer") and strategy.scorer is not None:
                        try:
                            from engine.feature_extractor import extract_features
                            features = extract_features(df, target_date, code)
                            sig.score_detail = strategy.scorer.score(features)
                            sig.score = sig.score_detail.get("total", 0)
                            sig.meta["features"] = features
                            self._apply_profile_adjust(sig, features, profile)
                            self._apply_annotation_weight(sig, ann_map)
                            sig.score_detail["total"] = sig.score
                        except Exception:
                            pass
                    signals.append(sig)
            except Exception:
                continue

        if log_callback:
            msg = f"[L2] 完成: {len(signals)} 只命中"
            if no_data:
                msg += f" (停牌/无数据 {no_data} 只)"
            _l2_degraded = self.provider.factor_download_failures() - _l2_degraded_before
            if _l2_degraded:
                msg += f" (因子缺失按不复权 {_l2_degraded} 只)"
            log_callback(msg)

        # ── L3: 实时确认（仅盘中） ──
        if with_realtime and signals and (cancel_event is None or not cancel_event.is_set()):
            if log_callback:
                log_callback(f"[L3] 实时确认 {len(signals)} 只...")
            codes = [s.code for s in signals]
            rt_quotes = self.provider.get_realtime_quotes(codes)
            confirmed = []
            missing = 0
            for sig in signals:
                if sig.code not in rt_quotes:
                    missing += 1
                    continue
                df = call_with_deadline(
                    self.provider.get_kline, DEFAULT_STOCK_READ_TIMEOUT_S,
                    sig.code, DEFAULT_MAX_BARS_SCAN,
                    adjust=adj_mode, default=None)
                if df is not None:
                    rt = rt_quotes.get(sig.code, {})
                    if rt:
                        df = self._stitch_realtime(df, sig.code, rt, target_date)
                    if strategy.confirm(df):
                        confirmed.append(sig)
            if missing and log_callback:
                log_callback(f"[L3] 无实时行情，丢弃 {missing} 只未确认信号")
            signals = confirmed
            if log_callback:
                log_callback(f"[L3] 确认通过: {len(signals)} 只")

        # 填充股票名称
        name_map = self.provider.get_stock_name_map()
        for sig in signals:
            if not sig.name:
                sig.name = name_map.get(sig.code, sig.code)

        # 按评分降序
        signals.sort(key=lambda s: s.score, reverse=True)
        return signals

    @staticmethod
    def _stitch_realtime(df, code: str, rt: dict, target_date: str):
        """将实时行情拼接为DataFrame的新一行（盘中用）。

        df 为 .day 历史K线，rt 为 {'open','high','low','price','vol','amount'}。
        如果 df 最后一行已经是 target_date，则不拼接。
        """
        import pandas as pd
        if df is None or len(df) == 0:
            return df
        last_date = str(df.iloc[-1]["date"])
        if last_date.replace("-", "")[:8] == target_date:
            return df
        prev_close = float(df.iloc[-1]["close"])
        price = float(rt.get("price", 0) or float(rt.get("close", 0)) or 0)
        if price <= 0:
            return df
        new_row = {
            "date": target_date,
            "open": float(rt.get("open", 0) or price),
            "high": float(rt.get("high", 0) or price),
            "low": float(rt.get("low", 0) or price),
            "close": price,
            # 实时 vol 单位为股，日线 vol 单位为手：统一换算成手
            "vol": float(rt.get("vol", 0) or 0) / 100.0,
            "amount": float(rt.get("amount", 0) or 0),
            "prev_close": prev_close,
        }
        new_df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)
        return new_df

    def _run_on_codes(
        self,
        codes: list,
        target_date: str,
        strategy: Strategy,
        with_realtime: bool,
        progress_callback,
        log_callback,
        exclude_st: bool,
        exclude_xst: bool,
        cancel_event=None,
        check_bottom: bool = True,
        adj_mode: str = None,
        quiet: bool = False,
    ) -> list[Signal]:
        """对指定股票列表执行 L2 评估（跳过 L1 预筛）。

        用于盘中扫描：只跑预筛选后的候选池，不扫全市场。
        """
        def _log(msg):
            if log_callback and not quiet:
                log_callback(msg)

        if adj_mode is None:
            adj_mode = self._effective_adj_mode(with_realtime)
            if adj_mode != self._adj_mode:
                _log("[Scanner] 盘中实时不支持后复权(hfq)，自动降级为前复权(qfq)")

        all_codes = list(codes)

        # ST/*ST 过滤
        if exclude_st or exclude_xst:
            self._ensure_name_table(log_callback)
            name_map = self.provider.get_stock_name_map()
            filtered = []
            for cd in all_codes:
                name = name_map.get(cd, "")
                if exclude_st and exclude_xst:
                    if "ST" in name or "*ST" in name:
                        continue
                elif exclude_st:
                    if name.startswith("ST") or name.startswith("*ST"):
                        continue
                elif exclude_xst:
                    if "*ST" in name:
                        continue
                filtered.append(cd)
            if len(filtered) < len(all_codes):
                _log(f"[Scanner] 排除 ST/*ST: {len(all_codes) - len(filtered)} 只, 剩余 {len(filtered)} 只")
            all_codes = filtered

        total = len(all_codes)
        if total == 0:
            _log("[Scanner] 指定股票列表为空")
            return []

        _log(f"[Scanner] 快速通道: {total} 只 (跳过 L1)")

        # L2: 日级别评估
        rt_map = {}
        if with_realtime:
            rt_map = self.provider.get_realtime_quotes(all_codes) or {}
            self._last_rt_missing = [cd for cd in all_codes if cd not in rt_map]
            _log(f"[L2] 实时行情: {len(rt_map)}/{total} 只")
        signals = []
        no_data = 0
        ann_map = self._load_annotation_map(strategy.name)
        profile = self._load_profile(strategy.name)
        _l2_degraded_before = self.provider.factor_download_failures()
        for idx, cd in enumerate(all_codes):
            if cancel_event is not None and cancel_event.is_set():
                if log_callback:
                    log_callback("[L2] 已取消")
                break
            df = call_with_deadline(
                self.provider.get_kline, DEFAULT_STOCK_READ_TIMEOUT_S,
                cd, DEFAULT_MAX_BARS_SCAN,
                adjust=adj_mode, default=None)
            if progress_callback:
                progress_callback(idx + 1, total, cd)
            if df is None or len(df) < DEFAULT_MIN_BARS:
                no_data += 1
                continue
            # 盘中：拼接实时行情
            if with_realtime:
                rt = rt_map.get(cd)
                if rt:
                    df = self._stitch_realtime(df, cd, rt, target_date)

            try:
                sig = strategy.evaluate(cd, df, target_date, check_bottom=check_bottom)
                if sig:
                    if hasattr(strategy, "scorer") and strategy.scorer is not None:
                        try:
                            from engine.feature_extractor import extract_features
                            features = extract_features(df, target_date, cd)
                            sig.score_detail = strategy.scorer.score(features)
                            sig.score = sig.score_detail.get("total", 0)
                            sig.meta["features"] = features
                            self._apply_profile_adjust(sig, features, profile)
                            self._apply_annotation_weight(sig, ann_map)
                            sig.score_detail["total"] = sig.score
                        except Exception:
                            pass
                    signals.append(sig)
            except Exception:
                continue

        msg = f"[L2] 结果: {len(signals)} 只入选"
        if no_data:
            msg += f" (停牌/无数据 {no_data} 只)"
        _l2_degraded = self.provider.factor_download_failures() - _l2_degraded_before
        if _l2_degraded:
            msg += f" (因子缺失按不复权 {_l2_degraded} 只)"
        _log(msg)

        # L3: 实时确认
        if with_realtime and signals and (cancel_event is None or not cancel_event.is_set()):
            _log(f"[L3] 实时确认 {len(signals)} 只...")
            rt_codes = [s.code for s in signals]
            rt_quotes = self.provider.get_realtime_quotes(rt_codes)
            confirmed = []
            missing_codes = []
            for sig in signals:
                if sig.code not in rt_quotes:
                    missing_codes.append(sig.code)
                    continue
                df2 = call_with_deadline(
                    self.provider.get_kline, DEFAULT_STOCK_READ_TIMEOUT_S,
                    sig.code, DEFAULT_MAX_BARS_SCAN,
                    adjust=adj_mode, default=None)
                if df2 is not None:
                    rt = rt_quotes.get(sig.code, {})
                    if rt:
                        df2 = self._stitch_realtime(df2, sig.code, rt, target_date)
                    if strategy.confirm(df2):
                        confirmed.append(sig)
            if missing_codes:
                self._last_rt_missing = list(dict.fromkeys(
                    self._last_rt_missing + missing_codes))
                _log(f"[L3] 无实时行情，丢弃 {len(missing_codes)} 只未确认信号")
            signals = confirmed
            _log(f"[L3] 确认通过: {len(signals)} 只")

        # 填充股票名称
        name_map = self.provider.get_stock_name_map()
        for sig in signals:
            if not sig.name:
                sig.name = name_map.get(sig.code, sig.code)

        signals.sort(key=lambda s: s.score, reverse=True)
        return signals
