# -*- coding: utf-8 -*-
"""四大指数盘中报价与「上涨/下跌家数」（公开数据，无 Key）。

用途：左栏总览的三大（现四大）指数行——点位、涨跌幅、上涨/下跌家数。
口径来自东方财富公开行情接口（只读、无需登录）：

    上证指数  → 沪市全部股票
    深证成指  → 深市全部股票
    创业板指  → 创业板（300/301）
    沪深300   → 沪深300 成分股

设计约束（改前请读）：
* **只读、失败即静默**：任何异常都返回 None，调用方回落到本地 .day 收盘价，
  绝不因为联网失败影响程序其它功能；
* 本模块只在后台线程调用（网络 IO 最长 timeout 秒），不能在 UI 线程直接调；
* 不做任何写盘，纯内存返回。
"""
import json
import os
import urllib.request

# (secid, 显示名, 本地兜底用的 (代码, 市场)) —— 本地兜底见 main_window._read_index_closes
INDEX_SECIDS = (
    ("1.000001", "上证指数", ("000001", "sh")),
    ("0.399001", "深证成指", ("399001", "sz")),
    ("0.399006", "创业板指", ("399006", "sz")),
    ("1.000300", "沪深300", ("000300", "sh")),
)

_URL = ("https://push2.eastmoney.com/api/qt/ulist.np/get"
        "?fields=f2,f3,f12,f14,f104,f105,f106&secids=")
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
# 同一后端的多域名：某个域名被墙/偶发断连时换一个再试，全部失败才回落本地
_HOSTS = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get",
    "https://push2delay.eastmoney.com/api/qt/ulist.np/get",
    "https://82.push2.eastmoney.com/api/qt/ulist.np/get",
)
_FIELDS = "?fields=f2,f3,f12,f14,f104,f105,f106&secids="


def _num(value, scale=1.0):
    """接口里 '-' 表示无值；转 float 失败返回 None。"""
    try:
        if value is None or value == "-" or value == "":
            return None
        return float(value) / float(scale)
    except (TypeError, ValueError):
        return None


def parse(payload):
    """把接口 JSON 解析成 [{code,name,price,pct,up,down,flat}]；结构不对返回 []。"""
    data = (payload or {}).get("data") or {}
    diff = data.get("diff") or []
    out = []
    for item in diff:
        if not isinstance(item, dict):
            continue
        out.append({
            "code": str(item.get("f12") or ""),
            "name": str(item.get("f14") or ""),
            "price": _num(item.get("f2"), 100),
            "pct": _num(item.get("f3"), 100),
            "up": _num(item.get("f104")),
            "down": _num(item.get("f105")),
            "flat": _num(item.get("f106")),
        })
    return out


def fetch(timeout=8.0):
    """取四大指数报价与家数；失败返回 None（调用方回落本地定稿）。

    :return: {"000001": {...}, "399001": {...}, ...} 或 None
    """
    secids = ",".join(s[0] for s in INDEX_SECIDS)
    for host in _HOSTS:
        req = urllib.request.Request(host + _FIELDS + secids,
                                     headers={"User-Agent": _UA})
        try:
            with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            continue
        rows = parse(payload)
        if rows:
            return {row["code"]: row for row in rows if row.get("code")}
    return None


# ── 本地日线兜底：不联网也能给出涨跌家数（盘中是上一交易日口径）────────────
_DAY_STRUCT = None


def _read_last_two_closes(path):
    """读 .day 最后两条记录 → (前收, 最新收)；文件异常返回 None。"""
    global _DAY_STRUCT
    import struct
    if _DAY_STRUCT is None:
        _DAY_STRUCT = struct.Struct("IIIIIfII")
    try:
        size = os.path.getsize(path)
        if size < 64 or size % 32:
            return None
        with open(path, "rb") as fh:
            fh.seek(size - 64)
            a = _DAY_STRUCT.unpack(fh.read(32))
            b = _DAY_STRUCT.unpack(fh.read(32))
    except OSError:
        return None
    return (a[4] / 100.0, b[4] / 100.0)


