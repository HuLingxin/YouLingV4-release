# -*- coding: utf-8 -*-
"""休市日交叉验证：用实测行情校正交易日历（不信任纯预估表）。

背景：交易日历的官方/预估来源只覆盖部分年份，历史上还出现过"官方减预估"
把真实休市日减掉的口径错误，导致完整性审查报出"全市场缺失日"——
当日封存永远不成立，还会顺着下载决策触发全市场重下。本模块用**实测行情**
交叉验证：

- 主依据：指数日线（sh000001 / sz399001）。指数不会停牌，某天没有 K 线即休市；
- 兜底：指数文件缺失时扫全市场 .day 统计每日覆盖股票数，工作日 0 只数据即休市。

处理原则：
- 实测确认休市、日历却判成交易日（且早于 min_age_days 天）→ 并入
  market_data/holidays.csv 并即时 add_holidays()，让审查/下载立刻用上；
- 日历判休市、实测当天却有行情（疑似误标）→ 只告警、不自动删：
  误删休市日会让交易日被跳过、静默漏数据，风险远大于多报一天。
"""
import os
import sys
from collections import Counter
from datetime import datetime, timedelta

from domain.calendar import add_holidays, get_holidays

# 指数候选（指数不会停牌，"当天没有 K 线"即休市）
# 顺序即优先级：主候选不动，三期把维护流水线会下载的 sh000300 / sh000852 追加为**兜底**
# （只有主候选文件缺失时才会用到，不改变已有机器上的判定结果）。
# 【特殊备注：贪恐V2 三期新增，可整体回滚】删除后两个候选即恢复原状。
_INDEX_CANDIDATES = (("sh", "000001"), ("sz", "399001"), ("sh", "000300"), ("sh", "000852"))
_MIN_INDEX_BARS = 60          # 行情样本太少，不敢下结论
_MIN_COVER_RATIO = 0.6        # 覆盖工作日比例过低 → 视为数据异常，不自动补
_NEIGHBOR_SPAN_DAYS = 10      # 候选休市日前后需在 ±10 天内各有 K 线
_MAX_RUN = 8                  # 最多连续 8 个工作日休市（春节+调休上限）
_MIN_MARKET_FILES = 100       # 兜底扫描至少要有这么多只股票
_MARKET_COVER_RATIO = 0.05    # 兜底：当日覆盖 ≥5% 股票才算交易日


def in_test_env() -> bool:
    """是否运行在 pytest 之下（测试里默认只读，避免误写真实数据目录）。"""
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def holiday_csv_path(data_dir: str) -> str:
    """休市日表路径：data_dir 即 market_data 目录。"""
    return os.path.join(data_dir, "holidays.csv")


def verify_report_path(data_dir: str) -> str:
    return os.path.join(data_dir, "holiday_verify.json")


# ── 每年一次的校准闸门 ──

def _latest_index_date(data_dir: str) -> str:
    """本地首个可用指数日线的最后日期（只读尾部一条）；无则空串。"""
    from engine.data_integrity import _read_tail_dates
    for mkt, code in _INDEX_CANDIDATES:
        path = os.path.join(data_dir, "vipdoc", mkt, "lday", "%s%s.day" % (mkt, code))
        if not os.path.isfile(path):
            continue
        try:
            dates, err = _read_tail_dates(path, 1)
        except Exception:
            continue
        if not err and dates:
            return dates[-1]
    return ""


def calibration_done(data_dir: str, now: datetime = None) -> bool:
    """当年已校准且本地有当年行情 → 无需再校准（每年一次）。

    两个条件缺一不可：
    - holiday_verify.json 记录的 calibrated_year >= 今年；
    - 本地指数日线确有今年数据（「除非本地真没有数据」——无当年数据仍要校准）。
    """
    import json
    now = now or datetime.now()
    year = now.year
    try:
        with open(verify_report_path(data_dir), encoding="utf-8") as f:
            rep = json.load(f)
    except Exception:
        return False
    try:
        if int(rep.get("calibrated_year") or 0) < year:
            return False
    except (TypeError, ValueError):
        return False
    latest = _latest_index_date(data_dir)
    return bool(latest) and latest[:4].isdigit() and int(latest[:4]) >= year


