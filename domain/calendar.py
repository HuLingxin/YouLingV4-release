# -*- coding: utf-8 -*-
"""交易日历 —— 中国法定节假日判断与自动校准。

休市日数据来源（各层取**并集**，绝不做"官方减预估"）：
1. _HOLIDAYS      内置日期：交易所休市日固定表（2020~2027，见 domain/exchange_holidays.py）
                  + 2024/2025 官方 + add_holidays() 手动追加
2. _FILE_HOLIDAYS 运行时休市日表 market_data/holidays.csv（实测交叉验证会自动补）
3. _OFFICIAL      联网校准获取的官方日期（同一年份不再回落预估；多源并集，见下）
4. _ESTIMATED     内置预估日期（无官方、无休市日表的年份兜底）

历史 bug：曾用 "result -= _ESTIMATED[y]" 把官方与预估重合的真实休市日
（春节/元旦等）也减掉，导致审查把休市日当成"全市场缺失日"，当日封存永不成立。

校准口径（2026-09-21 修，B 方案）：
· **多源并集**：以前是「首个成功源即用」，某个源只给一半日期就会把其余来源的真实休市日
  丢掉（次日变成"全市场缺失日"）。现在所有源都拉、取并集，不一致时记日志。
· **完整性门禁**：锚点（元旦/春节/清明/劳动节/国庆）+ 条数下限；不完整不采用，继续用预估。
· **TTL 复核**：每年记录 7 天后允许重新拉取（未发布/不完整的年份每次都重试）；
  跨次取并集**只增不减**，被"少掉"的日期记进 kept_extra 并告警（官方修正需人工确认）。
· **失败分级**：「年份未发布」与「数据源不可用」分开记，日志里能看出来是哪一类。
"""
import json
import logging
import os
import sys
import threading
import urllib.request
import urllib.error
from datetime import datetime, timedelta

log = logging.getLogger("youling.calendar")

# 统一网络出口（读系统代理只是"读"：本模块从不修改用户的代理设置）。
# 走它而不是裸 urlopen 的原因：urllib 默认 opener 读系统代理，Clash 退出后残留的
# ProxyEnable=1 + 127.0.0.1:7890 会让休市日校准"连接被拒"（WinError 10061）。
try:
    from . import net_egress
except Exception:  # 直接以脚本方式导入 domain/calendar.py 时的兜底
    import net_egress


# ═══════════════════════════════════════════════════════════════
#  内置节假日（休市日期），格式 YYYYMMDD
#  2024/2025 为官方已确认；2026 为预估（见 _ESTIMATED）。
# ═══════════════════════════════════════════════════════════════

_HOLIDAYS: set = set()

# ---- 2024 年（官方）----
_HOLIDAYS.update({
    "20240101",  # 元旦
    "20240212", "20240213", "20240214", "20240215", "20240216",  # 春节
    "20240404", "20240405",  # 清明
    "20240501", "20240502", "20240503",  # 劳动节
    "20240610",  # 端午
    "20240916", "20240917",  # 中秋
    "20241001", "20241002", "20241003", "20241004", "20241007",  # 国庆
})

# ---- 2025 年（官方）----
_HOLIDAYS.update({
    "20250101",  # 元旦
    "20250128", "20250129", "20250130", "20250131", "20250203", "20250204",  # 春节
    "20250404",  # 清明
    "20250501", "20250502",  # 劳动节
    "20250602",  # 端午
    "20251001", "20251002", "20251003", "20251006", "20251007", "20251008",  # 国庆+中秋
})

# ---- 交易所休市日固定表（2020~2027，实测行情校验过）----
# market_data/holidays.csv 属运行时数据、不入版本库，这里固化一份，
# 保证换机/重装后 2023、2024 除夕等年份的休市日口径仍然正确。
try:
    from .exchange_holidays import EXCHANGE_HOLIDAYS
except Exception:  # 直接以脚本方式导入 domain/calendar.py 时的兜底
    try:
        from exchange_holidays import EXCHANGE_HOLIDAYS
    except Exception:
        EXCHANGE_HOLIDAYS = ()
