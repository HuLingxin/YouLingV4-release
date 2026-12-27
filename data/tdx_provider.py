# -*- coding: utf-8 -*-
import json
import os, struct, sys, time
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
from pathlib import Path
from .provider import DataProvider
from .name_fetch import clean_stock_name, name_map_complete


class TdxProvider(DataProvider):

    _CACHE_TTL = 30.0  # 秒：get_latest_date/get_stock_list 结果缓存时长

    _DEFAULT_PREFIXES = ("60", "00", "30", "68")  # 沪 / 深 / 创业板 / 科创板

    def __init__(self, tdx_path: str):
        self.tdx_path = Path(tdx_path)
        self._tdx_path = str(tdx_path or "")
        self._name_map = None
        self._adjuster = None  # lazy init
        self._latest_date = None
        self._latest_date_ts = 0.0
        self._stock_list = None
        self._stock_list_ts = 0.0
        self._stock_universe = None
        self._stock_universe_ts = 0.0

    def get_kline(self, code: str, max_bars: int = 800, adjust: str = "none"):
        fpath = self._resolve_fpath(code)
        if not fpath or not os.path.exists(fpath):
            return None
        try:
            with open(fpath, "rb") as f:
                f.seek(0, 2)
                sz = f.tell()
                # max_bars <= 0（或 None）表示读全量：K 线「显示全部」时用
                rs = sz if (max_bars is None or max_bars <= 0) else min(sz, 32 * max_bars)
                f.seek(sz - rs)
                buf = f.read(rs)
            n = len(buf) // 32
            if n > 0:
                dt = np.dtype([("date", "<u4"), ("open", "<u4"), ("high", "<u4"),
                               ("low", "<u4"), ("close", "<u4"), ("amount", "<f4"),
                               ("vol", "<u4"), ("res", "<u4")])
                arr = np.frombuffer(buf[:n * 32], dtype=dt)
                df = pd.DataFrame({
                    "date": arr["date"].astype(str),
                    "open": arr["open"] / 100.0,
                    "high": arr["high"] / 100.0,
                    "low": arr["low"] / 100.0,
                    "close": arr["close"] / 100.0,
                    "amount": arr["amount"].astype(float),
                    "vol": arr["vol"].astype(float),
                })
            else:
                df = None
            if df is not None and adjust != "none":
                if self._adjuster is None:
                    from data.adjuster import Adjuster
                    self._adjuster = Adjuster(str(self.tdx_path))
                df = self._adjuster.adjust(code, df, mode=adjust)
            return df
        except Exception as e:
            print(f"[TdxProvider] read error {code}: {e}", file=sys.stderr)
            return None

    def factor_download_failures(self) -> int:
        return self._adjuster.failed_downloads if self._adjuster is not None else 0

    def get_index_kline(self, code: str, max_bars: int = 800):
        """获取指数日线（如上证指数 000001，深证成指 399001）。

        指数代码不带市场前缀，市场规则：000/999 → sh，399/899 → sz。
        返回 DataFrame: [date, open, high, low, close, amount, vol]。
        """
        mkt = "sh" if code.startswith(("000", "999")) else "sz"
        fpath = self.tdx_path / "vipdoc" / mkt / "lday" / f"{mkt}{code}.day"
        if not os.path.exists(str(fpath)):
            return None
        try:
            with open(str(fpath), "rb") as f:
                f.seek(0, 2)
                sz = f.tell()
                rs = min(sz, 32 * max_bars)
                f.seek(sz - rs)
                buf = f.read(rs)
            data = []
            for i in range(0, len(buf) - 31, 32):
                v = struct.unpack("IIIIIfII", buf[i: i + 32])
                data.append(dict(
                    date=str(v[0]),
                    open=v[1]/100.0,
                    high=v[2]/100.0,
                    low=v[3]/100.0,
                    close=v[4]/100.0,
                    amount=float(v[5]),
                    vol=float(v[6]),
                ))
            return pd.DataFrame(data) if data else None
        except Exception as e:
            print(f"[TdxProvider] index read error {code}: {e}", file=sys.stderr)
            return None

    def _is_index_code(self, mkt: str, code: str) -> bool:
        """判断是否为指数代码（sh000001 上证指数 / sz399001 深证成指等）。"""
        if mkt == "sh":
            return code.startswith(("000", "999"))
        return code.startswith(("399", "899"))

    def get_stock_list(self, prefixes=None):
        if prefixes is None:
            prefixes = list(self._DEFAULT_PREFIXES)
        # 缓存「全市场」列表，每次调用再按 prefixes 过滤：
        # 否则改选股范围后 TTL 内仍会复用上一套前缀的旧列表（未勾选的市场被扫到）。
        if (self._stock_universe is None
                or time.time() - self._stock_universe_ts >= self._CACHE_TTL):
            universe = []
            for mkt in ["sh", "sz"]:
                lday = self.tdx_path / "vipdoc" / mkt / "lday"
                if not lday.exists():
                    continue
                with os.scandir(str(lday)) as entries:
                    for entry in entries:
                        if not entry.name.endswith(".day"):
                            continue
                        code = entry.name[2:8]
                        if self._is_index_code(mkt, code):
                            continue
                        universe.append((code, entry.path))
            self._stock_universe = universe
            self._stock_universe_ts = time.time()
        all_files = [(code, path) for code, path in self._stock_universe
                     if any(code.startswith(p) for p in prefixes)]
        self._stock_list = all_files
        self._stock_list_ts = time.time()
        return all_files

    def get_stock_name_map(self):
        if self._name_map and len(self._name_map) >= 500:
            return self._name_map
        self._name_map = {}
        cache_csv = self.tdx_path / "stock_info_cache.csv"
        if cache_csv.exists():
            try:
                df_c = pd.read_csv(str(cache_csv), dtype={"code": str})
                self._name_map = {str(k): clean_stock_name(v)
                                  for k, v in df_c.set_index("code")["name"].to_dict().items()}
            except Exception as e:
                import traceback; print(f"[TDX] Stock name cache: {e}"); traceback.print_exc()
        if len(self._name_map) < 500:
            for mkt in ["sh", "sz"]:
                tnf = self.tdx_path / "T0002" / "hq_cache" / f"{mkt}m.tnf"
                if not tnf.exists():
                    continue
                try:
                    with open(str(tnf), "rb") as f:
                        f.seek(50)
                        while True:
                            buf = f.read(314)
                            if len(buf) < 314:
                                break
                            cd = buf[0:6].decode("gbk", errors="ignore").strip("\x00")
                            nm = buf[23:41].decode("gbk", errors="ignore").strip("\x00")
                            if len(cd) == 6 and cd.isdigit():
                                self._name_map[cd] = clean_stock_name(nm)
                except Exception:
                    continue
        return self._name_map

    # ── 股票名称缓存（ST/摘帽判定依据）─────────────────────────────────────
    @property
    def name_cache_path(self):
        """本地名称缓存 csv 路径（联网引擎刷新后写回此处，TDX 也可直接复用）。"""
        return self.tdx_path / "stock_info_cache.csv"

    def save_stock_name_map(self, name_map: dict) -> int:
        """把最新 代码→名称 写回本地缓存（原子写），并清除内存缓存。

        除 code/name 外额外记录 date（本地数据最新交易日），
        用于后续判断名称表是否滞后（避免靠文件 mtime 受时区/周末干扰）。
        """
        if not name_map:
            return 0
        rows = sorted((str(k).strip(), clean_stock_name(name_map[k])) for k in name_map)
        stamp = str(self.get_latest_date() or "")
        if len(stamp) != 8:
            from datetime import datetime as _dt
            stamp = _dt.now().strftime("%Y%m%d")
        df = pd.DataFrame([r + (stamp,) for r in rows], columns=["code", "name", "date"])
        from .atomic_io import atomic_write_bytes
        atomic_write_bytes(str(self.name_cache_path), df.to_csv(index=False).encode("utf-8"))
        self._name_map = None  # 强制下次按新文件读
        return len(rows)

    def name_source_status(self) -> dict:
        """本地名称源概况：最新来源、时间、内容日期、条数。"""
        cands = [("cache", self.name_cache_path)]
        for mkt in ("sh", "sz"):
            cands.append(("tnf_" + mkt, self.tdx_path / "T0002" / "hq_cache" / (mkt + "m.tnf")))
        best = None  # (label, mtime, path)
        for label, path in cands:
            try:
                if path.exists():
                    mt = os.stat(str(path)).st_mtime
                    if best is None or mt > best[1]:
                        best = (label, mt, path)
            except Exception:
                continue
        if best is None:
            return {"source": None, "path": "", "mtime": None,
                    "content_date": "", "count": 0}
        content_date = ""
        if best[0] == "cache":
            try:
                header = None
                with open(str(best[2]), "r", encoding="utf-8-sig") as fh:
                    header = fh.readline()
                cols = [c.strip() for c in header.split(",")] if header else []
                if "date" in cols:
                    with open(str(best[2]), "r", encoding="utf-8-sig") as fh:
                        fh.readline()
                        first = fh.readline()
                    if first:
                        content_date = first.rstrip("\r\n").split(",")[-1].strip()
            except Exception:
                content_date = ""
        if not content_date and best[1]:
            from datetime import datetime as _dt
            try:
                content_date = _dt.fromtimestamp(best[1]).strftime("%Y%m%d")
            except Exception:
                pass
        name_map = self.get_stock_name_map()
        return {"source": best[0], "path": str(best[2]), "mtime": best[1],
                "content_date": content_date, "count": len(name_map),
                "complete": name_map_complete(name_map)}

    def _name_target_date(self) -> str:
        """名称表应覆盖到的最新日期（交易日历口径）。

        以“今天/最近一个交易日”为基准，又不小于本地数据最新日期：
        便于上市后第一次扫描即反映当日新增/摘去 ST，
        同时周末、长假不会被误判为滞后。
        """
        latest = ""
        try:
            latest = str(self.get_latest_date() or "")
        except Exception:
            latest = ""
        expected = ""
        try:
            from domain.calendar import is_trade_day, previous_trade_day
            from datetime import datetime as _dt
            now = _dt.now()
            if is_trade_day(now):
                expected = now.strftime("%Y%m%d")
            else:
                expected = previous_trade_day(now).strftime("%Y%m%d")
        except Exception:
            expected = ""
        if expected and latest:
            return max(expected, latest)
        return expected or latest

    def name_source_stale(self, target_date: str = "") -> bool:
        """名称表是否滞后/不完整（滞后或整块市场缺失→ST/摘帽判定可能不准）。"""
        st = self.name_source_status()
        if st["source"] is None or st["count"] < 500:
            return True  # 无名称源或名称不全
        if not st.get("complete", True):
            return True  # 缺整块市场（如沪市/创业板为空）→ 需重新联网补全
        target = target_date or self._name_target_date()
        if len(target) != 8:
            return False
        content = st.get("content_date") or ""
        if not content:
            return False  # 旧缓存无日期信息，不打扰
        return content < target

    def invalidate_caches(self):
        """下载写盘后主动清掉日期/列表/名称缓存，避免读到旧数据。"""
        self._latest_date = None
        self._latest_date_ts = 0.0
        self._stock_list = None
        self._stock_list_ts = 0.0
        self._stock_universe = None
        self._stock_universe_ts = 0.0
        self._name_map = None

    def get_latest_date(self):
        """本地数据最新交易日（全市场 70% 抽样口径）。

        这里要打开上万个 .day 文件取尾行（本机 SSD 冷读约 1.4 秒、页缓存热了约
        0.4 秒，机械盘 + 杀软实时扫描的机器上是几十秒级），因此：结果带 TTL
        缓存，并且同一实例内的并发调用只允许扫一遍（双检锁）——状态栏、
        成交排行、调度器会同时来问，没有锁的话它们会各扫一遍全盘，磁盘直接
        被打满。
        """
        if self._latest_date is not None and time.time() - self._latest_date_ts < self._CACHE_TTL:
            return self._latest_date
        with self._latest_lock():
            if (self._latest_date is not None
                    and time.time() - self._latest_date_ts < self._CACHE_TTL):
                return self._latest_date
            return self._scan_latest_date()

    def _latest_lock(self):
        lock = getattr(self, "_latest_date_lock_obj", None)
        if lock is None:
            import threading
            lock = threading.Lock()
            self._latest_date_lock_obj = lock
        return lock

    def _scan_latest_date(self):
        from collections import Counter
        cnt = Counter()
        for mkt in ["sh", "sz"]:
            lday = self.tdx_path / "vipdoc" / mkt / "lday"
            if not lday.exists():
                continue
            with os.scandir(str(lday)) as entries:
                files = [e.path for e in entries if e.name.endswith(".day")]
            for fpath in files:
                try:
                    with open(fpath, "rb") as f:
                        f.seek(0, 2)
                        sz = f.tell()
                        if sz < 32:
                            continue
                        f.seek(sz - 32)
                        buf = f.read(32)
                    v = struct.unpack("IIIIIfII", buf)
                    ds = str(v[0])
                    if len(ds) == 8 and ds.isdigit():
                        cnt[ds] += 1
                except Exception:
                    continue
        # Return the date that >= 70% stocks have (conservative, avoids partial data)
        total = sum(cnt.values())
        for ds in sorted(cnt.keys(), reverse=True):
            if cnt[ds] >= total * 0.7:
                self._latest_date = ds
                self._latest_date_ts = time.time()
                return ds
        # Fallback: return max date
        result = max(cnt.keys()) if cnt else ""
        self._latest_date = result
        self._latest_date_ts = time.time()
        return result

    def has_date(self, date_str: str, sample: int = 50) -> tuple:
        """校验本地数据是否已覆盖目标交易日。

        抽样 sample 只 .day 文件, 统计其尾部日期 >= 目标日的比例。
        用于扫描前判断"当日/历史日数据是否完整下载", 避免静默漏票。
        Returns: (ok, checked, reached)
        """
        want = date_str.replace("-", "")[:8]
        checked = 0
        reached = 0
        for mkt in ["sh", "sz"]:
            if checked >= sample:
                break
            lday = self.tdx_path / "vipdoc" / mkt / "lday"
            if not lday.exists():
                continue
            try:
                with os.scandir(str(lday)) as entries:
                    for entry in entries:
                        if checked >= sample:
                            break
                        if not entry.name.endswith(".day"):
                            continue
                        if self._is_index_code(mkt, entry.name[2:8]):
                            continue
                        try:
                            with open(entry.path, "rb") as f:
                                f.seek(0, 2)
                                sz = f.tell()
                                if sz < 32:
                                    checked += 1
                                    continue
                                f.seek(sz - 32)
                                buf = f.read(32)
                            v = struct.unpack("IIIIIfII", buf)
                            ds = str(v[0])
                            checked += 1
                            if len(ds) == 8 and ds >= want:
                                reached += 1
                        except Exception:
                            checked += 1
            except Exception:
                continue
        if checked == 0:
            return False, 0, 0
        ok = reached >= max(1, int(checked * 0.8))
        return ok, checked, reached

    def _resolve_fpath(self, code: str):
        mkt = "sh" if code.startswith("6") else "sz"
        fpath = self.tdx_path / "vipdoc" / mkt / "lday" / f"{mkt}{code}.day"
        return str(fpath) if fpath.exists() else None

    # ── 按代码子集逐只校验（推送"最小集合"就绪判定） ──

    # 与 engine/downloader.py 的停牌豁免保持一致：只读、不写盘
    _SUSPENSION_FILE = "suspension_skip.json"
    _SUSPENSION_RETRY_S = 3 * 86400

    def _day_path(self, code: str) -> str:
        """按 get_kline 相同的市场规则推导 .day 路径（不判断文件是否存在）。"""
        mkt = "sh" if code.startswith("6") else "sz"
        return str(self.tdx_path / "vipdoc" / mkt / "lday" / f"{mkt}{code}.day")

    def _read_tail_dates(self, fpath: str, count: int) -> list:
        """读取 .day 文件尾部 count 条记录的日期（升序）。"""
        try:
            size = os.path.getsize(fpath)
        except OSError:
            return []
        n = min(int(count), size // 32)
        if n < 1:
            return []
        dates = []
        try:
            with open(fpath, "rb") as f:
                f.seek(-n * 32, os.SEEK_END)
                for _ in range(n):
                    buf = f.read(32)
                    if len(buf) < 32:
                        break
                    ds = str(struct.unpack("IIIIIfII", buf)[0])
                    if len(ds) == 8 and ds.isdigit():
                        dates.append(ds)
        except Exception:
            return []
        return dates

    @staticmethod
    def _trade_gap_days(dates: list) -> set:
        """相邻记录之间缺失的"交易日"集合。

        这里按交易日历判定（节假日不算缺口），而不是简单的"工作日"判定——
        后者会把国庆/春节等长假误报成断档。
        """
        from domain.calendar import is_trade_day
        missing = set()
        for i in range(len(dates) - 1):
            try:
                d1 = datetime.strptime(dates[i], "%Y%m%d")
                d2 = datetime.strptime(dates[i + 1], "%Y%m%d")
            except ValueError:
                continue
            if (d2 - d1).days <= 1:
                continue
            cur = d1 + timedelta(days=1)
            while cur < d2:
                if is_trade_day(cur):
                    missing.add(cur.strftime("%Y%m%d"))
                cur += timedelta(days=1)
        return missing

    def _suspension_exempt(self, code: str) -> set:
        """该股仍在停牌豁免冷却期内的缺口日期（缺失/损坏一律返回空集）。"""
        path = os.path.join(str(self.tdx_path), self._SUSPENSION_FILE)
        if not os.path.exists(path):
            return set()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return set()
        code_susp = data.get(code) if isinstance(data, dict) else None
        if not isinstance(code_susp, dict):
            return set()
        cutoff = time.time() - self._SUSPENSION_RETRY_S
        return {str(d) for d, ts in code_susp.items()
                if isinstance(ts, (int, float)) and ts >= cutoff}

    def cover_codes(self, codes, target_date: str, gap_lookback: int = 15,
                    with_factors: bool = True) -> dict:
        """逐只校验指定股票子集的本地日线是否覆盖目标交易日。

        与 get_latest_date() 的"全市场 70% 抽样阈值"不同：本方法只看传入代码，
        每只都必须就绪，缺一只即计入未就绪。盘中"推送所需最小集合"必须用本方法
        判定——若沿用全市场阈值，半数股票补齐就可能被误判为已就绪。

        就绪 = 有 .day 文件 且 尾部日期 >= target_date 且 近期无缺失交易日
               且（with_factors 时）复权因子缓存存在。
        停牌豁免：suspension_skip.json 冷却期内的缺口不计为断档。

        Args:
            codes: 股票代码列表（自动去重、保序）
            target_date: 目标交易日 YYYYMMDD；盘中基准为上一交易日
            gap_lookback: 断档检查回溯的尾部记录条数
            with_factors: 是否把复权因子缓存计入就绪条件

        Returns:
            dict:
              ok            是否全部就绪（= 无 not_ready 且无 factor_missing）
              target        规范化后的目标交易日
              total/covered/coverage   只数、数据就绪只数、coverage=covered/total
              no_file       无 .day 文件的代码
              missing       尾部日期未达目标日的代码
              gap           存在真实断档（非停牌豁免）的代码
              gap_detail    {code: [缺失交易日, ...]}
              factor_missing 复权因子缓存缺失的代码
              not_ready     以上三类待补齐代码的并集（保序，供调用方直接使用）
              covered_codes 数据完全就绪的代码
        """
        want = str(target_date or "").replace("-", "")[:8]
        uniq, seen = [], set()
        for c in (codes or []):
            cd = str(c or "").strip()
            if cd and cd not in seen:
                seen.add(cd)
                uniq.append(cd)

        no_file, missing, gap, covered_codes = [], [], [], []
        gap_detail, factor_missing = {}, []
        factor_dir = os.path.join(str(self.tdx_path), "xdxr")
        for code in uniq:
            fpath = self._day_path(code)
            if not os.path.exists(fpath):
                no_file.append(code)
                continue
            dates = self._read_tail_dates(fpath, gap_lookback)
            if not dates or (want and dates[-1] < want):
                missing.append(code)
                continue
            real_gaps = sorted(self._trade_gap_days(dates) - self._suspension_exempt(code))
            if real_gaps:
                gap.append(code)
                gap_detail[code] = real_gaps
            else:
                covered_codes.append(code)
            if with_factors and not os.path.exists(
                    os.path.join(factor_dir, f"{code}.json")):
                factor_missing.append(code)

        total = len(uniq)
        covered = len(covered_codes)
        not_ready_set = set(no_file) | set(missing) | set(gap)
        ok = bool(total) and not not_ready_set and not factor_missing
        return {
            "ok": ok,
            "target": want,
            "total": total,
            "covered": covered,
            "coverage": (covered / total) if total else 0.0,
            "no_file": no_file,
            "missing": missing,
            "gap": gap,
            "gap_detail": gap_detail,
            "factor_missing": factor_missing,
            "not_ready": [c for c in uniq if c in not_ready_set],
            "covered_codes": covered_codes,
        }