def local_breadth(tdx_path, deadline_s=25.0):
    """用本地日线统计各市场涨跌家数（离线兜底，盘后即当日定稿口径）。

    :return: {"sh": {"up":..,"down":..,"flat":..}, "sz": {...}, "cyb": {...}}
             目录不存在/全部读失败返回 {}
    """
    import glob
    import time
    if not tdx_path:
        return {}
    started = time.time()
    out = {"sh": {"up": 0, "down": 0, "flat": 0},
           "sz": {"up": 0, "down": 0, "flat": 0},
           "cyb": {"up": 0, "down": 0, "flat": 0}}
    seen = 0
    for market in ("sh", "sz"):
        pattern = os.path.join(str(tdx_path), "vipdoc", market, "lday", "*.day")
        for path in glob.iglob(pattern):
            name = os.path.basename(path)
            code = name[2:-4]
            # 只要 A 股：沪 60/68、深 00/30，排除指数(00/30 的指数是 000xxx/399xxx 特例)
            if market == "sh":
                if not code.startswith(("60", "68")):
                    continue
                bucket = "sh"
            else:
                if not code.startswith(("00", "30")):
                    continue
                bucket = "sz"
            pair = _read_last_two_closes(path)
            if not pair:
                continue
            prev, last = pair
            if prev <= 0 or last <= 0:
                continue
            seen += 1
            for target in ((bucket,) if bucket == "sh" else
                           (("sz", "cyb") if code.startswith("30") else ("sz",))):
                if last > prev:
                    out[target]["up"] += 1
                elif last < prev:
                    out[target]["down"] += 1
                else:
                    out[target]["flat"] += 1
            if time.time() - started > deadline_s:
                break
        if time.time() - started > deadline_s:
            break
    return out if seen else {}


def local_index_quotes(tdx_path):
    """本地指数 .day 兜底：{code: {price, pct}}（不带家数）。"""
    import glob
    out = {}
    if not tdx_path:
        return out
    for _secid, _name, (code, market) in INDEX_SECIDS:
        path = os.path.join(str(tdx_path), "vipdoc", market, "lday",
                            "%s%s.day" % (market, code))
        pair = _read_last_two_closes(path)
        if not pair:
            continue
        prev, last = pair
        out[code] = {"price": last,
                     "pct": ((last / prev - 1.0) * 100.0) if prev > 0 else None}
    return out


def breadth_from_quotes(quotes):
    """用实时行情（provider.get_realtime_quotes 的返回）统计各市场涨跌家数。

    :return: {"sh": {...}, "sz": {...}, "cyb": {...}}；无有效行返回 {}
    """
    out = {"sh": {"up": 0, "down": 0, "flat": 0},
           "sz": {"up": 0, "down": 0, "flat": 0},
           "cyb": {"up": 0, "down": 0, "flat": 0}}
    seen = 0
    for code, row in (quotes or {}).items():
        try:
            price = float((row or {}).get("price") or 0)
            prev = float((row or {}).get("prev_close") or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0 or prev <= 0:
            continue
        code = str(code)
        if code.startswith(("60", "68")):
            buckets = ("sh",)
        elif code.startswith("30"):
            buckets = ("sz", "cyb")
        elif code.startswith("00"):
            buckets = ("sz",)
        else:
            continue          # 指数/北交所等不参与
        seen += 1
        for bucket in buckets:
            if price > prev:
                out[bucket]["up"] += 1
            elif price < prev:
                out[bucket]["down"] += 1
            else:
                out[bucket]["flat"] += 1
    return out if seen else {}


# ── 新浪兜底：东财域名在部分网络不可达，新浪可用的节点拿沪深300 成分行情 ──────
_SINA_NODE = {"000300": "hs300"}          # 沪深300 成分（300 只）
_SINA_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
             "Market_Center.getHQNodeData?page=%d&num=%d&sort=symbol&asc=1"
             "&node=%s&symbol=&_s_r_a=page")