_HOLIDAYS.update(EXCHANGE_HOLIDAYS)

# ---- 2026 年（预估，联网校准后以官方为准）----
# 未来年份禁止在此硬编码：官方发布后由 calibrate_holidays() 自动拉取；
# 拉取失败时 is_holiday/is_trade_day 降级为“周一至周五为交易日、周末休市”。
_ESTIMATED: dict = {
    "2026": {
        "20260101", "20260102",  # 元旦
        "20260216", "20260217", "20260218", "20260219", "20260220",  # 春节
        "20260406",  # 清明
        "20260501",  # 劳动节
        "20260619",  # 端午
        "20261001", "20261002", "20261005", "20261006", "20261007",  # 国庆
    },
}

# 联网校准获得的官方日期：年份(YYYY) -> set(YYYYMMDD)
_OFFICIAL: dict = {}
_OFFICIAL_UPDATED: str = ""
# 每年的校准记录：年份(YYYY) -> {sources, fetched_at, complete, count, kept_extra}
# 用户口径（2026-09-21）：校准缓存**不进发布包**，但「来源 / 条数 / 取数时间 / 是否完整」
# 必须留在校准文件里可查 —— 这份记录就是写进 data/holidays_cache.json 的第二版结构。
# 老版本缓存（version 1，只有日期）读进来时按「日期有、来源未知」补齐，不丢数据。
_OFFICIAL_META: dict = {}
# 本进程最近一次校准的判定结果（每年一条：ok / fresh / unpublished / incomplete / error）。
# 刻意不落盘：失败与未发布都是临时态，次日照常重试，不该写死成「已知状态」。
_RECENT_CALIBRATION: dict = {}
_CACHE_VERSION = 2
# 可重入：holiday_status() 持锁读时也会调 _record_check() 写回同一份记录
_lock = threading.RLock()


def _record_check(key: str, payload: dict):
    """记下本进程最近一次校准判定（holiday_status()["last_check"] 的来源）。"""
    with _lock:
        _RECENT_CALIBRATION[key] = payload

# ═══════════════════════════════════════════════════════════════
#  校准策略（B 方案，2026-09-21）：多源并集 + 交叉校验 + 锚点完整性 + TTL 复核
# ═══════════════════════════════════════════════════════════════
# 1) 多源并集：旧实现「首个成功源即用」——某个源只给了一半日期就把其余来源的真实
#    休市日丢掉，次日会把这些天当成「全市场缺失日」。
# 2) 交叉校验：多源结果不一致时记日志（采用并集，差异可见）。
# 3) 完整性锚点 + 条数下限：拦住「半个年份」的响应；不完整**不采用**（宁可继续用预估兜底）。
# 4) TTL 复核：每年记录 7 天后允许重新拉取；跨次取**并集只增不减**，并在日志里报出
#    「本次来源比旧记录少的天数」（官方修正需人工确认，见 kept_extra）。
_CALIBRATION_TTL_DAYS = 7
_MIN_DAYS_PER_YEAR = 10
# 完整性锚点：(名称, 起始 MMDD, 结束 MMDD)；一年至少要在这五段里各有一天休市。
# 端午/中秋落点月份浮动（9~10 月），不列锚点，避免把正常年份误判成不完整。
_ANCHOR_WINDOWS = (
    ("元旦", "0101", "0103"),
    ("春节", "0120", "0225"),
    ("清明", "0401", "0415"),
    ("劳动节", "0428", "0507"),
    ("国庆", "1001", "1010"),
)

# ---- 交易所休市日表（market_data/holidays.csv）----
# 覆盖 2020~2027，已用实测行情（指数无 K 线 + 全市场无数据）交叉验证，
# 用于补齐 _HOLIDAYS/_ESTIMATED 都覆盖不到的年份（如 2023、2024 除夕）。
_FILE_HOLIDAYS: set = set()


