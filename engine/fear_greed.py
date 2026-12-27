# -*- coding: utf-8 -*-
"""贪恐指数引擎。

计算 A 股市场贪婪恐惧指数（Fear & Greed Index）。
从 V3.2 core/fear_greed.py 移植，适配 DataProvider 接口。

盘中模式(mode="intraday"):
  - 用本地全市场前 800 只降维采样
  - 几秒完成
  - 结果仅供实时参考，不写缓存

盘后模式(mode="post_market"):
  - 全市场 5000+ 只扫描
  - 精细全量重算
  - 结果写入本地缓存和历史

算法维度:
  - 广度(Breadth): close vs MA5，权重 35%
  - 动能(Momentum): close vs prev_close，权重 35%
  - 极端杀跌(Extreme): close < MA20 且跌幅 > 动态阈值，权重 30%
  - 大盘保护: 上证跌幅 >1% 时施加惩罚
  - 3日平滑处理
"""
import os, json, time, threading, importlib.util
from typing import Optional, Callable

from config import DATA_DIR


class FearGreedEngine:
    """贪恐指数计算引擎。

    使用方式:
        engine = FearGreedEngine(provider)
        result = engine.calculate()                   # 盘后全量
        result = engine.calculate(mode="intraday")    # 盘中降维
        history = engine.load_history()               # 历史数据
    """

    LOOKBACK_BARS = 60
    MIN_ACTIVE_INTRADAY = 20
    MIN_ACTIVE_POST = 50
    SMOOTH_DAYS = 3
    # 取实时行情的总时限与取名称表的时限（秒）。
    # 为什么需要：这条链原来是同步无预算的，历史问题——一次网络阻塞让
    # 「实时行情/名称表 → 日线」拖了 80 秒，把推送推迟了一分多钟。
    REALTIME_BUDGET_S = 3.0
    NAME_MAP_BUDGET_S = 3.0

    def __init__(self, provider, tdx_path=None):
        self.provider = provider
        self.on_log: Optional[Callable] = None
        self._fallback_providers = self._build_fallback_providers(tdx_path)

    def _build_fallback_providers(self, tdx_path):
        providers = []
        seen = {type(self.provider).__name__}

        def add(cls, module_name):
            if cls.__name__ in seen:
                return
            if importlib.util.find_spec(module_name) is None:
                return
            try:
                providers.append(cls(tdx_path or ""))
                seen.add(cls.__name__)
            except Exception:
                pass

        from data import MootdxProvider, PyTdxProvider
        add(MootdxProvider, "mootdx")
        add(PyTdxProvider, "pytdx")
        return providers

    def _get_stock_list(self):
        stocks = self.provider.get_stock_list()
        if stocks:
            return stocks
        for provider in self._fallback_providers:
            try:
                stocks = provider.get_stock_list()
                if stocks:
                    return stocks
            except Exception:
                continue
        return stocks

    def _get_kline(self, code, max_bars):
        df = self.provider.get_kline(code, max_bars)
        if df is not None and len(df) >= 6:
            return df
        for provider in self._fallback_providers:
            try:
                df = provider.get_kline(code, max_bars)
                if df is not None and len(df) >= 6:
                    return df
            except Exception:
                continue
        return df

    def _get_stock_name_map(self):
        """取股票名称表（本地不够 500 条时按来源顺序补），整体带时限。

        带时限的原因：名称表缺失时会触发联网刷新，而调用方（盘中贪恐/推送）
        等不起；超时就先用本地现有的名字，联网刷新留在后台线程里跑完。
        """
        deadline = time.monotonic() + self.NAME_MAP_BUDGET_S
        name_map, _ok = _call_with_budget(self.provider.get_stock_name_map, (),
                                          self.NAME_MAP_BUDGET_S)
        if not name_map:
            name_map = {}
        if len(name_map) >= 500:
            return name_map
        for provider in self._fallback_providers:
            remain = deadline - time.monotonic()
            if remain <= 0.05:
                break
            candidate, _ok = _call_with_budget(provider.get_stock_name_map, (), remain)
            if candidate:
                name_map.update(candidate)
            if len(name_map) >= 500:
                break
        return name_map

    def _get_latest_date(self):
        latest = self.provider.get_latest_date()
        if latest:
            return latest
        for provider in self._fallback_providers:
            try:
                latest = provider.get_latest_date()
                if latest:
                    return latest
            except Exception:
                continue
        return ""

    def latest_data_date(self) -> str:
        """返回本地最新可用的日线日期（YYYYMMDD）。"""
        return self._get_latest_date()

    def _get_realtime_quotes(self, codes):
        """取实时行情：按来源顺序试，整体预算 REALTIME_BUDGET_S 秒。

        每个来源都用守护线程 + 等待上限（_call_with_budget）兜底：超时的调用留在
        后台自己结束，不再阻塞调用方。超时/失败都记一行来源与耗时，便于定位。
        """
        candidates = []
        if getattr(self.provider, "supports_realtime", lambda: False)():
            candidates.append(self.provider)
        for provider in self._fallback_providers:
            if getattr(provider, "supports_realtime", lambda: False)():
                candidates.append(provider)
        deadline = time.monotonic() + self.REALTIME_BUDGET_S
        for provider in candidates:
            remain = deadline - time.monotonic()
            if remain <= 0.05:
                self._log("实时行情: 预算用尽，放弃剩余来源")
                break
            name = type(provider).__name__
            started = time.monotonic()
            quotes, finished = _call_with_budget(provider.get_realtime_quotes, (codes,), remain)
            if quotes:
                return quotes
            if not finished:
                self._log("实时行情: %s 超时 %.2fs（预算 %.2fs），换下一个来源"
                          % (name, time.monotonic() - started, remain))
        return {}

    def _get_index_kline(self, code, max_bars):
        for provider in [self.provider] + self._fallback_providers:
            local = getattr(provider, "_local", None)
            for candidate in (provider, local):
                if candidate is None or not hasattr(candidate, "get_index_kline"):
                    continue
                try:
                    df = candidate.get_index_kline(code, max_bars)
                    if df is not None and len(df) > 0:
                        return df
                except Exception:
                    continue
        return None

    # ═══════════════════════════════════════════
    #  主入口
    # ═══════════════════════════════════════════

    def calculate(
        self,
        target_date: str = None,
        mode: str = "post_market",
    ) -> Optional[dict]:
        """计算贪恐指数。

        Args:
            target_date: 目标日期 YYYYMMDD。None=自动检测最新日期。
            mode: "post_market"(盘后全量) 或 "intraday"(盘中降维)

        Returns:
            {"value": float, "label": str, "breadth": float, ...}
            或 None（数据不足时）。
        """
        is_intraday = (mode == "intraday")

        # ── 检查缓存（仅盘后模式）──
        if target_date and not is_intraday:
            cached = self._load_by_date(target_date)
            if cached:
                self._log(f"loaded cached data for {target_date}")
                return cached

        # ── Step 1: 获取股票池 ──
        stocks = self._get_stocks(is_intraday)
        if not stocks:
            self._log("no stocks, fallback to cache")
            return self._load_cache()

        stocks = self._filter_stocks(stocks)
        if not stocks:
            self._log("no stocks after filter, fallback to cache")
            return self._load_cache()

        self._log(f"{len(stocks)} stocks in pool")

        # ── Step 2: 确定目标日期 ──
        if not target_date:
            target_date = self._get_latest_date()

        # ── Step 3: 读取 K 线数据 ──
        bars = self._read_bars(stocks, target_date)
        if not bars:
            return self._load_cache()

        # ── Step 4: 过滤僵尸股 ──
        bars = self._filter_active(bars)
        active_count = len(bars)
        min_active = self.MIN_ACTIVE_INTRADAY if is_intraday else self.MIN_ACTIVE_POST
        if active_count < min_active:
            self._log(f"only {active_count} active (min={min_active}), fallback")
            return self._load_cache()

        # ── Step 5: 三维度计算 ──
        result = self._compute_dimensions(bars, active_count)
        raw = (
            result["breadth"] * 0.35
            + result["momentum"] * 0.35
            + result["extreme_score"] * 0.30
        )
        raw = max(0, min(100, raw))

        # ── Step 6: 大盘保护 ──
        index_chg = self._read_index_change(target_date)
        if index_chg is not None and index_chg < -1.0 and raw > 50:
            penalty = min(15, (raw - 50) * 0.3 + 10)
            raw -= penalty
            self._log(f"index: SH={index_chg:+.2f}%, FG -{penalty:.1f}")

        raw = max(0, min(100, raw))

        # ── Step 7: 3日平滑 ──
        smooth = self._apply_smoothing(raw, target_date)

        # ── 标签 ──
        v = smooth
        if v < 25:   label = "极度恐惧"
        elif v < 45: label = "恐惧"
        elif v < 55: label = "中性"
        elif v < 75: label = "贪婪"
        else:        label = "极度贪婪"

        result.update({
            "value": round(smooth, 1),
            "label": label,
            "date": target_date,
            "total_stocks": len(stocks),
            "active_count": active_count,
        })

        # ── 保存缓存（仅盘后）──
        if not is_intraday:
            self._save_cache(result)
            if target_date:
                self._save_by_date(target_date, result)
            self._append_history(result)
        else:
            result["mode"] = "intraday"

        self._log(
            f"FG={smooth:.1f} ({label}) | "
            f"B={result['breadth']:.1f} M={result['momentum']:.1f} "
            f"E={result.get('extreme', 0)} | active={active_count}"
        )
        return result

    # ═══════════════════════════════════════════
    #  Step 1: 股票池
    # ═══════════════════════════════════════════

    def live_index(self, max_stocks: int = 300) -> Optional[dict]:
        """盘中实时贪恐指数：抽样全市场股票的实时价计算，不写缓存。

        全程记耗时（股票池 / 实时行情 / 日线 / 合计），便于在推送日志里定位慢点；
        实时行情与名称表都走带时限取数（见 _get_realtime_quotes / _get_stock_name_map）。
        """
        from datetime import datetime as _dt
        started_all = time.monotonic()
        today = _dt.now().strftime("%Y%m%d")
        stocks = self._get_stock_list()
        if not stocks:
            return self.latest_cached()
        if len(stocks) > max_stocks:
            step = max(1, len(stocks) // max_stocks)
            stocks = stocks[::step][:max_stocks]
        stocks = self._filter_stocks(stocks)
        if not stocks:
            return self.latest_cached()

        started_pool = time.monotonic()

        codes = [s[0] for s in stocks]
        quotes = self._get_realtime_quotes(codes)
        if not quotes:
            self._log("live_index: 实时行情不可用（0 条），本次不出实时值")
            return None
        started_quote = time.monotonic()

        # 先用实时价筛一遍：没有有效价的股票不读日线（省 I/O），也让日志能区分
        # 「没有有效实时价」与「有效样本不足」——旧实现两种情况都写成 only 0 active。
        live = []
        for s in stocks:
            q = quotes.get(s[0])
            if not q:
                continue
            try:
                price = float(q.get("price", 0) or 0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            live.append((s[0], q, price))
        if not live:
            self._log("live_index: 实时行情 %d 只全无有效价，本次不出实时值" % len(stocks))
            return None

        bars = {}
        for code, q, price in live:
            df = self._get_kline(code, self.LOOKBACK_BARS)
            if df is None or len(df) < 5:
                continue
            try:
                dates = [str(x) for x in df["date"].tolist()]
                closes = [float(x) for x in df["close"].tolist()]
                highs = [float(x) for x in df["high"].tolist()]
                lows = [float(x) for x in df["low"].tolist()]
            except Exception:
                continue
            hist = [(d, c, h, l) for d, c, h, l in zip(dates, closes, highs, lows) if d < today]
            if len(hist) < 5:
                continue
            hc = [x[1] for x in hist]
            hh = [x[2] for x in hist]
            hl = [x[3] for x in hist]
            live_high = max(hh[-1], float(q.get("high", price) or price))
            live_low = min(hl[-1], float(q.get("low", price) or price))
            bars[code] = {
                "closes": hc + [price],
                "dates": [x[0] for x in hist] + [today],
                "highs": hh + [live_high],
                "lows": hl + [live_low],
            }

        self._log(
            "live_index 耗时: 股票池 %.2fs / 实时行情 %.2fs / 日线 %.2fs / 合计 %.2fs"
            % (started_pool - started_all, started_quote - started_pool,
               time.monotonic() - started_quote, time.monotonic() - started_all)
        )
        if len(bars) < self.MIN_ACTIVE_INTRADAY:
            self._log("live_index: only %d active (min=%d)"
                      % (len(bars), self.MIN_ACTIVE_INTRADAY))
            return None
        bars = self._filter_active(bars)
        if len(bars) < self.MIN_ACTIVE_INTRADAY:
            return None
        dims = self._compute_dimensions(bars, len(bars))
        raw = dims["breadth"] * 0.35 + dims["momentum"] * 0.35 + dims["extreme_score"] * 0.30
        raw = max(0, min(100, raw))
        if raw < 25:
            label = "极度恐惧"
        elif raw < 45:
            label = "恐惧"
        elif raw < 55:
            label = "中性"
        elif raw < 75:
            label = "贪婪"
        else:
            label = "极度贪婪"
        result = {
            "value": round(raw, 1),
            "label": label,
            "date": today,
            "mode": "intraday",
            "breadth": dims["breadth"],
            "momentum": dims["momentum"],
            "extreme": dims["extreme"],
            "active_count": len(bars),
        }
        self._log(f"live_index: FG={result['value']} ({label}) active={len(bars)}")
        return result


    def _get_stocks(self, is_intraday: bool) -> list:
        """获取股票列表。盘中用本地全市场前 800，盘后用全市场。"""
        if is_intraday:
            return self._get_intraday_stocks()
        return self._get_stock_list()

    def _get_intraday_stocks(self) -> list:
        """盘中降维：不再使用 MiniQMT 成分，直接用本地全市场前 800 只。"""
        all_stocks = self.provider.get_stock_list()
        if all_stocks:
            return all_stocks[:800]
        return []

    def _filter_stocks(self, stocks: list) -> list:
        """Exclude ST/delisting stocks from sentiment universe."""
        try:
            excluded = self._excluded_st_codes()
        except Exception:
            return stocks
        if not excluded:
            return stocks
        return [s for s in stocks if s[0] not in excluded]

    def _excluded_st_codes(self) -> set:
        cached = getattr(self, "_st_excluded_cache", None)
        if cached is not None:
            return cached
        try:
            name_map = self._get_stock_name_map()
        except Exception:
            return set()
        result = set()
        for code, name in name_map.items():
            if "ST" in str(name).upper() or "退" in str(name):
                result.add(code)
        self._st_excluded_cache = result
        return result

    # ═══════════════════════════════════════════
    #  Step 3: 读取 K 线
    # ═══════════════════════════════════════════

    def _read_bars(self, stocks: list, target_date: str) -> dict:
        """读取每只股票的最近 N 根 K 线。"""
        result = {}
        for code, fpath in stocks:
            df = self._get_kline(code, self.LOOKBACK_BARS)
            if df is None or len(df) < 6:
                continue
            # 截断到目标日期
            mask = df["date"] <= target_date
            df = df[mask]
            if len(df) < 6:
                continue
            if str(df["date"].iloc[-1]) != str(target_date):
                continue
            result[code] = {
                "closes": df["close"].values.tolist(),
                "dates": df["date"].values.tolist(),
                "highs": df["high"].values.tolist(),
                "lows": df["low"].values.tolist(),
            }
        return result

    # ═══════════════════════════════════════════
    #  Step 4: 过滤僵尸/新股
    # ═══════════════════════════════════════════

    def _filter_active(self, bars: dict) -> dict:
        """过滤异常值和僵尸股。"""
        import numpy as np
        all_closes = []
        for b in bars.values():
            if len(b["closes"]) >= 5:
                all_closes.extend(b["closes"][-5:])
        if not all_closes:
            return {}

        median_price = np.median(all_closes)
        active = {}
        for code, b in bars.items():
            closes = b["closes"]
            if len(closes) < 5:
                continue
            recent_avg = np.mean(closes[-5:])
            if median_price > 0:
                ratio = recent_avg / median_price
                if 0.01 < ratio < 100:
                    active[code] = b
        return active

    def _compute_dimensions(self, bars: dict, active_count: int) -> dict:
        """计算广度、动能、极端杀跌。

        极端阈值先按全市场跌幅统一统计，再批量判定，避免遍历顺序影响结果。
        """
        import numpy as np
        up_count = 0
        down_count = 0
        momentum_up = 0
        momentum_total = 0
        extreme_count = 0
        total_valid = 0
        all_drops = []
        rows = []
        for code, b in bars.items():
            closes = b["closes"]
            if len(closes) < 6:
                continue
            total_valid += 1

            last_close = closes[-1]
            prev_close = closes[-2] if len(closes) >= 2 else last_close

            # breadth: close vs MA5
            ma5 = np.mean(closes[-6:-1]) if len(closes) >= 6 else np.mean(closes[:-1])
            if last_close > ma5:
                up_count += 1
            else:
                down_count += 1

            # momentum: close vs prev_close
            if last_close > prev_close:
                momentum_up += 1
            momentum_total += 1

            drop = None
            if prev_close > 0:
                drop = (prev_close - last_close) / prev_close * 100
                all_drops.append(drop)
            rows.append((last_close, closes, drop))

        positive_drops = [d for d in all_drops if d > 0]
        avg_drop = float(np.mean(positive_drops)) if positive_drops else 5.0
        threshold = max(5.0, abs(avg_drop) * 2)
        for last_close, closes, drop in rows:
            if drop is None or len(closes) < 20:
                continue
            ma20 = np.mean(closes[-20:])
            if last_close < ma20 and drop > threshold:
                extreme_count += 1

        breadth = (up_count / (up_count + down_count)) * 100 if (up_count + down_count) > 0 else 50
        momentum = (momentum_up / momentum_total) * 100 if momentum_total > 0 else 50
        extreme_ratio = extreme_count / total_valid * 100 if total_valid > 0 else 0
        extreme_score = max(0, 100 - extreme_ratio * 5)

        return {
            "breadth": round(breadth, 1),
            "momentum": round(momentum, 1),
            "extreme": extreme_count,
            "extreme_ratio": round(extreme_ratio, 1),
            "extreme_score": round(extreme_score, 1),
            "up_count": up_count,
            "down_count": down_count,
            "total_valid": total_valid,
        }

    # ═══════════════════════════════════════════
    #  Step 6: 大盘保护
    # ═══════════════════════════════════════════

    def _read_index_change(self, target_date: str) -> Optional[float]:
        """读取上证指数当日涨跌幅。"""
        df = self._get_index_kline("000001", 5)
        if df is None or len(df) < 2:
            # Try reading from TDX path directly
            return None
        mask = df["date"] == target_date
        if mask.sum() == 0:
            return None
        idx = df[mask].index
        if len(idx) == 0:
            return None
        i = idx[0]
        if i == 0:
            return None
        prev = df.iloc[i - 1]["close"]
        curr = df.iloc[i]["close"]
        if prev > 0:
            return (curr - prev) / prev * 100
        return None

    # ═══════════════════════════════════════════
    #  Step 7: 3日平滑
    # ═══════════════════════════════════════════

    def _apply_smoothing(self, raw_value: float, date_str: str) -> float:
        """3日平滑：与前两日加权平均。"""
        history = self._load_raw_cache()
        prev = history.get("prev", raw_value)
        prev2 = history.get("prev2", raw_value)
        smoothed = raw_value * 0.5 + prev * 0.3 + prev2 * 0.2
        history["prev2"] = prev
        history["prev"] = raw_value
        self._save_raw_cache(history)
        return max(0, min(100, smoothed))

    # ═══════════════════════════════════════════
    #  缓存
    # ═══════════════════════════════════════════

    def _cache_dir(self) -> str:
        d = os.path.join(str(DATA_DIR), "fear_greed")
        os.makedirs(d, exist_ok=True)
        return d

    def latest_cached(self) -> Optional[dict]:
        """读取最近一次盘后缓存，供启动时展示（不触发计算）。"""
        return self._load_cache()

    def _load_cache(self) -> Optional[dict]:
        try:
            path = os.path.join(self._cache_dir(), "latest.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return None

    def _save_cache(self, result: dict):
        try:
            path = os.path.join(self._cache_dir(), "latest.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _load_by_date(self, date_str: str) -> Optional[dict]:
        try:
            path = os.path.join(self._cache_dir(), f"{date_str}.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return None

    def _save_by_date(self, date_str: str, result: dict):
        try:
            path = os.path.join(self._cache_dir(), f"{date_str}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _append_history(self, result: dict):
        try:
            path = os.path.join(self._cache_dir(), "history.json")
            history = []
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    history = json.load(f)
            entry = {
                "date": result["date"],
                "value": result["value"],
                "label": result["label"],
                "breadth": result["breadth"],
                "momentum": result["momentum"],
                "extreme": result.get("extreme", 0),
                "active_count": result.get("active_count", 0),
            }
            history = [h for h in history if h.get("date") != entry["date"]]
            history.append(entry)
            history.sort(key=lambda h: h.get("date", ""))
            with open(path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def build_history(self, start_date: str, end_date: str, progress_cb=None,
                       cancel_event=None, quiet=False) -> int:
        from domain.calendar import is_trade_day
        from datetime import datetime as _dt, timedelta
        sd = _dt.strptime(start_date, "%Y%m%d")
        ed = _dt.strptime(end_date, "%Y%m%d")
        d = sd
        count = 0
        failed = []
        old_log = self.on_log
        if quiet:
            self.on_log = None
        try:
            while d <= ed:
                if cancel_event is not None and cancel_event.is_set():
                    break
                ds = d.strftime("%Y%m%d")
                if is_trade_day(d) and not self._load_by_date(ds):
                    try:
                        self.calculate(target_date=ds, mode="post_market")
                        count += 1
                        if progress_cb:
                            progress_cb(count, ds)
                    except Exception as e:
                        failed.append(f"{ds}: {e}")
                d += timedelta(days=1)
        finally:
            self.on_log = old_log
        if failed:
            self._log(f"build_history failed {len(failed)} days: {failed[:3]}")
        if not quiet:
            self._log(f"build_history: {count} new days")
        return count

    def load_history(self) -> list:
        try:
            path = os.path.join(self._cache_dir(), "history.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return self._normalize_history(json.load(f))
        except Exception:
            pass
        return []

    def _normalize_history(self, history: list) -> list:
        by_date = {}
        for item in history:
            if isinstance(item, dict) and item.get("date"):
                by_date[item["date"]] = item
        return [by_date[date] for date in sorted(by_date)]

    def load_or_rebuild_history(self) -> list:
        """Load history; if empty, rebuild from daily cache JSON files."""
        history = self.load_history()
        if history:
            return history
        import glob
        cache_dir = self._cache_dir()
        daily_files = glob.glob(os.path.join(cache_dir, "20*.json"))
        if not daily_files:
            return []
        history = []
        for fp in sorted(daily_files):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if "date" in d and "value" in d:
                    history.append(d)
            except Exception:
                pass
        if history:
            self._log(f"Rebuilt {len(history)} history entries from daily caches")
        return self._normalize_history(history)

    def _raw_cache_path(self) -> str:
        return os.path.join(self._cache_dir(), "_smooth.json")

    def _load_raw_cache(self) -> dict:
        try:
            path = self._raw_cache_path()
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return {}

    def _save_raw_cache(self, cache: dict):
        try:
            with open(self._raw_cache_path(), "w", encoding="utf-8") as f:
                json.dump(cache, f)
        except Exception:
            pass

    def _log(self, msg: str):
        if self.on_log:
            self.on_log(f"[FearGreed] {msg}")


# ═══════════════════════════════════════════════
#  带时限取数 / 实时贪恐缓存
# ═══════════════════════════════════════════════

def _call_with_budget(fn, args=(), timeout=3.0):
    """在守护线程里跑 fn(*args)，最多等 timeout 秒 → (结果|None, 是否按时返回)。

    为什么用线程：这些取数函数是同步阻塞的（网络 / 文件），没有可中断的超时参数。
    守护线程保证「即使某次调用永远卡住，也不会拖住调用方、更不会阻止进程退出」；
    超时的那次调用留在后台自行结束（拿到结果也不会再用）。
    """
    box = {}
    done = threading.Event()

    def _run():
        try:
            box["value"] = fn(*args)
        except Exception as exc:          # 取数抛错等价于「这次没拿到」
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_run, name="fg-fetch", daemon=True).start()
    if not done.wait(max(0.05, float(timeout))):
        return None, False
    return box.get("value"), True


def _now_hms() -> str:
    """当前本地时间 HH:MM:SS（用于推送文案标注实时快照时间）。"""
    from datetime import datetime as _dt
    return _dt.now().strftime("%H:%M:%S")


class LiveIndexCache:
    """盘中实时贪恐的「带时限缓存 + 有界等待」，供推送这类时效敏感场景使用。

    硬保证：推送绝不被贪恐行拖慢。规则：
      - 缓存未过期（ttl_s）→ 立即返回（fresh=true）；
      - 缓存过期 → 起后台线程重算，调用方最多等 wait_s 秒；
      - 等到 → 返回新值（fresh=true）；等不到 → 返回上一份并标注快照时间
        （fresh=false），后台算完写回缓存供下次使用；
      - 既没算出来也没有历史值 → (None, false)，由调用方回退盘后缓存。

    返回 ``(result|None, fresh: bool)``；result 额外带 "fetched_at"（HH:MM:SS）。
    只接受 mode == "intraday" 的真实时结果：live_index() 在拿不到股票池时会
    返回盘后缓存（mode 不是 intraday），那种值不能被标成「实时」。
    """

    def __init__(self, engine, ttl_s: float = 180.0, wait_s: float = 4.0, log=None):
        self._engine = engine
        self.ttl_s = float(ttl_s)
        self.wait_s = float(wait_s)
        self._log_fn = log
        self._lock = threading.Lock()
        self._result = None
        self._stamp = 0.0
        self._version = 0     # 每拿到一个新结果 +1
        self._attempt = 0     # 每次后台重算结束（成功或失败）+1
        self._busy = False

    def _say(self, msg: str):
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def get(self, wait_s: float = None):
        """→ (result|None, fresh)；最多阻塞 wait_s 秒（默认 self.wait_s）。"""
        budget = self.wait_s if wait_s is None else max(0.0, float(wait_s))
        with self._lock:
            if self._result is not None and (time.monotonic() - self._stamp) < self.ttl_s:
                return dict(self._result), True
            version = self._version
            attempt = self._attempt
            if not self._busy:
                self._busy = True
                self._say("实时指数缓存已过期，转为后台重算（本次最多等 %.1fs）" % budget)
                threading.Thread(target=self._compute, name="fg-live-refresh",
                                 daemon=True).start()
        # 等到「拿到新值」或「本次重算结束」就返回：重算很快失败时不必空等满预算。
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            time.sleep(0.05)
            with self._lock:
                if self._version != version:
                    return dict(self._result), True
                if self._attempt != attempt:
                    break
        with self._lock:
            if self._result is not None:
                self._say("实时指数未算完/未算出，改用上一份快照")
                return dict(self._result), False
        self._say("实时指数未算出且无历史快照，本次不显示贪恐行")
        return None, False

    def _compute(self):
        try:
            result = self._engine.live_index()
        except Exception as exc:
            self._say("实时指数计算失败: %s" % exc)
            result = None
        with self._lock:
            if result and result.get("mode") == "intraday":
                payload = dict(result)
                payload["fetched_at"] = _now_hms()
                self._result = payload
                self._stamp = time.monotonic()
                self._version += 1
            self._attempt += 1
            self._busy = False
