# -*- coding: utf-8 -*-
"""
复权引擎 —— 前复权 / 后复权 / 不复权。

设计原则:
  1. 原始数据不动（.day 文件始终是不复权的）
  2. 复权是"读取时动态计算"，不写入磁盘
  3. 除权因子缓存在 market_data/xdxr/{code}.json，永久保存
  4. 因子每天自动刷新一次（每个股票只刷一次）

使用方式:
    from data.adjuster import Adjuster
    adj = Adjuster(data_dir)
    df_adj = adj.adjust(code, df, mode="qfq")  # 前复权
"""

import os
import json
import sys
import threading
import time
from typing import Optional

from deadline import call_with_deadline

import pandas as pd

from data.atomic_io import atomic_write_bytes

# ── 除权因子缓存目录 ──
_XDXR_DIRNAME = "xdxr"
# 缓存有效期（秒）—— 除权因子变化缓慢，按周刷新即可
_CACHE_TTL = 7 * 86400
# 联网下载因子的硬时限；超时即放弃，本股按不复权返回
_DOWNLOAD_TIMEOUT_S = 10.0
# 下载失败后的联网冷却，避免全市场扫描逐股重复等待网络超时
_DOWNLOAD_COOLDOWN_S = 300.0


class Adjuster:
    """复权引擎。

    mode:
      "none"  — 不复权，原样返回
      "qfq"   — 前复权（向前修正历史价格）
      "hfq"   — 后复权（向后修正当前价格）—— 预留
    """

    def __init__(self, data_dir: str):
        self._data_dir = data_dir
        self._cache_dir = os.path.join(data_dir, _XDXR_DIRNAME)
        os.makedirs(self._cache_dir, exist_ok=True)
        self._download_until = 0.0  # 因子下载失败的冷却截止时间
        self._failed_downloads = 0  # 因子下载失败/冷却、按不复权返回的股票数
        self._state_lock = threading.Lock()

    def __getstate__(self):
        # threading.Lock 不可 pickle，子进程重建
        state = self.__dict__.copy()
        state.pop("_state_lock", None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._state_lock = threading.Lock()

    # ── 公开接口 ──

    def adjust(self, code: str, df: pd.DataFrame, mode: str = "none") -> pd.DataFrame:
        """对 DataFrame 做复权。mode: none | qfq | hfq"""
        if mode == "none" or df is None or len(df) < 2:
            return df

        factors = self._load_factors(code)
        if not factors:
            return df  # 没有除权数据，原样返回

        if mode == "qfq":
            return self._apply_qfq(df, factors)
        elif mode == "hfq":
            return self._apply_hfq(df, factors)
        return df

    # ── 因子加载 ──

    def _load_factors(self, code: str) -> list:
        """加载除权因子。缓存过期则重新下载。"""
        cache_file = os.path.join(self._cache_dir, f"{code}.json")

        # 检查本地缓存
        if os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                ts = cached.get("_updated", 0)
                if time.time() - ts < _CACHE_TTL:
                    return cached.get("factors", [])
            except Exception as e:
                import traceback; print(f"[Adjuster] Factor cache: {e}"); traceback.print_exc()

        # 缓存过期或不存在 → 在线下载；失败进入冷却，避免逐股重复等待
        if self._download_until > time.time():
            with self._state_lock:
                self._failed_downloads += 1
            return []

        try:
            factors = call_with_deadline(
                self._download_factors, _DOWNLOAD_TIMEOUT_S, code, default=None)
        except Exception:
            factors = None
        if factors is None:
            # 网络/服务器失败 → 进入冷却，本轮按不复权
            with self._state_lock:
                self._download_until = time.time() + _DOWNLOAD_COOLDOWN_S
                self._failed_downloads += 1
            print(f"[Adjuster] {code} 因子下载失败，进入 {_DOWNLOAD_COOLDOWN_S:.0f}s 冷却，本轮按不复权", file=sys.stderr)
            return []

        # 成功（含无除权记录的空因子）→ 写缓存并清除冷却
        with self._state_lock:
            self._download_until = 0.0
        atomic_write_bytes(cache_file, json.dumps({
            "_updated": time.time(),
            "_code": code,
            "factors": factors,
        }, ensure_ascii=False, indent=2).encode("utf-8"))

        return factors

    def precache_factor(self, code: str, force: bool = False) -> bool:
        """预缓存单只股票的除权因子（含“无除权记录”的空缓存）。

        下载器批量预缓存时调用，与 _load_factors 的区别:
          - 服务器正常响应但无除权记录 → 写空缓存，后续运行直接跳过，不再重复请求
          - 只有真正的网络失败/超时才进入冷却
        force=True 时忽略 7 天新鲜度直接重新核对服务器（下载器检测到新疑似除权跳变时用）。
        返回 True 表示缓存已就绪（含空缓存）；False 表示网络失败或处于冷却期。
        """
        cache_file = os.path.join(self._cache_dir, f"{code}.json")
        if not force and os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if time.time() - cached.get("_updated", 0) < _CACHE_TTL:
                    return True
            except Exception:
                pass

        if self._download_until > time.time():
            with self._state_lock:
                self._failed_downloads += 1
            return False

        try:
            factors = call_with_deadline(
                self._download_factors, _DOWNLOAD_TIMEOUT_S, code, default=None)
        except Exception:
            factors = None
        if factors is None:
            # 连接/服务器失败 → 冷却，避免逐股重复等待网络超时
            with self._state_lock:
                self._download_until = time.time() + _DOWNLOAD_COOLDOWN_S
                self._failed_downloads += 1
            return False

        with self._state_lock:
            self._download_until = 0.0
        atomic_write_bytes(cache_file, json.dumps({
            "_updated": time.time(),
            "_code": code,
            "factors": factors,
        }, ensure_ascii=False, indent=2).encode("utf-8"))
        return True

    @property
    def failed_downloads(self) -> int:
        """因子下载失败/冷却、按不复权返回的股票累计数。"""
        with self._state_lock:
            return self._failed_downloads

    def _download_factors(self, code: str) -> Optional[list]:
        """从 pytdx 下载除权除息记录。

        返回:
          - 因子列表: 下载成功
          - []      : 服务器正常响应但无除权记录（成功，可缓存空因子）
          - None    : 连接失败/超时/服务器不可用（触发冷却）
        """
        try:
            from pytdx.hq import TdxHq_API
            api = TdxHq_API()
            # 确定市场
            market = 0 if code.startswith(("00", "30")) else 1

            # 使用服务器池（自动轮换 + 失败冷却）
            from engine.tdx_server_pool import get_pool
            pool = get_pool()
            empty_hits = 0
            attempts = 0
            for _ in range(3):  # 最多尝试 3 个不同 IP
                attempts += 1
                ip, port = pool.get_server()
                try:
                    if not api.connect(ip, port, time_out=5):
                        pool.mark_failed()
                        continue
                    raw = api.get_xdxr_info(market, code)
                    api.disconnect()
                    if not raw:
                        empty_hits += 1
                        continue

                    factors = []
                    for item in raw:
                        if item.get("category") != 1:
                            continue
                        factors.append({
                            "date": f"{item['year']:04d}{item['month']:02d}{item['day']:02d}",
                            "fenhong": item.get("fenhong") or 0.0,
                            "songgu": item.get("songzhuangu") or 0.0,
                            "peigu": item.get("peigu") or 0.0,
                            "peigujia": item.get("peigujia") or 0.0,
                        })
                    try:
                        from engine.tdx_server_pool import get_pool
                        get_pool().mark_success(ip, port, "pytdx")
                    except Exception:
                        pass
                    return sorted(factors, key=lambda x: x["date"])
                except Exception:
                    try:
                        api.disconnect()
                    except Exception:
                        pass
                    continue
            # 全部尝试都正常响应“无记录” → 视为无除权记录（成功）
            if empty_hits == attempts:
                return []
            return None
        except ImportError:
            return None
        except Exception:
            return None

    # ── 前复权算法 ──

    def _apply_qfq(self, df: pd.DataFrame, factors: list) -> pd.DataFrame:
        """前复权：修正历史价格，使当前价格连续。

        算法: 从最旧到最新逐条处理除权事件，累积复权因子。
              每个除权日之前的所有价格乘以累积因子。
        """
        df = df.copy()

        # 确保 date 列是字符串
        dates = df["date"].astype(str).values

        # 从最旧到最新处理
        for f in sorted(factors, key=lambda x: x["date"]):
            ex_date = f["date"]

            # 找到除权日前一天的收盘价（用于计算参考价）
            mask_before = dates < ex_date
            if not mask_before.any():
                continue
            pre_idx = mask_before.sum() - 1  # 除权前最后一天
            pre_close = df.iloc[pre_idx]["close"]
            if pre_close <= 0:
                continue

            # 复权因子计算
            # TDX 格式：fenhong 是每10股派发现金（元），songgu/peigu 是每10股送/配（股）
            dividend = f["fenhong"] / 10.0      # 每股现金红利
            bonus = f["songgu"] / 10.0           # 每股送股
            rights = f["peigu"] / 10.0           # 每股配股
            rights_price = f["peigujia"]          # 配股价（元/股）

            # 除权参考价 = (前收盘 - 现金红利 + 配股价 × 配股比例) / (1 + 送股 + 配股)
            ref_price = (pre_close - dividend + rights_price * rights) / (1 + bonus + rights)

            # 复权因子 = 除权参考价 / 前收盘
            if ref_price > 0 and pre_close > 0:
                adj_factor = ref_price / pre_close

                # 对除权日之前的所有 OHLC 乘以复权因子
                price_cols = ["open", "high", "low", "close"]
                for col in price_cols:
                    if col in df.columns:
                        df.loc[mask_before, col] *= adj_factor

        return df

    # ── 后复权算法（预留）──

    def _apply_hfq(self, df: pd.DataFrame, factors: list) -> pd.DataFrame:
        """后复权：修正当前价格，使历史价格不变。"""
        df = df.copy()
        dates = df["date"].astype(str).values

        # 累积因子，从最旧到最新
        cumulative = 1.0
        for f in sorted(factors, key=lambda x: x["date"]):
            ex_date = f["date"]
            mask_before = dates < ex_date
            if not mask_before.any():
                continue
            pre_idx = mask_before.sum() - 1
            pre_close = df.iloc[pre_idx]["close"]
            if pre_close <= 0:
                continue

            dividend = f["fenhong"] / 10.0
            bonus = f["songgu"] / 10.0
            rights = f["peigu"] / 10.0
            rights_price = f["peigujia"]
            ref_price = (pre_close - dividend + rights_price * rights) / (1 + bonus + rights)
            if ref_price > 0 and pre_close > 0:
                factor = pre_close / ref_price
                cumulative *= factor

                mask_after = dates >= ex_date
                price_cols = ["open", "high", "low", "close"]
                for col in price_cols:
                    if col in df.columns:
                        df.loc[mask_after, col] *= factor

        return df