def mark_calibrated(data_dir: str, year) -> None:
    """把「某年已校准」记入 holiday_verify.json（保留其余字段）。"""
    import json
    rep = {}
    try:
        with open(verify_report_path(data_dir), encoding="utf-8") as f:
            rep = json.load(f)
    except Exception:
        rep = {}
    if not isinstance(rep, dict):
        rep = {}
    try:
        rep["calibrated_year"] = int(year)
    except (TypeError, ValueError):
        return
    _save_report(data_dir, rep)


# ── 实测行情读取 ──

def _read_index_dates(data_dir: str):
    """读指数日线日期；返回 (dates, 指数代码)。都没有则返回 ([], "")。"""
    from engine.data_integrity import _read_day_dates
    for mkt, code in _INDEX_CANDIDATES:
        path = os.path.join(data_dir, "vipdoc", mkt, "lday", "%s%s.day" % (mkt, code))
        if not os.path.isfile(path):
            continue
        dates, err = _read_day_dates(path)
        if not err and dates:
            return dates, "%s%s" % (mkt, code)
    return [], ""


def _market_trade_dates(data_dir: str):
    """兜底：扫全市场 .day 统计每日覆盖股票数；返回 (交易日列表, 来源说明)。"""
    from engine.data_integrity import _read_day_dates
    counts = Counter()
    files = 0
    for mkt in ("sh", "sz"):
        folder = os.path.join(data_dir, "vipdoc", mkt, "lday")
        if not os.path.isdir(folder):
            continue
        for fname in os.listdir(folder):
            if not fname.endswith(".day"):
                continue
            dates, err = _read_day_dates(os.path.join(folder, fname))
            if err:
                continue
            files += 1
            counts.update(dates)
    if files < _MIN_MARKET_FILES:
        return [], ""
    threshold = max(1, int(files * _MARKET_COVER_RATIO))
    return sorted(d for d, c in counts.items() if c >= threshold), "market(%d只)" % files


# ── 纯逻辑：由实测行情算出要补/要报警的休市日 ──

def _next_weekday(d: datetime) -> datetime:
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def split_weekday_runs(days) -> list:
    """把日期列表切成"连续工作日"的段（周末不算断点）。"""
    runs = []
    cur = []
    for ds in days:
        if cur:
            prev = datetime.strptime(cur[-1], "%Y%m%d")
            if _next_weekday(prev) != datetime.strptime(ds, "%Y%m%d"):
                runs.append(cur)
                cur = []
        cur.append(ds)
    if cur:
        runs.append(cur)
    return runs


def has_neighbors(covered: set, ds: str, span: int = _NEIGHBOR_SPAN_DAYS) -> bool:
    """候选休市日前后 span 天内都能找到行情 → 不是"整段数据缺失"。"""
    d = datetime.strptime(ds, "%Y%m%d")
    before = any((d - timedelta(days=i)).strftime("%Y%m%d") in covered
                 for i in range(1, span + 1))
    after = any((d + timedelta(days=i)).strftime("%Y%m%d") in covered
                for i in range(1, span + 1))
    return before and after


def plan_holiday_fix(covered_dates, holiday_set, min_age_days: int = 30,
                     now: datetime = None) -> dict:
    """纯逻辑：依据"实测有行情的日期集合"算出要补/要报警的休市日。

    返回 {"trusted", "cover_ratio", "range", "missing", "risky", "over_declared"}：
    - missing      实测确认休市、日历判交易日 → 建议补进休市日表
    - risky        疑似数据缺失（覆盖异常或连续过长）→ 只告警不补
    - over_declared 日历判休市、实测却有行情 → 只告警不删
    """
    now = now or datetime.now()
    covered = set(covered_dates or ())
    if not covered:
        return {"trusted": False, "cover_ratio": 0.0, "range": ["", ""],
                "missing": [], "risky": [], "over_declared": []}
    lo, hi = min(covered), max(covered)
    try:
        d0 = datetime.strptime(lo, "%Y%m%d")
        d1 = datetime.strptime(hi, "%Y%m%d")
    except ValueError:
        return {"trusted": False, "cover_ratio": 0.0, "range": [lo, hi],
                "missing": [], "risky": [], "over_declared": []}
    weekdays = []
    d = d0
    while d <= d1:
        if d.weekday() < 5:
            weekdays.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    covered_weekdays = [ds for ds in weekdays if ds in covered]
    cover_ratio = len(covered_weekdays) / float(len(weekdays) or 1)
    trusted = len(covered) >= _MIN_INDEX_BARS and cover_ratio >= _MIN_COVER_RATIO

    cutoff = (now - timedelta(days=max(0, int(min_age_days)))).strftime("%Y%m%d")
    hol = set(holiday_set or ())
    over = [ds for ds in covered_weekdays if ds in hol]
    candidates = [ds for ds in weekdays if ds not in covered and ds not in hol and ds < cutoff]

    missing, risky = [], []
    if candidates:
        if not trusted:
            risky = list(candidates)
        else:
            keep = []
            for ds in candidates:
                if has_neighbors(covered, ds):
                    keep.append(ds)
                else:
                    risky.append(ds)
            for run in split_weekday_runs(keep):
                if len(run) > _MAX_RUN:
                    risky.extend(run)
                else:
                    missing.extend(run)
    return {"trusted": trusted, "cover_ratio": cover_ratio, "range": [lo, hi],
            "missing": missing, "risky": risky, "over_declared": over}