def _default_holiday_csv_path() -> str:
    """休市日表路径：项目 market_data/holidays.csv。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "market_data", "holidays.csv")


def _load_holiday_file(path: str = None) -> int:
    """加载休市日表（CSV 首列 YYYYMMDD），返回加载条数。

    path 为空走默认路径；pytest 环境下跳过默认路径以保持套件确定性
    （显式传 path 时始终加载，便于单测）。
    """
    use_default = not path
    if use_default and _in_test():
        return 0
    p = path or _default_holiday_csv_path()
    loaded = set()
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            for line in f:
                ds = _normalize_date(line.split(",")[0])
                if len(ds) == 8 and ds.isdigit():
                    loaded.add(ds)
    except Exception:
        return 0
    if not loaded:
        return 0
    with _lock:
        _FILE_HOLIDAYS.update(loaded)
    _invalidate_holidays()
    return len(loaded)


def reload_holiday_file(path: str = None) -> int:
    """重新读取休市日表（外部追加日期后调用），返回总条数。"""
    with _lock:
        _FILE_HOLIDAYS.clear()
    _load_holiday_file(path)
    with _lock:
        return len(_FILE_HOLIDAYS)


# 休市日全集缓存：任一层数据变更后由 _invalidate_holidays() 置空
_cache_lock = threading.RLock()
_canonical_cache = None


def _invalidate_holidays():
    """内置/官方/预估/休市日表任一处变更后，让全集缓存失效。"""
    global _canonical_cache
    with _cache_lock:
        _canonical_cache = None


def _canonical_holidays() -> frozenset:
    """休市日全集（内置 ∪ 休市日表 ∪ 官方 ∪ 无官方年份的预估）。"""
    global _canonical_cache
    with _cache_lock:
        if _canonical_cache is not None:
            return _canonical_cache
        result = set(_HOLIDAYS)
        result |= _FILE_HOLIDAYS
        for dates in _OFFICIAL.values():
            result |= dates
        for year, dates in _ESTIMATED.items():
            if year not in _OFFICIAL:
                result |= dates
        _canonical_cache = frozenset(result)
        return _canonical_cache


def _in_test() -> bool:
    """是否运行在 pytest 环境下（测试不读写真实校准缓存，保持确定性）。"""
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _default_cache_path() -> str:
    """节假日校准缓存文件路径（项目 data 目录）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "data", "holidays_cache.json")


def _http_get(url: str, timeout: float = 5.0) -> str:
    """GET 文本，带 UA 头；失败抛异常（由上层静默处理）。

    经统一网络出口发送（读类：可并行取先成功者、自动绕过残留系统代理），
    异常语义与 urlopen 一致，上层原有的 except 不需要改。
    """
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with net_egress.open_request(req, timeout=timeout, kind=net_egress.KIND_READ) as resp:
        return resp.read().decode("utf-8")


def _normalize_date(s: str) -> str:
    """统一日期为 YYYYMMDD（兼容 YYYY-MM-DD / YYYYMMDD）。"""
    return s.strip().replace("-", "")


def _parse_timor(text: str) -> set:
    """解析 timor.tech 年度接口，返回休市日期集合。"""
    data = json.loads(text)
    if data.get("code") != 0:
        raise ValueError("timor.tech 返回异常: code=%s" % data.get("code"))
    result = set()
    for item in (data.get("holiday") or {}).values():
        if item.get("holiday") and item.get("date"):
            result.add(_normalize_date(item["date"]))
    if not result:
        raise ValueError("timor.tech 无休市日期数据")
    return result


def _parse_holiday_cn(text: str) -> set:
    """解析 holiday-cn 年度 JSON，返回 isOffDay 为真的日期集合。"""
    data = json.loads(text)
    result = set()
    for item in (data.get("days") or []):
        if item.get("isOffDay") and item.get("date"):
            result.add(_normalize_date(item["date"]))
    # 返回空集合是**正常**返回（该年安排尚未发布，如 2027 的空壳 JSON）：
    # 「未发布」与「源不可用」必须分开记，所以这里不再抛异常，由调用方分级。
    return result


