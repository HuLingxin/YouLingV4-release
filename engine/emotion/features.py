# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""因子计算：由「全市场日线」一次遍历算出区间内每天的因子原始量。

设计要点（见 docs/plan-emotion-index.md §4.2 / §4.3 / §4.9）：
  · 性能：每只股票只处理一遍，按全局日期轴做向量化累加；不做「按天再遍历全市场」。
  · 复权：HighLow 需要 qfq；但 data/adjuster.py 缓存过期会联网，全市场规模不可接受，
    故这里只吃调用方传入的本地因子（extract 只读 market_data/xdxr/*.json），
    并且只对「区间内确有除权事件」的股票做修正 —— 没有事件的股票 raw 即正确。
  · 缺失：一律 NaN，不填 0；数据缺口必须显式可见（见 §4.7）。
  · 二期：涨跌停（Limit）与短线情绪（ShortTerm）在**同一次遍历**里向量化累加，
    不再多读一遍行情；涨停价口径来自 domain/limit_price.py（真实涨停价，按分取整）。

【特殊备注：可整体回滚】二期新增的涨跌停 / 短线情绪同样只在本模块内，删除 engine/emotion/
即完全复原（见 docs/plan-emotion-index.md §11）。
"""

import numpy as np
import pandas as pd

from domain.limit_price import EPS as _LIMIT_EPS
from domain.limit_price import get_limit_pct

from . import config


def _qfq_close(odate, oclose, factors):
    """区间内前复权收盘价（内存计算，不读盘、不联网）。

    口径与 data/adjuster.py::_apply_qfq 一致：逐条事件、
    复权因子 = 除权参考价 / 前收盘，
    参考价 = (前收盘 - 每股现金红利 + 配股价 × 每股配股) / (1 + 每股送股 + 每股配股)，
    然后对「除权日之前」的价格乘以该因子。
    为什么自己实现而不调 Adjuster：Adjuster 的因子缓存过期时会联网下载（见 §4.3）。
    """
    adj = np.array(oclose, dtype="float64", copy=True)
    for f in sorted(factors, key=lambda x: str(x.get("date", ""))):
        ex_date = str(f.get("date", ""))
        if not ex_date:
            continue
        before = odate < ex_date
        if not before.any():
            continue
        pre_idx = int(np.count_nonzero(before)) - 1      # 除权前最后一个交易日
        pre_close = float(adj[pre_idx])
        if pre_close <= 0:
            continue
        dividend = float(f.get("fenhong") or 0.0) / 10.0   # TDX：每 10 股派现（元）
        bonus = float(f.get("songgu") or 0.0) / 10.0       # 每 10 股送股
        rights = float(f.get("peigu") or 0.0) / 10.0       # 每 10 股配股
        rights_price = float(f.get("peigujia") or 0.0)
        if not any((dividend, bonus, rights)):
            continue                                       # 只有配股价没有比例 → 无实质除权
        ref_price = (pre_close - dividend + rights_price * rights) / (1.0 + bonus + rights)
        if ref_price <= 0:
            continue
        adj[before] *= ref_price / pre_close
    return adj


def _new_high_low(hl_close, lookback):
    """新高/新低：收盘价 ≥ / ≤ 过去 lookback 日（含当日）极值；样本不足为 False。"""
    s = pd.Series(hl_close, dtype="float64")
    rmax = s.rolling(lookback, min_periods=lookback).max().to_numpy()
    rmin = s.rolling(lookback, min_periods=lookback).min().to_numpy()
    hi = np.where(np.isnan(rmax), False, hl_close >= rmax)
    lo = np.where(np.isnan(rmin), False, hl_close <= rmin)
    return hi, lo


def _limit_px(prev_close, pct):
    """按分四舍五入算涨停价（向量化版，口径同 domain/limit_price.limit_price）。

    为什么不用 round()：Python / numpy 的 round 是银行家舍入，x.xx5 处会少一分；
    这里统一 floor(x * 100 + 0.5)（+1e-9 抵消浮点表示误差），与 Decimal 的 ROUND_HALF_UP 一致。
    """
    with np.errstate(invalid="ignore"):
        x = np.asarray(prev_close, dtype="float64") * (1.0 + pct) * 100.0
    return np.floor(x + 0.5 + 1e-9) / 100.0


class EmotionFeatureEngine:
    """把「全市场日线」折算成「逐日因子原始量」。

    输入约定：
      bars_by_code: {code: DataFrame[date, open, high, low, close, amount, vol]}，
                    date 为 'YYYYMMDD' 字符串、升序（可含目标区间之外的数据）
      dates:        目标日期轴（'YYYYMMDD' 升序字符串列表；含预热段）
      xdxr_by_code: {code: [{'date','fenhong','songgu','peigu','peigujia'}, ...]}，
                   **只来自本地缓存**；某 code 不在其中 = 该股复权因子未知 → 退出 HighLow
      index_close:  pd.Series(date -> 收盘)，用于波动率（默认上证）
      index_extra:  {指数代码: pd.Series(date -> 收盘)}，三期 RiskAppetite 用；
                    缺键 / 序列为空 → risk_appetite 保持 NaN（不填 0）
    """

    def __init__(self, log=None):
        self._log = log

    # ── 主入口 ──────────────────────────────────────────────────────────
    def compute_series(self, bars_by_code, dates, *, xdxr_by_code=None,
                       index_close=None, index_extra=None, name_by_code=None,
                       progress_cb=None, heartbeat=None):
        """返回 {date: {'raw': {...}, 'meta': {...}}}，只含 dates 中的日期。

        name_by_code: {code: 名称}，用于 ST 的涨跌幅（主板 ST 是 5%）。**只读本地名称表**，
        不触发任何联网（见 engine/scanner.py 的两层名称口径）；缺省表示一律按非 ST 处理。
        """
        n = len(dates)
        if n == 0:
            return {}
        dates_arr = np.asarray([str(d) for d in dates], dtype="<U8")
        start, end = str(dates[0]), str(dates[-1])

        # 累加器（长度 = 日期轴），逐股票向量化累加
        zero = lambda: np.zeros(n, dtype="float64")
        adv, dec, flat = zero(), zero(), zero()
        up_amt, down_amt, tot_amt = zero(), zero(), zero()
        ret_sum, ret_cnt = zero(), zero()
        new_high, new_low, hl_cnt = zero(), zero(), zero()
        valid_cnt, xdxr_missing_cnt = zero(), zero()
        # 二期：涨跌停统计 + 短线情绪（与上面共用同一次遍历，不额外读盘/遍历）
        limit_up, limit_down, touch_up = zero(), zero(), zero()
        new_listing = zero()
        lu_prev_ret, lu_prev_cnt = zero(), zero()
        first_board, first_to_second = zero(), zero()
        high_ret, high_cnt = zero(), zero()
        max_board = zero()

        total = len(bars_by_code)
        for i, (code, df) in enumerate(bars_by_code.items()):
            if heartbeat is not None and i % 500 == 0:
                heartbeat()
            if progress_cb is not None and i % 200 == 0:
                progress_cb(i, total)
            if df is None or len(df) < 2:
                continue

            cols = ["date", "close", "amount"]
            if "high" in df.columns:
                cols.append("high")
            sub = df.loc[:, cols]
            sub = sub.assign(date=sub["date"].astype(str))
            sub = sub.drop_duplicates(subset="date", keep="last").sort_values("date")
            # 本地序列位置（0 = 本地第一根）：识别“上市不足 N 个交易日”的次新股。
            # 必须在裁剪到目标区间**之前**算，否则区间起点会被误判成上市首日。
            opos = np.arange(sub.shape[0], dtype="int64")
            in_win = ((sub["date"] >= start) & (sub["date"] <= end)).to_numpy()
            sub = sub[in_win]
            opos = opos[in_win]
            odate = sub["date"].to_numpy(dtype="<U8")
            oclose = pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype="float64")
            oamount = pd.to_numeric(sub["amount"], errors="coerce").to_numpy(dtype="float64")
            ohigh = (pd.to_numeric(sub["high"], errors="coerce").to_numpy(dtype="float64")
                     if "high" in sub.columns else oclose.copy())
            if oclose.size < 2 or np.all(np.isnan(oclose)):
                continue

            # 全局位置映射（只保留确实在目标轴上的日期）
            gi = np.searchsorted(dates_arr, odate)
            keep = (gi < n) & (dates_arr[np.clip(gi, 0, n - 1)] == odate)
            if not keep.any():
                continue
            gi = gi[keep]
            oclose = oclose[keep]
            oamount = oamount[keep]
            ohigh = ohigh[keep]
            opos = opos[keep]

            with np.errstate(divide="ignore", invalid="ignore"):
                pct = np.full(oclose.size, np.nan)
                pct[1:] = oclose[1:] / oclose[:-1] - 1.0

            up_mask = pct > 0
            down_mask = pct < 0
            flat_mask = pct == 0
            amt = np.where(np.isnan(oamount), 0.0, oamount)

            adv[gi] += up_mask
            dec[gi] += down_mask
            flat[gi] += flat_mask
            up_amt[gi] += np.where(up_mask, amt, 0.0)
            down_amt[gi] += np.where(down_mask, amt, 0.0)
            tot_amt[gi] += amt
            ok = ~np.isnan(pct)
            ret_sum[gi] += np.where(ok, np.nan_to_num(pct), 0.0)
            ret_cnt[gi] += ok
            valid_cnt[gi] += ~np.isnan(oclose)

            # HighLow：需要复权因子已知（本地缓存）；未知的股票当日退出该因子统计
            factors = (xdxr_by_code or {}).get(code)
            if factors is None:
                xdxr_missing_cnt[gi] += 1
            else:
                hl_close = _qfq_close(odate, oclose, factors) if factors else oclose
                hi, lo = _new_high_low(hl_close, config.HIGH_LOW_LOOKBACK)
                new_high[gi] += hi
                new_low[gi] += lo
                hl_cnt[gi] += 1

            # ── 二期：涨跌停（Limit）与短线情绪（ShortTerm）─────────────────
            # 口径：真实涨停价 = 前收盘 × (1 ± 涨跌幅) 按分取整（domain/limit_price），
            # 与策略里的“宽松容差”口径**不是一回事**：统计要的是真涨停家数（§5.2.4）。
            pct_lim = get_limit_pct(code, (name_by_code or {}).get(code) or "")
            if pct_lim > 0:
                prev_close = np.concatenate(([np.nan], oclose[:-1]))
                up_px = _limit_px(prev_close, pct_lim)
                dn_px = _limit_px(prev_close, -pct_lim)
                # 无涨跌幅限制期（上市初期）退出统计，并计数上报（meta.new_listing_excluded）
                in_scope = opos >= (config.NEW_LISTING_MIN_BARS - 1)
                if not in_scope.all():
                    new_listing[gi[~in_scope]] += 1
                usable = in_scope & ~np.isnan(prev_close) & ~np.isnan(oclose)
                sealed = usable & (oclose >= up_px - _LIMIT_EPS)      # 收盘封板
                dropped = usable & (oclose <= dn_px + _LIMIT_EPS)     # 收盘跌停
                touched = usable & (ohigh >= up_px - _LIMIT_EPS)      # 盘中触板（日线近似）
                limit_up[gi] += sealed
                limit_down[gi] += dropped
                touch_up[gi] += touched

                # 连板数：连续封板计数（cumsum 减去“最近一次非封板”处的 cumsum）
                cum = np.cumsum(sealed)
                board = cum - np.maximum.accumulate(np.where(sealed, 0, cum))
                board_prev = np.concatenate(([0], board[:-1]))        # 昨日连板数（错位，防前视）
                ret_pct = pct * 100.0
                safe_ret = np.where(np.isnan(ret_pct), 0.0, ret_pct)
                was_lu = board_prev >= 1                              # 昨日涨停
                lu_prev_ret[gi] += np.where(was_lu, safe_ret, 0.0)     # 昨日涨停股今日涨跌幅之和
                lu_prev_cnt[gi] += was_lu
                first_board[gi] += (board_prev == 1)                  # 昨日首板（分母）
                first_to_second[gi] += ((board == 2) & (board_prev == 1))   # 首板→二板（分子）
                was_high = board_prev >= 3                            # 昨日高位板（≥3 连板）
                high_ret[gi] += np.where(was_high, safe_ret, 0.0)
                high_cnt[gi] += was_high
                np.maximum.at(max_board, gi, board)                   # 当日最高连板数

        if progress_cb is not None:
            progress_cb(total, total)
        return self._assemble(dates, dict(
            adv=adv, dec=dec, flat=flat, up_amt=up_amt, down_amt=down_amt,
            tot_amt=tot_amt, ret_sum=ret_sum, ret_cnt=ret_cnt,
            new_high=new_high, new_low=new_low, hl_cnt=hl_cnt,
            valid_cnt=valid_cnt, xdxr_missing_cnt=xdxr_missing_cnt,
            # 二期
            limit_up=limit_up, limit_down=limit_down, touch_up=touch_up,
            new_listing=new_listing,
            lu_prev_ret=lu_prev_ret, lu_prev_cnt=lu_prev_cnt,
            first_board=first_board, first_to_second=first_to_second,
            high_ret=high_ret, high_cnt=high_cnt, max_board=max_board,
        ), index_close, index_extra)

    # ── 汇总：累加器 → 逐日因子原始量 ────────────────────────────────────
    def _assemble(self, dates, acc, index_close, index_extra=None):
        n = len(dates)
        idx = pd.Index([str(d) for d in dates])
        series = lambda arr: pd.Series(arr, index=idx, dtype="float64")

        adv, dec, flat = series(acc["adv"]), series(acc["dec"]), series(acc["flat"])
        up_amt, down_amt = series(acc["up_amt"]), series(acc["down_amt"])
        tot_amt = series(acc["tot_amt"])
        ret_cnt = series(acc["ret_cnt"])
        new_high, new_low = series(acc["new_high"]), series(acc["new_low"])
        hl_cnt = series(acc["hl_cnt"])
        valid_cnt = series(acc["valid_cnt"])
        xdxr_missing = series(acc["xdxr_missing_cnt"])

        # 1) Breadth：当日涨跌家数（平盘不计入分子分母，但单独记录）
        #    有效涨跌家数为 0（当日无有效价）→ NaN，不能退化成 0 分
        breadth = (adv - dec) / (adv + dec + 1.0)
        breadth[(adv + dec) < 1] = np.nan

        # 2) Momentum：全市场逐日等权涨跌幅累乘（不复权，决策 D2）
        market_ret = series(acc["ret_sum"]) / ret_cnt.where(ret_cnt > 0)
        log_ret = np.log1p(market_ret.clip(lower=-0.999))
        cum = log_ret.cumsum()          # NaN 位置保持 NaN，不参与累计
        momentum = {}
        for days, _w in config.MOMENTUM_WINDOWS:
            m = np.expm1(cum - cum.shift(days))
            m[ret_cnt < 1] = np.nan
            momentum[days] = m

        # 3) HighLow：只在复权因子已知的股票里统计
        high_low = (new_high - new_low) / (new_high + new_low + 1.0)
        high_low[hl_cnt < 1] = np.nan

        # 4) Activity：全市场成交额 / 20 日均值
        ma20_amt = tot_amt.rolling(20, min_periods=20).mean()
        activity = tot_amt / ma20_amt.where(ma20_amt > 0)

        # 5) VolumeBreadth：上涨股票成交额占比
        #    两侧成交额都为 0 = 当日成交额缺失 → NaN（不要算成「0 分」）
        volume_breadth = up_amt / (up_amt + down_amt + 1.0)
        volume_breadth[(up_amt + down_amt) <= 0] = np.nan

        # 6) Volatility：指数 20 日年化波动率（越低越贪婪，合成时取反）
        vol20 = self._volatility(dates, index_close)
        # 指数当日涨跌幅（背离判定用，属于环境量而非因子）
        index_pct = self._index_pct(dates, index_close)

        # 7) Limit（二期）：真实涨停价口径的涨跌停统计
        lu_cnt, ld_cnt = series(acc["limit_up"]), series(acc["limit_down"])
        tu_cnt = series(acc["touch_up"])
        limit_balance = (lu_cnt - ld_cnt) / (lu_cnt + ld_cnt + 1.0)
        limit_balance[(lu_cnt + ld_cnt) < 1] = np.nan      # 当日无涨跌停样本 → 缺失，不填 0
        seal_rate = lu_cnt / tu_cnt.where(tu_cnt > 0)      # 封板率 = 收盘封板 / 盘中触板
        break_rate = 1.0 - seal_rate                       # 日线口径的炸板率（互补量，见 config）

        # 8) ShortTerm（二期）：与总分分离的短线情绪原始量（子项分位在 engine 里算）
        lu_prev_cnt_s = series(acc["lu_prev_cnt"])
        fb_den_s = series(acc["first_board"])
        hl_prev_cnt_s = series(acc["high_cnt"])
        st_lu_prev_ret = series(acc["lu_prev_ret"]) / lu_prev_cnt_s.where(lu_prev_cnt_s > 0)
        st_first_ratio = series(acc["first_to_second"]) / fb_den_s.where(fb_den_s > 0)
        st_high_ret = series(acc["high_ret"]) / hl_prev_cnt_s.where(hl_prev_cnt_s > 0)
        st_max_board = series(acc["max_board"])
        st_max_board[valid_cnt < 1] = np.nan               # 无有效股票的日子不报“最高 0 板”
        new_listing_excluded = series(acc["new_listing"])

        # 9) RiskAppetite（三期）：小盘 − 大盘 的 N 日收益差（小数口径，与 momentum 一致）
        #    正常取值约 ±0.05；> 0 = 小盘相对占优 = 风险偏好上升，故**不取反**。
        #    任一指数缺失 → 减法传播 NaN → 当日该因子缺（见 config.SMALL_CAP_INDEX 注释）。
        extra = index_extra or {}
        small_ret = self._ret_window(dates, extra.get(config.SMALL_CAP_INDEX),
                                     config.RISK_APPETITE_WINDOW)
        large_ret = self._ret_window(dates, extra.get(config.LARGE_CAP_INDEX),
                                     config.RISK_APPETITE_WINDOW)
        risk_appetite = small_ret - large_ret

        out = {}
        for i, day in enumerate([str(d) for d in dates]):
            m5 = momentum[5].iloc[i]
            m20 = momentum[20].iloc[i]
            m60 = momentum[60].iloc[i]
            mom = np.nan
            if not (np.isnan(m5) or np.isnan(m20) or np.isnan(m60)):
                mom = 0.25 * m5 + 0.50 * m20 + 0.25 * m60
            raw = {
                "breadth": _f(breadth.iloc[i]),
                "momentum": _f(mom),
                "momentum_m5": _f(m5),
                "momentum_m20": _f(m20),
                "momentum_m60": _f(m60),
                "high_low": _f(high_low.iloc[i]),
                "new_high": _f(new_high.iloc[i]),
                "new_low": _f(new_low.iloc[i]),
                "activity": _f(activity.iloc[i]),
                "total_amount": _f(tot_amt.iloc[i]),
                "ma20_amount": _f(ma20_amt.iloc[i]),
                "volume_breadth": _f(volume_breadth.iloc[i]),
                "up_amount": _f(up_amt.iloc[i]),
                "down_amount": _f(down_amt.iloc[i]),
                "vol20": _f(vol20.iloc[i]),
                "index_pct": _f(index_pct.iloc[i]),
                # 二期：涨跌停（真实涨停价口径，domain/limit_price.py）
                "limit_up_cnt": _f(lu_cnt.iloc[i]),
                "limit_down_cnt": _f(ld_cnt.iloc[i]),
                "touch_up_cnt": _f(tu_cnt.iloc[i]),
                "limit_balance": _f(limit_balance.iloc[i]),
                "seal_rate": _f(seal_rate.iloc[i]),
                "break_rate": _f(break_rate.iloc[i]),
                # 二期：短线情绪原始量（子项分位在 engine 里算，见 §5.2.6）
                "st_lu_prev_ret": _f(st_lu_prev_ret.iloc[i]),
                "st_lu_prev_cnt": _f(lu_prev_cnt_s.iloc[i]),
                "st_first_board_ratio": _f(st_first_ratio.iloc[i]),
                "st_high_level_ret": _f(st_high_ret.iloc[i]),
                "st_max_board": _f(st_max_board.iloc[i]),
                # 三期：小盘/大盘风险偏好（指数由一键维护补全的 sh000852 / sh000300）
                # 键名里的 20 = config.RISK_APPETITE_WINDOW，改窗口时一并改这里
                "small_ret20": _f(small_ret.iloc[i]),
                "large_ret20": _f(large_ret.iloc[i]),
                "risk_appetite": _f(risk_appetite.iloc[i]),
            }
            out[day] = {
                "date": day,
                "raw": raw,
                "meta": {
                    "active_count": int(valid_cnt.iloc[i]),
                    "xdxr_missing": int(xdxr_missing.iloc[i]),
                    "high_low_pool": int(hl_cnt.iloc[i]),
                    "adv": int(adv.iloc[i]),
                    "dec": int(dec.iloc[i]),
                    "flat": int(flat.iloc[i]),
                    "hl_pool_ratio": _f(hl_cnt.iloc[i] / valid_cnt.iloc[i]
                                        if valid_cnt.iloc[i] > 0 else np.nan),
                    # 二期：涨跌停口径标注（次新股被排除数、“只有日线”这一近似）
                    "new_listing_excluded": int(new_listing_excluded.iloc[i]),
                    "limit_approx": True,
                },
            }
        return out

    def _ret_window(self, dates, close, window):
        """指数 N 日收益率（小数口径，与 momentum 一致）；缺失返回 NaN。

        与 _index_pct / _volatility 的差别：先在「指数自身日期轴 ∪ 目标轴」上重排再 shift，
        这样目标轴开头 N 天也能用上区间之前的历史（指数序列通常比目标轴更长）。
        """
        idx = pd.Index([str(d) for d in dates])
        if close is None or len(close) == 0:
            return pd.Series(np.nan, index=idx, dtype="float64")
        s = pd.to_numeric(pd.Series(close), errors="coerce").astype("float64")
        s.index = [str(x) for x in s.index]
        merged = s.index.union(idx)
        s = s.reindex(merged).sort_index()
        with np.errstate(divide="ignore", invalid="ignore"):
            r = s / s.shift(int(window)) - 1.0
        return r.reindex(idx)

    def _index_pct(self, dates, index_close):
        """指数当日涨跌幅（%）。缺失返回 NaN。"""
        idx = pd.Index([str(d) for d in dates])
        if index_close is None or len(index_close) == 0:
            return pd.Series(np.nan, index=idx, dtype="float64")
        ic = pd.to_numeric(pd.Series(index_close), errors="coerce").astype("float64")
        ic = ic.reindex(idx)
        with np.errstate(divide="ignore", invalid="ignore"):
            return (ic / ic.shift(1) - 1.0) * 100.0

    def _volatility(self, dates, index_close):
        idx = pd.Index([str(d) for d in dates])
        if index_close is None or len(index_close) == 0:
            return pd.Series(np.nan, index=idx, dtype="float64")
        ic = pd.to_numeric(pd.Series(index_close), errors="coerce").astype("float64")
        ic = ic.reindex(idx)
        with np.errstate(divide="ignore", invalid="ignore"):
            log_ret = np.log(ic / ic.shift(1))
        std = log_ret.rolling(config.VOL_LOOKBACK, min_periods=config.VOL_LOOKBACK).std(ddof=1)
        return std * np.sqrt(config.ANNUALIZE_DAYS)


def _f(value):
    """float 化并保留 NaN（不把缺失变成 0）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) else v