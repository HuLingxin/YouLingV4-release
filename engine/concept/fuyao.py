# -*- coding: utf-8 -*-
"""同花顺官方数据源（Fuyao）客户端 ——【特殊备注：可回滚·概念追踪】。

接口清单（Base ``https://fuyao.aicubes.cn``，鉴权头 ``X-api-key``）：

- ``GET /api/meta/tickers/list?asset_type=a-share-index``        指数代码表（板块宇宙，分页）
- ``GET /api/a-share-index/constituents/ths-stock-list?thscode=``  单个板块的成分股
- ``GET /api/a-share-index/prices/snapshot?thscodes=a,b``       板块指数实时行情
- ``GET /api/a-share/prices/snapshot?thscodes=``（或 limit/offset） A 股行情快照
- ``GET /api/a-share-index/prices/historical?thscode=&interval=1d&start=&end=``  板块历史日线

响应信封：``code=0`` 成功，业务数据在 ``data.item``；``2001`` 未认证、``2003`` 无权、
``4001`` 频率超限；HTTP 429 同样是限流。

三条实测约束直接写进了参数默认值（详见 docs/plan-concept-tracker.md）：
1. ``thscodes`` 单次约 500 只可行、800 只会被网关以 URI 过长拒掉 → 分批；
2. 指数历史 K 线**只接受单个 thscode**，传逗号无效 → 逐个取；
3. 官方不限累计调用次数，但会按实时负载限流 → 退避重试，且不做并发轰炸。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Sequence, Tuple

try:  # 允许模块被单独 import（测试注入 opener 时不依赖网络层）
    from domain import net_egress
except Exception:  # pragma: no cover - 极端环境（缺 domain 包）下仍可构造客户端
    net_egress = None

from . import config as ccfg


class FuyaoError(RuntimeError):
    """官方接口的网络/业务异常基类。"""


class FuyaoAuthError(FuyaoError):
    """``code=2001/2003``：Key 缺失、无效或无权访问该能力。"""


class FuyaoRateLimitError(FuyaoError):
    """HTTP 429 或 ``code=4001``：触发限流，退避后重试。"""


def mask_key(key) -> str:
    """日志/异常里的 Key 打码：只留前 6 位。"""
    s = str(key or "").strip()
    if not s:
        return ""
    return (s[:6] + "***") if len(s) > 6 else "***"


def _key_setting_rows(settings) -> List[dict]:
    """读设置页签「数据源」的表格内容：``[{"name":..., "key":...}]``。

    读不到（没有设置、QSettings 不可用、JSON 坏了）一律返回空表，由调用方降级。
    """
    if settings is None:
        try:
            from engine.app_settings import qsettings
            settings = qsettings()
        except Exception:
            return []
    try:
        raw = settings.value(ccfg.FUYAO_KEY_SETTING, "") or ""
    except Exception:
        return []
    if not raw:
        return []
    try:
        rows = json.loads(raw)
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict)]


def resolve_api_key(settings=None, env=None) -> str:
    """解析官方 API Key：环境变量优先，其次设置里名称含 fuyao/同花顺 的那一行。

    刻意**只认名字**：设置表里可能躺着别的服务的密钥，名字对不上就不能往
    同花顺那边发。解析不到返回空串，调用方据此走「只跑本地」路径。
    """
    env = os.environ if env is None else env
    key = str(env.get(ccfg.FUYAO_KEY_ENV, "") or "").strip()
    if key:
        return key
    for row in _key_setting_rows(settings):
        name = str(row.get("name", "") or "").strip().lower()
        val = str(row.get("key", "") or row.get("token", "") or "").strip()
        if val and any(hint.lower() in name for hint in ccfg.FUYAO_KEY_NAME_HINTS):
            return val
    return ""


def chunked(seq: Sequence, size: int) -> List[list]:
    """按 size 切片（size <= 0 时不切）。"""
    items = list(seq or ())
    if size <= 0:
        return [items] if items else []
    return [items[i:i + size] for i in range(0, len(items), size)]


class FuyaoClient:
    """官方客户端。``opener`` / ``sleep`` 可注入，测试无需联网也不用真等待。"""

    def __init__(self, api_key: str = "", base_url: str = ccfg.FUYAO_BASE_URL,
                 timeout: float = ccfg.REQUEST_TIMEOUT_S,
                 opener: Optional[Callable] = None,
                 sleep: Optional[Callable[[float], None]] = None,
                 retries: int = ccfg.RETRIES,
                 backoff: float = ccfg.BACKOFF_BASE_S,
                 logger: Optional[Callable[[str], None]] = None):
        self.api_key = str(api_key or "").strip()
        self.base_url = str(base_url or ccfg.FUYAO_BASE_URL).rstrip("/")
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.backoff = max(0.0, float(backoff))
        self._opener = opener
        self._sleep = sleep or time.sleep
        self._log = logger
        # 最近一次响应的信封 timestamp（毫秒）——服务端**返回时刻**，不是行情快照时刻：
        # 收盘后它照样等于当前时刻而值是收盘值。界面拿它显示「采集 14:32:05」（比本机
        # 时钟可信）；判「是不是实时」只能看数值有没有变（界面显示「变动 N/M」）。
        self.last_ts_ms = None

    # ── 请求底座 ────────────────────────────────────────────────────────────
    def _open(self, req):
        if self._opener is not None:
            return self._opener(req, timeout=self.timeout, kind="read")
        if net_egress is None:  # pragma: no cover - 见模块头说明
            return urllib.request.urlopen(req, timeout=self.timeout)
        return net_egress.open_request(req, timeout=self.timeout,
                                       kind=net_egress.KIND_READ)

    def _get(self, path: str, params: Optional[dict] = None,
             retries: Optional[int] = None) -> dict:
        """发一次 GET，解析响应信封，返回 ``data``（失败抛 Fuyao* 异常）。

        限流（HTTP 429 / code=4001）与瞬时网络错误按指数退避重试 ``retries`` 次
        （None = 用构造时的 ``self.retries``）；鉴权类错误（2001/2003）**不重试**——
        重试也不会变好。当日快照类传 ``SNAPSHOT_RETRIES``：少等，失败就快速交给兜底。
        """
        if not self.api_key:
            raise FuyaoAuthError("未配置同花顺 API Key（环境变量 %s 或设置里的「数据源」）"
                                 % ccfg.FUYAO_KEY_ENV)
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        tries = self.retries if retries is None else max(0, int(retries))
        last_exc: Optional[Exception] = None
        for attempt in range(tries + 1):
            try:
                req = urllib.request.Request(url, headers={"X-api-key": self.api_key})
                with self._open(req) as resp:
                    body = resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    last_exc = FuyaoRateLimitError("触发限流（HTTP 429）")
                else:
                    raise FuyaoError("HTTP %s：%s" % (e.code, path)) from e
            except Exception as e:
                last_exc = FuyaoError("网络异常：%s" % e)
            else:
                try:
                    payload = json.loads(body)
                except ValueError:
                    payload = None
                if not isinstance(payload, dict):
                    # 合法 JSON 但不是信封对象（[]、"text"、网关的裸数组）同样按失败处理
                    last_exc = FuyaoError("响应信封不是对象（前 120 字）：%s" % body[:120])
                else:
                    code = payload.get("code")
                    if code == 0:
                        data = payload.get("data") or {}
                        try:
                            ts = int(data.get("timestamp") or 0)
                        except (TypeError, ValueError):
                            ts = 0
                        if ts > 0:
                            self.last_ts_ms = ts
                        return data
                    msg = str(payload.get("message") or "")
                    if code in (2001, 2003):
                        raise FuyaoAuthError("接口 code=%s（Key %s 无效或无权）：%s"
                                             % (code, mask_key(self.api_key), msg))
                    if code == 4001:
                        last_exc = FuyaoRateLimitError("触发限流（code=4001）：%s" % msg)
                    else:
                        raise FuyaoError("接口 code=%s：%s" % (code, msg))
            if attempt < tries:
                wait = self.backoff * (2 ** attempt)
                if self._log and wait:
                    self._log("[概念追踪] %s 失败（%s），%.1fs 后重试 %d/%d"
                              % (path, last_exc, wait, attempt + 1, tries))
                if wait:
                    self._sleep(wait)
        raise last_exc if last_exc is not None else FuyaoError("请求失败：%s" % path)

    @staticmethod
    def _items(data: dict) -> List[dict]:
        items = (data or {}).get("item")
        return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []

    # ── 业务接口 ────────────────────────────────────────────────────────────
    def list_index_tickers(self, limit: Optional[int] = None) -> List[Tuple[str, str]]:
        """指数/板块代码表（分页取尽）→ ``[(thscode, name)]``。

        用代码表而不是 catalog 的四个 tag，是因为 tag 口径会漏板块（见 config 里的说明）。
        分页中途失败会直接抛出——调用方宁可整份不采纳，也不能拿半份宇宙删板块。
        """
        step = int(limit or ccfg.UNIVERSE_PAGE)
        out: List[Tuple[str, str]] = []
        offset = 0
        while True:
            data = self._get("/api/meta/tickers/list",
                             {"asset_type": ccfg.INDEX_ASSET_TYPE,
                              "limit": step, "offset": offset})
            page = self._items(data)
            for it in page:
                code = str(it.get("thscode") or "").strip().upper()
                name = str(it.get("name") or "").strip()
                if code and name:
                    out.append((code, name))
            if len(page) < step:
                return out
            offset += step

    def constituents(self, thscode: str) -> List[str]:
        """单个板块的成分股 thscode 列表（官方接口不接受逗号，只能逐个板块取）。"""
        data = self._get("/api/a-share-index/constituents/ths-stock-list",
                         {"thscode": str(thscode or "").strip().upper()})
        out = []
        for it in self._items(data):
            code = str(it.get("thscode") or it.get("ticker") or "").strip().upper()
            if code:
                out.append(code)
        return out

    def index_snapshot(self, thscodes: Sequence[str]) -> Dict[str, dict]:
        """板块指数实时行情（自动分批）→ ``{thscode: row}``。

        row 里关键字段 ``price_change_ratio_pct`` 就是官方口径的当日涨跌幅。
        """
        out: Dict[str, dict] = {}
        for part in chunked([str(c).strip().upper() for c in (thscodes or ()) if str(c).strip()],
                            ccfg.SNAPSHOT_BATCH):
            data = self._get("/api/a-share-index/prices/snapshot",
                             {"thscodes": ",".join(part)},
                             retries=ccfg.SNAPSHOT_RETRIES)
            for it in self._items(data):
                code = str(it.get("thscode") or "").strip().upper()
                if code:
                    out[code] = it
        return out

    def stock_snapshot(self, thscodes: Optional[Sequence[str]] = None,
                       limit: Optional[int] = None, offset: Optional[int] = None) -> List[dict]:
        """A 股行情快照。给 thscodes 时按入参批量取（自动分批）；省略则分页遍历全市场。"""
        if thscodes:
            out: List[dict] = []
            for part in chunked([str(c).strip().upper() for c in thscodes if str(c).strip()],
                                ccfg.SNAPSHOT_BATCH):
                data = self._get("/api/a-share/prices/snapshot",
                                 {"thscodes": ",".join(part)},
                                 retries=ccfg.SNAPSHOT_RETRIES)
                out.extend(self._items(data))
            return out
        params: Dict[str, object] = {}
        if limit is not None:
            params["limit"] = int(limit)
        if offset is not None:
            params["offset"] = int(offset)
        return self._items(self._get("/api/a-share/prices/snapshot", params,
                                     retries=ccfg.SNAPSHOT_RETRIES))

    def index_history(self, thscode: str, start_ms: int, end_ms: int,
                      interval: str = "1d") -> List[dict]:
        """板块历史日线（单只、区间模式）。"""
        data = self._get("/api/a-share-index/prices/historical",
                         {"thscode": str(thscode or "").strip().upper(),
                          "interval": interval, "start": int(start_ms), "end": int(end_ms)})
        return self._items(data)


def create_client(settings=None, env=None, opener=None, sleep=None,
                  logger: Optional[Callable[[str], None]] = None) -> Optional[FuyaoClient]:
    """按「环境变量 → 设置的数据源表」建客户端；没有 Key 返回 None（调用方走本地）。"""
    key = resolve_api_key(settings=settings, env=env)
    if not key:
        return None
    return FuyaoClient(api_key=key, opener=opener, sleep=sleep, logger=logger)