def _fetch_timor(year: int) -> set:
    return _parse_timor(_http_get("https://timor.tech/api/holiday/year/%d" % year))


def _fetch_holiday_cn(year: int) -> set:
    return _parse_holiday_cn(_http_get(
        "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/%d.json" % year))


# 数据源列表：**全部都要尝试并取并集**（不再「首个成功即用」，见 _fetch_holidays_detail）。
_FETCH_SOURCES = (
    ("timor", _fetch_timor),
    ("holiday_cn", _fetch_holiday_cn),
)


def _fetch_source(name: str, fetcher, year: int) -> dict:
    """取单个数据源 → {name, status, dates, error}。

    status 三态（「未发布」与「源不可用」必须分开）：
      ok    取到至少一天
      empty 请求成功但该年尚无安排（空壳 JSON / 404）—— 属「年份未发布」，不是故障
      error 请求失败（超时 / 403 / 解析异常）
    """
    try:
        dates = {_normalize_date(d) for d in (fetcher(year) or ()) if d}
    except urllib.error.HTTPError as e:
        code = getattr(e, "code", 0)
        return {"name": name, "status": "empty" if code == 404 else "error",
                "dates": set(), "error": "HTTP %s" % code}
    except Exception as e:
        return {"name": name, "status": "error", "dates": set(),
                "error": "%s: %s" % (type(e).__name__, e)}
    if not dates:
        return {"name": name, "status": "empty", "dates": set(), "error": ""}
    return {"name": name, "status": "ok", "dates": dates, "error": ""}


def _fetch_holidays(year: int) -> dict:
    """取该年休市日：**遍历所有数据源取并集**（不再首个成功即返回）。

    返回 {"dates": set, "sources": {源名: ok/empty/error}, "status": ..., "errors": {...}}；
    status：ok=至少一个源给了日期；empty=所有源都正常响应但没有该年安排（未发布）；
            error=所有源都失败。

    这是取数的**唯一入口**：调用方（含测试桩）覆盖它即可免联网；
    老口径的 set|None 返回由 _normalize_fetch_result 兼容。
    """
    parts = [_fetch_source(name, fetcher, year) for name, fetcher in _FETCH_SOURCES]
    union = set()
    for part in parts:
        union |= part["dates"]
    sources = {part["name"]: part["status"] for part in parts}
    if union:
        status = "ok"
        given = [p for p in parts if p["status"] == "ok"]
        if len(given) > 1:
            base = given[0]
            for other in given[1:]:
                if other["dates"] != base["dates"]:
                    log.warning(
                        "[网络] 休市日校准（%d 年）：%s 与 %s 口径不一致"
                        "（仅 %s 有 %s；仅 %s 有 %s），按并集采用",
                        year, base["name"], other["name"], base["name"],
                        sorted(base["dates"] - other["dates"])[:5], other["name"],
                        sorted(other["dates"] - base["dates"])[:5])
                    break
    elif any(p["status"] == "empty" for p in parts):
        status = "empty"
    else:
        status = "error"
    return {"dates": union, "sources": sources, "status": status,
            "errors": {p["name"]: p["error"] for p in parts if p["error"]}}


def _normalize_fetch_result(raw, year_key: str) -> dict:
    """统一 _fetch_holidays 的返回：以 v2 富结果为准，兼容老接口 / 测试桩的 set|None。

    detail=False（没有来源明细，属老接口或测试桩）时不做完整性门禁，保持原语义。
    """
    if isinstance(raw, dict):
        dates = {_normalize_date(d) for d in (raw.get("dates") or ()) if d}
        status = str(raw.get("status") or ("ok" if dates else "error"))
        return {"dates": dates, "sources": dict(raw.get("sources") or {}),
                "status": status, "detail": True}
    if raw:
        return {"dates": {_normalize_date(d) for d in raw}, "sources": {},
                "status": "ok", "detail": False}
    # None / 空集合：老口径一律算「取不到」（源不可用），返回值语义保持不变
    return {"dates": set(), "sources": {}, "status": "error", "detail": False}


