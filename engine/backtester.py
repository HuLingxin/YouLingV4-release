
"""回测引擎 — 对历史日期区间批量运行 Scanner，统计策略表现。"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from .scanner import Scanner
from domain.strategy import Strategy
from domain.calendar import is_trade_day


@dataclass
class BacktestResult:
    """回测结果。"""
    strategy_name: str
    date_range: tuple          # (start, end)
    total_days: int            # 回测天数
    total_signals: int         # 总信号数
    daily_signals: list        # [(date_str, count), ...]
    signal_details: list = field(default_factory=list)
    verified: list = field(default_factory=list)   # 每信号后续验证记录
    summary: dict = field(default_factory=dict)    # 验证汇总统计


class Backtester:
    """回测引擎。

    使用方式:
        result = backtester.run(
            start="2026-06-01", end="2026-07-01",
            strategy=ShangyingV5()
        )
    """

    def __init__(self, scanner: Scanner):
        self.scanner = scanner

    def run(
        self,
        start: str,
        end: str,
        strategy: Strategy,
        prefixes: list = None,
        log_callback=None,
        progress_callback=None,
        verify: bool = True,
        fwd_days: int = 3,
        hit_threshold: float = 0.0,
        scoring_mode: str = "none",
    ) -> BacktestResult:
        """对日期区间内每个交易日执行选股。

        Args:
            start: 起始日期 YYYYMMDD
            end: 结束日期 YYYYMMDD
            strategy: 策略实例
            prefixes: 板块过滤

        Returns:
            BacktestResult 包含每天的信号数等统计。
        """
        sd = datetime.strptime(start, "%Y%m%d")
        ed = datetime.strptime(end, "%Y%m%d")

        daily_signals = []
        all_details = []
        total_signals = 0
        total_days = 0

        cur = sd
        while cur <= ed:
            if not is_trade_day(cur):
                cur += timedelta(days=1)
                continue

            date_str = cur.strftime("%Y%m%d")
            total_days += 1

            if log_callback:
                log_callback(f"[Backtester] 扫描 {date_str}...")

            signals = self.scanner.run(
                target_date=date_str,
                strategy=strategy,
                prefixes=prefixes,
                with_realtime=False,  # 回测不做实时确认
            )

            daily_signals.append((date_str, len(signals)))
            all_details.extend(signals)
            total_signals += len(signals)

            if log_callback:
                log_callback(f"  -> {len(signals)} 只")

            cur += timedelta(days=1)

        # ── 后续验证：正向命中 / 逆向失败 ──
        verified = []
        summary = {}
        if verify:
            provider = getattr(self.scanner, "provider", None)
            if provider is None:
                if log_callback:
                    log_callback("[Backtester] 无数据源，跳过后续验证")
            else:
                kline_cache = {}
                total_v = len(all_details)
                for i, sig in enumerate(all_details):
                    v = _verify_signal(provider, sig, fwd_days, hit_threshold, kline_cache)
                    if v is None:
                        v = {"fwd_return": None, "fwd_dd": None, "result": "no_data"}
                    v["code"] = sig.code
                    v["name"] = sig.name
                    v["date"] = sig.date
                    v["tag"] = sig.tag
                    v["score"] = sig.score
                    v["adjusted_score"] = _adjusted_score(sig.score, v["result"], scoring_mode)
                    verified.append(v)
                    sig.meta["verify"] = {"result": v["result"], "fwd_return": v["fwd_return"]}
                    if progress_callback:
                        progress_callback(i + 1, total_v, sig.code)
                summary = _build_summary(verified)
                if log_callback:
                    s = summary
                    log_callback(
                        f"[Backtester] 验证: 命中 {s['hits']} 失败 {s['misses']} "
                        f"无数据 {s['no_data']} 命中率 {s['hit_rate']} 平均前向 {s['avg_fwd_return']}%")
        return BacktestResult(
            strategy_name=strategy.name,
            date_range=(start, end),
            total_days=total_days,
            total_signals=total_signals,
            daily_signals=daily_signals,
            signal_details=all_details,
            verified=verified,
            summary=summary,
        )

def _verify_signal(provider, sig, fwd_days, hit_threshold, kline_cache=None):
    """计算信号选出后的前向表现。

    正向：后续 fwd_days 日最高价相对选日收盘涨幅 >= hit_threshold 记为 hit。
    数据不足或读取失败返回 None。
    """
    try:
        if kline_cache is not None and sig.code in kline_cache:
            df = kline_cache[sig.code]
        else:
            df = provider.get_kline(sig.code, 800, adjust="qfq")
            if kline_cache is not None:
                kline_cache[sig.code] = df
        if df is None or len(df) < fwd_days + 1:
            return None
        dates = df["date"].astype(str).str.replace("-", "").str[:8].values
        idx = None
        for j, d in enumerate(dates):
            if d == sig.date:
                idx = j
                break
        if idx is None or idx + fwd_days >= len(df):
            return None
        close0 = float(df.iloc[idx]["close"])
        if close0 <= 0:
            return None
        highs = [float(df.iloc[idx + k]["high"]) for k in range(1, fwd_days + 1)]
        lows = [float(df.iloc[idx + k]["low"]) for k in range(1, fwd_days + 1)]
        fwd_return = (max(highs) / close0 - 1) * 100
        fwd_dd = (min(lows) / close0 - 1) * 100
        result = "hit" if fwd_return >= hit_threshold else "miss"
        return {"fwd_return": round(fwd_return, 2), "fwd_dd": round(fwd_dd, 2), "result": result}
    except Exception:
        return None


def _adjusted_score(score, result, scoring_mode):
    """按正/逆向模式调整展示分，不改生产打分器权重。

    forward: 命中 +10；reverse: 失败 -10（不低于 0）；none: 原分。
    """
    if scoring_mode == "forward" and result == "hit":
        return min(100, score + 10)
    if scoring_mode == "reverse" and result == "miss":
        return max(0, score - 10)
    return score


def _build_summary(verified):
    """汇总验证结果：命中率、平均前向收益、按分数分档命中率。"""
    scored = [v for v in verified if v.get("fwd_return") is not None]
    hits = sum(1 for v in scored if v["result"] == "hit")
    misses = sum(1 for v in scored if v["result"] == "miss")
    no_data = len(verified) - len(scored)
    avg_fwd_return = round(sum(v["fwd_return"] for v in scored) / len(scored), 2) if scored else 0.0
    bands = {}
    for lo, hi, label in [(0, 60, "<60"), (60, 80, "60-80"), (80, 101, ">=80")]:
        group = [v for v in scored if lo <= v["score"] < hi]
        if group:
            band_hits = sum(1 for v in group if v["result"] == "hit")
            bands[label] = {"n": len(group), "hit_rate": round(band_hits / len(group), 3)}
    return {
        "total": len(verified),
        "hits": hits,
        "misses": misses,
        "no_data": no_data,
        "hit_rate": round(hits / len(scored), 3) if scored else None,
        "avg_fwd_return": avg_fwd_return,
        "score_bands": bands,
    }