# ── 落盘 ──

def append_holidays_to_csv(path: str, days) -> list:
    """把休市日并入 CSV（首列 YYYYMMDD，升序去重、原子替换），返回真正新增的日期。"""
    existing = set()
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                ds = line.split(",")[0].strip()
                if ds:
                    existing.add(ds)
    except Exception:
        pass
    new = sorted(set(d for d in days if d) - existing)
    if not new:
        return []
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(sorted(existing | set(new))) + "\n")
        os.replace(tmp, path)
    except Exception:
        return []
    return new


def _save_report(data_dir: str, info: dict) -> None:
    import json
    try:
        payload = dict(info)
        payload["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp = verify_report_path(data_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, verify_report_path(data_dir))
    except Exception:
        pass


def verify_holidays(data_dir: str, apply: bool = True, min_age_days: int = 30,
                    on_log=None, market_scan: bool = True,
                    force: bool = False, now: datetime = None) -> dict:
    """交叉验证休市日并按需自动补齐；返回验证结果（同时落盘 holiday_verify.json）。

    apply=False 或 pytest 环境 → 只验证不写盘（测试/预览用）。
    market_scan=False → 指数缺失时不做全市场扫描（省时间）。
    默认每年一次：当年已校准且本地有当年行情时直接跳过（force=True 可强制）。
    """
    log = on_log or (lambda _m: None)
    now = now or datetime.now()
    if not force and calibration_done(data_dir, now):
        log("[日历] 休市日交叉验证：%d 年已校准且本地有当年行情，跳过（每年一次）" % now.year)
        return {"basis": "cached", "source": "", "missing": [], "risky": [],
                "over_declared": [], "added": [], "skipped": True,
                "calibrated_year": now.year}
    dates, source = _read_index_dates(data_dir)
    basis = "index"
    if not dates and market_scan:
        dates, source = _market_trade_dates(data_dir)
        basis = "market"
    if not dates:
        log("[日历] 休市日交叉验证跳过：本地暂无指数/全市场行情可作依据")
        return {"basis": "none", "source": "", "missing": [], "risky": [],
                "over_declared": [], "added": []}

    info = plan_holiday_fix(dates, get_holidays(), min_age_days=min_age_days, now=now)
    info.update({"basis": basis, "source": source})
    # 只有「样本足够、结论可信」的验证才记 calibrated_year；年初仅一两条 K 线时
    # trusted=False，不能据此把整年的校准都锁掉（否则后续数据齐了也不再核对）。
    info["calibrated_year"] = now.year if info.get("trusted") else 0
    write = bool(apply) and not in_test_env()

    added = []
    if write and info["missing"]:
        added = append_holidays_to_csv(holiday_csv_path(data_dir), info["missing"])
        if added:
            add_holidays(added)
    info["added"] = added
    info["written"] = bool(added)

    log("[日历] 休市日交叉验证（%s）: 覆盖 %s~%s，实测补 %d 天，疑似误标 %d 天"
        % (source, info["range"][0], info["range"][1], len(added), len(info["over_declared"])))
    if added:
        log("[日历] 已并入休市日表: %s" % ", ".join(added))
    if info["missing"] and not write:
        log("[日历] 待补休市日（未写盘）: %s" % ", ".join(info["missing"][:20]))
    if info["risky"]:
        log("[日历] 警告：以下日期既非休市日又无行情，疑似数据缺失，请人工核对: %s"
            % ", ".join(info["risky"][:20]))
    if info["over_declared"]:
        log("[日历] 警告：以下日期被判休市但实测有行情，疑似误标（不会自动删除）: %s"
            % ", ".join(info["over_declared"][:20]))
    _save_report(data_dir, info)
    return info
