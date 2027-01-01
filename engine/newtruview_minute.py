# -*- coding: utf-8 -*-
"""临时 NewTruView 历史 1 分钟补数（2021-11-23 起）。

按自然年倒序（2026→2025→…）并发取数，尽快拿到最近年份；写入现有 .lc1，只补缺失 timestamp。
Token 只在 worker 内存（不写日志/设置）。限速全局 108 次/分钟（卡额度 120）。
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

from PyQt5.QtCore import QThread, pyqtSignal

from data.minute_store import (MINUTE_STRUCT, encode_minute_ts, minute_path,
                               read_minute_file, write_minute_file)
from engine.downloader import _is_a_share

BASE_URL = "http://newtruview.cn:8800/v1"
_LIMIT = 300000
_RATE_REQ_PER_SEC = 1.8       # 卡额度 120 次/分钟
_PAGE_TIMEOUT = 90
_CONCURRENCY = 4


class _Cancelled(Exception):
    pass


def local_stock_queue(data_dir):
    """同 MinuteDownloader._local_stock_queue：从本地日线得到 (code, mkt)。"""
    queue = []
    for mkt in ("sh", "sz"):
        lday = os.path.join(data_dir, "vipdoc", mkt, "lday")
        if not os.path.isdir(lday):
            continue
        for fname in sorted(os.listdir(lday)):
            if not fname.endswith(".day"):
                continue
            code = fname[2:8] if fname[:2] in ("sh", "sz") else fname[:6]
            if not _is_a_share(code):
                continue
            if (mkt == "sh" and code.startswith(("000", "999"))) or \
                    (mkt == "sz" and code.startswith(("399", "899"))):
                continue
            queue.append((code, mkt))
    return queue


def _to_ts_code(code, mkt):
    return f"{code}.{'SH' if str(mkt).lower() == 'sh' else 'SZ'}"


def _reverse_year_ranges(start_date, end_date):
    """按自然年倒序切分：2026 → 2025 → ...（每段 <= 366 天）。"""
    s = datetime.strptime(str(start_date), "%Y%m%d")
    cur = datetime.strptime(str(end_date), "%Y%m%d")
    while cur >= s:
        ys = max(s, datetime(cur.year, 1, 1))
        yield ys.strftime("%Y%m%d"), cur.strftime("%Y%m%d")
        cur = ys - timedelta(days=1)


def _reverse_quarter_ranges(start_date, end_date):
    """按自然季倒序切分（2026Q2→2026Q1→2025Q4…）。

    单请求只取约 3 个月（约 1.4 万行/股），比整年请求快且不易上游超时；
    先补最近季度，符合试用卡 2 小时“先 26 再 25…”的优先级。
    """
    s = datetime.strptime(str(start_date), "%Y%m%d")
    cur = datetime.strptime(str(end_date), "%Y%m%d")
    while cur >= s:
        qm = ((cur.month - 1) // 3) * 3 + 1
        qs = next((x for x in (datetime(cur.year, qm, 1),
                               datetime(cur.year - 1, 12, 1)) if x <= cur), None)
        if qs is None:
            qs = datetime(cur.year, max(qm - 3, 1), 1)
        a = max(qs, s)
        yield a.strftime("%Y%m%d"), cur.strftime("%Y%m%d")
        cur = a - timedelta(days=1)


class NewTruViewMinuteWorker(QThread):
    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int)
    sig_finished = pyqtSignal(dict)

    def __init__(self, token, data_dir, start_date, end_date, stocks=None,
                 parent=None):
        super().__init__(parent)
        self._token = str(token or "").strip()
        self._data_dir = str(data_dir)
        self._start = str(start_date or "")
        self._end = str(end_date or "")
        self._stocks = list(stocks) if stocks is not None else None
        self._stop = threading.Event()
        self._thread_local = threading.local()
        self._rate_lock = threading.Lock()
        self._next_slot = 0.0

    def abort(self):
        self._stop.set()

    def _log(self, msg):
        self.sig_log.emit("[Tushare临时] " + str(msg))

    def _safe_err(self, e):
        s = str(e)
        if self._token:
            s = s.replace(self._token, "***")
        return s

    def _throttle(self):
        with self._rate_lock:
            now = time.monotonic()
            start = max(now, self._next_slot)
            self._next_slot = start + 1.0 / _RATE_REQ_PER_SEC
            wait = start - now
        if wait > 0 and self._stop.wait(wait):
            raise _Cancelled()
        if self._stop.is_set():
            raise _Cancelled()

    def _session(self):
        s = getattr(self._thread_local, "session", None)
        if s is None:
            import requests
            s = requests.Session()
            self._thread_local.session = s
        return s

    def _fetch(self, ts_code, start_date, end_date):
        self._throttle()
        params = {"token": self._token, "ts_code": ts_code,
                  "start_date": start_date, "end_date": end_date,
                  "limit": _LIMIT}
        r = self._session().get(BASE_URL + "/market/minute", params=params,
                                timeout=_PAGE_TIMEOUT)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        if j.get("code") != 0:
            raise RuntimeError(f"接口错误 {j.get('code')}: {j.get('msg')}")
        d = j.get("data") or {}
        return list(d.get("fields") or []), list(d.get("items") or [])

    def _process(self, code, mkt, start_date, end_date):
        """单只 × 单年：读现有 -> 取数 -> 只补缺 -> 写回。"""
        ts_code = _to_ts_code(code, mkt)
        existing = read_minute_file(minute_path(self._data_dir, code, 1))
        fields, items = self._fetch(ts_code, start_date, end_date)
        out = {"code": code, "added": 0, "skipped": 0, "no_data": 0,
               "error": None, "cancelled": False}
        if not items:
            out["no_data"] = 1
            return out
        fi = {name: k for k, name in enumerate(fields)}
        need = ("trade_date", "time", "open", "high", "low", "close",
                "volume", "amount")
        if any(k not in fi for k in need):
            raise RuntimeError("返回列不完整: %s" % fields)
        added_this = 0
        for row in items:
            ts_date = str(row[fi["trade_date"]])
            tm = str(row[fi["time"]])[:5]
            try:
                dt = datetime.strptime(ts_date + " " + tm, "%Y%m%d %H:%M")
            except Exception:
                continue
            ts = encode_minute_ts(dt)
            if ts in existing:
                out["skipped"] += 1
                continue
            try:
                rec = MINUTE_STRUCT.pack(
                    ts, float(row[fi["open"]]), float(row[fi["high"]]),
                    float(row[fi["low"]]), float(row[fi["close"]]),
                    float(row[fi["amount"]] or 0),
                    int(round(float(row[fi["volume"]] or 0) / 100.0)), 0)
            except Exception:
                continue
            existing[ts] = rec
            added_this += 1
        if added_this:
            write_minute_file(minute_path(self._data_dir, code, 1), existing)
        out["added"] = added_this
        return out

    def _task(self, code, mkt, s, e):
        try:
            return self._process(code, mkt, s, e)
        except _Cancelled:
            return {"code": code, "added": 0, "skipped": 0, "no_data": 0,
                    "error": None, "cancelled": True}
        except Exception as e:
            return {"code": code, "added": 0, "skipped": 0, "no_data": 0,
                    "error": self._safe_err(e), "cancelled": False}

    def run(self):
        result = {"stocks": 0, "requests": 0, "added": 0, "skipped": 0,
                  "no_data": 0, "failed": 0, "error": None, "cancelled": False}
        try:
            if not self._token:
                raise ValueError("没有填写 NewTruView 卡号/Token")
            try:
                import requests  # noqa: F401
            except Exception as e:
                raise RuntimeError("缺少 requests，无法调用 NewTruView") from e
            if self._stocks is None:
                self._stocks = local_stock_queue(self._data_dir)
            if not self._stocks:
                raise RuntimeError("本地没有可补的股票日线文件")
            chunks = list(_reverse_quarter_ranges(self._start, self._end))
            if not chunks:
                raise RuntimeError("日期范围无效")
            total = len(self._stocks)
            result["stocks"] = total
            steps_total = total * len(chunks)
            self._log("开始倒序补 1 分钟：%d 只 × %d 段（%s）；并发 %d、限速 %.1f 次/秒；接口最早 2021-11-23"
                      % (total, len(chunks),
                         " → ".join("%s~%s" % (a, b) for a, b in chunks),
                         _CONCURRENCY, _RATE_REQ_PER_SEC))
            self.sig_progress.emit(0, steps_total)
            steps = 0
            for ci, (s, e) in enumerate(chunks, 1):
                if self._stop.is_set():
                    result["cancelled"] = True
                    break
                self._log("第 %d/%d 段 %s ~ %s（倒序）" % (ci, len(chunks), s, e))
                pool = ThreadPoolExecutor(max_workers=_CONCURRENCY)
                futs = {pool.submit(self._task, code, mkt, s, e): (code, mkt)
                        for code, mkt in self._stocks}
                try:
                    for fut in as_completed(futs):
                        r = fut.result()
                        steps += 1
                        if r.get("cancelled"):
                            result["cancelled"] = True
                        elif r.get("error"):
                            result["failed"] += 1
                            result["requests"] += 1
                            self._log("%s 失败: %s" % (r["code"], r["error"]))
                            # 权限/额度/过期类错误不再扫剩余股票
                            if any(k in r["error"] for k in ("权限", "token", "Token",
                                                              "过期", "额度", "频繁")):
                                result["error"] = r["error"]
                                self._stop.set()
                        else:
                            result["requests"] += 1
                            result["added"] += r["added"]
                            result["skipped"] += r["skipped"]
                            result["no_data"] += r["no_data"]
                        if steps % 25 == 0 or steps == steps_total:
                            self._log("进度 %d/%d，新增 %d，跳过已有 %d，无数据页 %d，失败 %d"
                                      % (steps, steps_total, result["added"],
                                         result["skipped"], result["no_data"],
                                         result["failed"]))
                        self.sig_progress.emit(steps, steps_total)
                        if self._stop.is_set():
                            for f in futs:
                                f.cancel()
                            break
                finally:
                    pool.shutdown(wait=True)
                if result["error"] or self._stop.is_set():
                    break
            self._log("结束：处理 %d 只 × %d 段，新增 %d 条，跳过已有 %d，无数据页 %d，失败 %d%s"
                      % (total, len(chunks), result["added"], result["skipped"],
                         result["no_data"], result["failed"],
                         "（已取消）" if result["cancelled"] else ""))
        except Exception as e:
            result["error"] = self._safe_err(e)
            self._log("失败: " + result["error"])
        finally:
            self.sig_finished.emit(result)