def _check_completeness(dates: set):
    """按锚点 + 条数下限判断该年数据是否完整，返回 (complete, 缺失项名)。"""
    missing = []
    for name, lo, hi in _ANCHOR_WINDOWS:
        if not any(len(d) == 8 and lo <= d[4:] <= hi for d in dates):
            missing.append(name)
    if len(dates) < _MIN_DAYS_PER_YEAR:
        missing.append("条数<%d" % _MIN_DAYS_PER_YEAR)
    return (not missing), missing


def _parse_ts(text):
    """解析缓存里的时间戳（本地时间字符串）；解析不了返回 None。"""
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _record_fresh(meta, now: datetime, ttl_days: float) -> bool:
    """该年记录是否在 TTL 内**且完整**（不完整的年份必须反复复核，不能免检）。"""
    if not meta or not meta.get("complete"):
        return False
    ts = _parse_ts(meta.get("fetched_at"))
    if ts is None:
        return False
    return (now - ts).total_seconds() < float(ttl_days) * 86400


def _log_calibration_issue(year_key: str, reason: str, info: dict, missing: list):
    """把「未发布 / 不完整 / 源不可用」分开记一行，便于事后定位是哪一类。"""
    src = "、".join("%s=%s" % (k, v) for k, v in (info.get("sources") or {}).items()) or "无源明细"
    if reason == "unpublished":
        log.warning("[网络] 休市日校准（%s 年）：数据源均未发布该年安排（%s），"
                    "沿用本地预估，%d 天后复核", year_key, src, _CALIBRATION_TTL_DAYS)
    elif reason == "incomplete":
        log.warning("[网络] 休市日校准（%s 年）：数据不完整（缺 %s；来源 %s），"
                    "本轮不采用，保留本地预估", year_key, "、".join(missing), src)
    else:
        log.warning("[网络] 休市日校准失败（%s 年）：所有数据源均不可用（%s），次日自动重试",
                    year_key, src)


