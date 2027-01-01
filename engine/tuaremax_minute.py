# -*- coding: utf-8 -*-
"""tuaremax.top（Tushare 兼容）历史 1 分钟补数。

只对本地已有 .lc1 补齐缺失 timestamp：按自然月倒序（2026-06 → 2026-05 → …），
并发请求，限速 300 次/分钟（Tushare stk_mins 官方说明 500 次/分钟，留余量）。
接口日期必须带时间: 'YYYY-MM-DD HH:MM:SS'（date-only 会返回 code0 空列表）。
Token 只在 worker 内存，不写日志/设置。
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

BASE_URL = "https://tuaremax.top/stk_mins"
_RATE_REQ_PER_SEC = 4.0
_CONCURRENCY = 8
_PAGE_TIMEOUT = 90
_LIMIT_ROWS = 8000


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


def _reverse_month_ranges(start_date, end_date):
    """按自然月倒序切分：2026-06 → 2026-05 → ...；每段 <= 一个月。"""
    s = datetime.strptime(str(start_date), "%Y%m%d")
    cur = datetime.strptime(str(end_date), "%Y%m%d")
    while cur >= s:
        ms = max(s, datetime(cur.year, cur.month, 1))
        a = ms.strftime("%Y-%m-%d") + " 09:00:00"
        e = cur.strftime("%Y-%m-%d") + " 15:30:00"
        yield a, e
        cur = ms - timedelta(days=1)


class TuaremaxMinuteWorker(QThread):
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
        self._rate_pause_until = 0.0
        self._rate = _RATE_REQ_PER_SEC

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
            start = max(now, self._next_slot, self._rate_pause_until)
            self._next_slot = start + 1.0 / max(0.5, self._rate)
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

    def _fetch(self, ts_code, start_dt, end_dt):
        body = {"api_name": "stk_mins", "token": self._token,
                "params": {"ts_code": ts_code, "freq": "1min",
                           "start_date": start_dt, "end_date": end_dt},
                "fields": ""}
        last_err = ""
        for attempt in range(8):
            self._throttle()
            r = self._session().post(BASE_URL, json=body, timeout=_PAGE_TIMEOUT)
            if r.status_code != 200:
                raise RuntimeError("HTTP %s: %s" % (r.status_code, r.text[:200]))
            j = r.json()
            code = j.get("code")
            msg = str(j.get("msg") or "")
            if code == 0:
                d = j.get("data") or {}
                if d.get("has_more"):
                    raise RuntimeError("月度返回 has_more=True，需缩小日期范围")
                return list(d.get("fields") or []), list(d.get("items") or [])
            if code == 40203 or "访问频率超限" in msg or "超过每分钟" in msg:
                last_err = "%s %s" % (code, msg)
                now = time.monotonic()
                with self._rate_lock:
                    # 只在本轮限流窗口首次触发时降速，避免 8 个线程叠加把速度打太狠
                    if self._rate_pause_until <= now:
                        self._rate = max(1.0, self._rate * 0.75)
                        self._rate_pause_until = now + 60.0
                self._log("访问频率超限，暂停 60 秒后自动降速继续（%.1f 次/秒）" % self._rate)
                if self._stop.wait(60):
                    raise _Cancelled()
                continue
            raise RuntimeError("接口错误 %s: %s" % (code, j.get("msg")))
        raise RuntimeError("访问频率超限（重试后仍失败）: " + last_err)

    def _process(self, code, mkt, start_dt, end_dt):
        ts_code = _to_ts_code(code, mkt)
        path = minute_path(self._data_dir, code, 1)
        existing = read_minute_file(path)
        fields, items = self._fetch(ts_code, start_dt, end_dt)
        out = {"code": code, "added": 0, "skipped": 0, "no_data": 0,
               "error": None, "cancelled": False}
        if not items:
            out["no_data"] = 1
            return out
        fi = {name: k for k, name in enumerate(fields)}
        need = ("trade_time", "open", "high", "low", "close", "vol", "amount")
        if any(k not in fi for k in need):
            raise RuntimeError("返回列不完整: %s" % fields)
        added_this = 0
        for row in items:
            tm = str(row[fi["trade_time"]])[:19]
            try:
                dt = datetime.strptime(tm, "%Y-%m-%d %H:%M:%S")
            except Exception:
                try:
                    dt = datetime.strptime(tm[:16], "%Y-%m-%d %H:%M")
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
                    int(round(float(row[fi["vol"]] or 0) / 100.0)), 0)
            except Exception:
                continue
            existing[ts] = rec
            added_this += 1
        if added_this:
            write_minute_file(path, existing)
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
                raise ValueError("没有填写访问凭证/Token")
            try:
                import requests  # noqa: F401
            except Exception as e:
                raise RuntimeError("缺少 requests，无法调用 tuaremax") from e
            if self._stocks is None:
                self._stocks = local_stock_queue(self._data_dir)
            if not self._stocks:
                raise RuntimeError("本地没有可补的股票日线文件")
            chunks = list(_reverse_month_ranges(self._start, self._end))
            if not chunks:
                raise RuntimeError("日期范围无效")
            total = len(self._stocks)
            result["stocks"] = total
            steps_total = total * len(chunks)
            self._log("开始倒序补 1 分钟：%d 只 × %d 月段（%s~%s → ...）；并发 %d、限速 %.1f 次/秒"
                      % (total, len(chunks), chunks[0][0][:10], chunks[0][1][:10],
                         _CONCURRENCY, _RATE_REQ_PER_SEC))
            self.sig_progress.emit(0, steps_total)
            steps = 0
            for ci, (s, e) in enumerate(chunks, 1):
                if self._stop.is_set():
                    result["cancelled"] = True
                    break
                self._log("第 %d/%d 段 %s ~ %s（倒序）" % (ci, len(chunks), s[:10], e[:10]))
                pool = ThreadPoolExecutor(max_workers=_CONCURRENCY)
                futs = {pool.submit(self._task, code, mkt, s, e): code
                        for code, mkt in self._stocks}
                try:
                    for fut in as_completed(futs):
                        r = fut.result()
                        steps += 1
                        if r.get("cancelled"):
                            result["cancelled"] = True
                        elif r.get("error"):
                            result["failed"] += 1
                            self._log("%s 失败: %s" % (r["code"], r["error"]))
                            if any(k in r["error"].lower() for k in
                                   ("权限", "token", "过期", "额度", "频繁", "40203")):
                                result["error"] = r["error"]
                                self._stop.set()
                        else:
                            result["requests"] += 1
                            result["added"] += r["added"]
                            result["skipped"] += r["skipped"]
                            result["no_data"] += r["no_data"]
                        if steps % 100 == 0 or steps == steps_total:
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