_SINA_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def sina_breadth(code, timeout=6.0, num=100, max_pages=4):
    """用新浪「成分股行情」节点统计某个指数的涨跌家数（如沪深300）。

    东财接口被墙时的兜底；返回 {"up","down","flat"}，失败返回 {}。
    """
    node = _SINA_NODE.get(str(code))
    if not node:
        return {}
    up = down = flat = 0
    seen = 0
    for page in range(1, max_pages + 1):
        req = urllib.request.Request(
            _SINA_URL % (page, num, node),
            headers={"User-Agent": _SINA_UA, "Referer": "https://finance.sina.com.cn"})
        try:
            with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
                rows = json.loads(resp.read().decode("gbk", "replace") or "[]")
        except Exception:
            break
        if not rows:
            break
        for row in rows:
            try:
                chg = float(row.get("pricechange"))
            except (TypeError, ValueError, AttributeError):
                continue
            seen += 1
            if chg > 0:
                up += 1
            elif chg < 0:
                down += 1
            else:
                flat += 1
        if len(rows) < num:
            break
    return {"up": up, "down": down, "flat": flat} if seen else {}


def display_order():
    """总览里指数行的显示顺序：[(显示名, 代码)]。"""
    return [(name, local[0]) for _secid, name, local in INDEX_SECIDS]


# 指数行 → 家数口径（沪深300 需要成分表，本地没有 → 不给家数）
_BREADTH_BUCKET = {"000001": "sh", "399001": "sz", "399006": "cyb"}


def collect(tdx_path="", timeout=6.0, with_local=True,
            live_quotes=None, allow_local_daily=True):
    """汇总四大指数：优先公开接口（含家数），失败回落本地日线（价格必得、家数仅市场口径）。

    live_quotes    盘中拿到的实时行情（provider.get_realtime_quotes 结果），
                   有则用它算家数（当日实时口径），优先级高于本地日线；
    allow_local_daily  盘中为 False：本地日线是**上一交易日**口径，
                   盘中拿不到实时数据时宁可留空，也不冒充当日。

    :return: {"000001": {"price","pct","up","down"}, ...}；全失败返回 {}
    """
    rows = fetch(timeout=timeout)
    out = {}
    if rows:
        for code, row in rows.items():
            out[code] = {"price": row.get("price"), "pct": row.get("pct"),
                         "up": row.get("up"), "down": row.get("down")}
    if not with_local:
        return out
    # 本地兜底：补齐缺失的价格；家数用本地日线统计（盘中＝上一交易日口径）
    local_q = local_index_quotes(tdx_path)
    need_breadth = any((out.get(code) or {}).get("up") is None
                       for code in _BREADTH_BUCKET)
    breadth = {}
    if need_breadth:
        breadth = breadth_from_quotes(live_quotes) if live_quotes else {}
        if not breadth and allow_local_daily:
            breadth = local_breadth(tdx_path)
    for _secid, _name, (code, _market) in INDEX_SECIDS:
        row = out.setdefault(code, {"price": None, "pct": None,
                                    "up": None, "down": None})
        if row.get("price") is None:
            loc = local_q.get(code) or {}
            row["price"] = loc.get("price")
            row["pct"] = loc.get("pct")
        if row.get("up") is None:
            bucket = _BREADTH_BUCKET.get(code)
            stat = (breadth or {}).get(bucket) if bucket else None
            if not stat and code in _SINA_NODE:
                # 沪深300 这类「要成分表」的指数：用新浪成分节点兜底（不依赖东财域名）
                stat = sina_breadth(code, timeout=timeout)
            if stat:
                row["up"], row["down"] = stat["up"], stat["down"]
    return {k: v for k, v in out.items() if v.get("price") is not None
            or v.get("up") is not None}