def _load_cache():
    """模块导入时加载本地校准缓存；无缓存或损坏则静默忽略。

    两版结构都认：
      version 1: {"years": {年: ["20260101", ...]}}
      version 2: {"years": {年: {"dates": [...], "sources": {...}, "fetched_at": "...",
                                 "complete": true, "count": N}}}
    v1 读进来按「日期有、来源未知」补齐记录（不丢数据），下次校准会写成 v2。
    """
    global _OFFICIAL_UPDATED
    if _in_test():
        return
    try:
        with open(_default_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("version") not in (1, 2):
            return
        years = data.get("years") or {}
        for y, entry in years.items():
            if not isinstance(y, str):
                continue
            if isinstance(entry, dict):
                ds = entry.get("dates")
                meta = {k: v for k, v in entry.items() if k != "dates"}
            else:
                ds, meta = entry, {}
            if not isinstance(ds, list):
                continue
            dates = set(_normalize_date(d) for d in ds if d)
            meta.setdefault("sources", {})
            meta.setdefault("fetched_at", data.get("updated", "") or "")
            # v1 缓存没有完整性标记：置 None（=待复核），不假装它是完整的
            meta.setdefault("complete", None)
            meta["count"] = len(dates)
            _OFFICIAL[y] = dates
            _OFFICIAL_META[y] = meta
        _OFFICIAL_UPDATED = data.get("updated", "") or ""
    except Exception:
        pass
    _invalidate_holidays()


def _save_cache():
    """把官方校准结果与来源记录落盘（先写临时文件再替换，避免半截文件）。

    version 2：每年一条记录（dates + 来源 + 取数时间 + 是否完整 + 条数 + kept_extra）。
    用户口径：这份校准缓存**不进发布包**，但来源 / 条数 / 复核时间要留在文件里可查。
    """
    if _in_test():
        return
    try:
        path = _default_cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        years = {}
        for y, ds in sorted(_OFFICIAL.items()):
            meta = dict(_OFFICIAL_META.get(y) or {})
            meta["dates"] = sorted(ds)
            meta["count"] = len(ds)
            years[y] = meta
        data = {
            "version": _CACHE_VERSION,
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "years": years,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def calibrate_holidays(years=None, *, ttl_days=None, now=None) -> dict:
    """联网校准节假日（多源并集 + 交叉校验 + 锚点完整性 + TTL 复核）。

    参数:
        years: 年份列表；默认 [今年, 明年]。
        ttl_days: 每年记录的复核周期（默认 7 天）；None 用 _CALIBRATION_TTL_DAYS。
        now: 注入当前时间（测试用）。
    返回:
        {"years": {年份: "ok" | "skipped" | "failed"}}（形状与旧版完全一致，不新增键）
        - ok      已从数据源拉到官方日期并采用（跨次取并集，只增不减）
        - skipped 本地记录在 TTL 内且完整，无需联网
        - failed  本轮没采用：源未发布该年安排 / 数据不完整 / 所有源不可用（次日重试）
                  「失败到底属于哪一类」看 holiday_status()["last_check"] 的 reason 字段。
    """
    global _OFFICIAL_UPDATED
    now = now or datetime.now()
    ttl = _CALIBRATION_TTL_DAYS if ttl_days is None else float(ttl_days)
    if years is None:
        years = [now.year, now.year + 1]
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    result = {"years": {}}
    fetched, infos = {}, {}
    for year in years:
        key = str(int(year))
        with _lock:
            meta = dict(_OFFICIAL_META.get(key) or {})
            cached_dates = _OFFICIAL.get(key)
        if cached_dates is not None and _record_fresh(meta, now, ttl):
            result["years"][key] = "skipped"
            _record_check(key, {"reason": "fresh", "at": stamp,
                                "count": len(cached_dates),
                                "sources": meta.get("sources") or {}})
            continue
        info = _normalize_fetch_result(_fetch_holidays(year), key)
        dates = info["dates"]
        if not dates:
            reason = "unpublished" if info["status"] == "empty" else "error"
            result["years"][key] = "failed"
            _log_calibration_issue(key, reason, info, [])
            _record_check(key, {"reason": reason, "at": stamp, "count": 0,
                                "sources": info["sources"]})
            continue
        complete, missing = (True, []) if not info["detail"] else _check_completeness(dates)
        if not complete:
            result["years"][key] = "failed"
            _log_calibration_issue(key, "incomplete", info, missing)
            _record_check(key, {"reason": "incomplete", "at": stamp,
                                "count": len(dates), "sources": info["sources"],
                                "missing": missing})
            continue
        fetched[key], infos[key] = dates, info
        result["years"][key] = "ok"
    if fetched:
        with _lock:
            for key, dates in fetched.items():
                known = set(_OFFICIAL.get(key) or ())
                merged = known | dates            # 并集只增不减（防某个源只给一半）
                kept = sorted(known - dates)
                meta = {"sources": infos[key]["sources"], "fetched_at": stamp,
                        "checked_at": stamp, "complete": True, "count": len(merged)}
                if kept:
                    meta["kept_extra"] = kept
                _OFFICIAL[key] = merged
                _OFFICIAL_META[key] = meta
                _record_check(key, {"reason": "ok", "at": stamp,
                                    "count": len(merged),
                                    "sources": infos[key]["sources"],
                                    "kept_extra": kept})
                if kept:
                    log.warning("[网络] 休市日校准（%s 年）：本次来源少了 %d 天（%s），"
                                "按「并集只增不减」保留旧值；如确认是官方修正，"
                                "请删掉 data/holidays_cache.json 重新校准",
                                key, len(kept), kept[:5])
            _OFFICIAL_UPDATED = stamp
            _save_cache()
        _invalidate_holidays()
    return result


def holiday_status() -> dict:
    """各年份休市日来源与数量（official 官方 / estimated 预估 / builtin 内置 / file 休市日表）。

    第二版补上「来源明细 / 取数时间 / 是否完整 / 是否已过复核期」，并透出本进程最近一次
    校准的判定结果（last_check）—— 用户口径：校准缓存不进发布包，但记录要留在文件里可查。
    """
    with _lock:
        years = set(_ESTIMATED) | set(_OFFICIAL)
        for ds in _HOLIDAYS:
            years.add(ds[:4])
        for ds in _FILE_HOLIDAYS:
            years.add(ds[:4])
        today = datetime.now()
        info = {}
        stale = []
        for y in sorted(years):
            meta = dict(_OFFICIAL_META.get(y) or {})
            if y in _OFFICIAL:
                entry = {"source": "official", "count": len(_OFFICIAL[y])}
                if meta.get("sources"):
                    entry["sources"] = dict(meta["sources"])
                if meta.get("fetched_at"):
                    entry["fetched_at"] = meta["fetched_at"]
                entry["complete"] = meta.get("complete")
                if meta.get("kept_extra"):
                    entry["kept_extra"] = list(meta["kept_extra"])
                if not _record_fresh(meta, today, _CALIBRATION_TTL_DAYS):
                    entry["stale"] = True
                    stale.append(y)
            elif y in _ESTIMATED:
                entry = {"source": "estimated", "count": len(_ESTIMATED[y])}
            else:
                entry = {"source": "builtin",
                         "count": sum(1 for ds in _HOLIDAYS if ds[:4] == y)}
            file_cnt = sum(1 for ds in _FILE_HOLIDAYS if ds[:4] == y)
            if file_cnt:
                entry["file_count"] = file_cnt
            info[y] = entry
        return {"updated": _OFFICIAL_UPDATED, "years": info,
                "file_days": len(_FILE_HOLIDAYS),
                "total": len(_canonical_holidays()),
                "stale_years": stale,
                "ttl_days": _CALIBRATION_TTL_DAYS,
                "last_check": {k: dict(v) for k, v in _RECENT_CALIBRATION.items()}}


def is_holiday(d: datetime) -> bool:
    """判断指定日期是否为休市日（法定节假日 / 交易所休市日）。

    统一走 _canonical_holidays()，与 get_holidays() 同源，避免两处口径漂移。
    """
    return d.strftime("%Y%m%d") in _canonical_holidays()


def is_trade_day(d: datetime) -> bool:
    """交易日判断：周一至周五 且 非休市日。"""
    if d.weekday() >= 5:        # 周六/周日
        return False
    if is_holiday(d):            # 法定节假日 / 交易所休市日
        return False
    return True


def previous_trade_day(d: datetime) -> datetime:
    """d 的前一个交易日。"""
    d = d - timedelta(days=1)
    while not is_trade_day(d):
        d = d - timedelta(days=1)
    return d


def next_trade_day(d: datetime) -> datetime:
    """d 的后一个交易日。"""
    d = d + timedelta(days=1)
    while not is_trade_day(d):
        d = d + timedelta(days=1)
    return d


def needed_data_date(now: datetime = None) -> str:
    """最近一个"应已收盘并可下载"的交易日（YYYYMMDD）。

    交易日当天 15:30 后目标为当天，其余时间（盘中/盘前/周末/节假日）为前一交易日。
    启动自检、数据就绪判定、盘后预筛选共用此口径，避免多处实现漂移。
    """
    if now is None:
        now = datetime.now()
    try:
        if is_trade_day(now) and now.hour * 100 + now.minute >= 1530:
            return now.strftime("%Y%m%d")
        return previous_trade_day(now).strftime("%Y%m%d")
    except Exception:
        return ""


def add_holidays(dates: list):
    """批量添加节假日日期，格式 ["20261001", ...]"""
    with _lock:
        _HOLIDAYS.update(dates)
    _invalidate_holidays()


def get_holidays() -> set:
    """返回当前所有休市日集合（只读）：内置 + 休市日表 + 官方 + 无官方年份的预估。"""
    return _canonical_holidays()


# 模块导入时加载本地校准缓存与休市日表（有则直接用，避免每次启动联网）
_load_cache()
_load_holiday_file()

