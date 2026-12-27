# -*- coding: utf-8 -*-
'''
数据完整性检查引擎 —— 纯 Python，零 Qt 依赖。

职责：
  1. 逐文件扫描 .day 数据，检测断档/损坏/缺失
  2. 生成结构化修复计划（每只股票缺哪些日期区间）
  3. 将修复计划回传给 DownloadEngine 自动补全
  4. 补完后复验确认

使用方式：
    eng = IntegrityEngine(data_dir, on_log=print, on_progress=lambda c, t: None)
    report = eng.check()           # 扫描 + 生成报告
    plan = eng.build_repair_plan() # 生成修复计划
    eng.repair(plan, download_engine) # 传入现有下载引擎执行修复
    result = eng.verify()          # 修复后复验
'''

import os
import struct
import threading
from datetime import datetime, timedelta
from typing import Callable, Optional, Dict, List, Tuple

# ── .day 二进制格式 ──
_DAY_STRUCT = struct.Struct('IIIIIfII')  # 32 bytes

# A 股前缀
_A_PREFIXES = ('60', '00', '30', '68')
_MINUTE_PRICE_DEVIATION = 0.21

# 全市场缺失日：只自动补最近 N 天内的。历史日期多为日历口径问题或数据源本身
# 缺该日，触发 download_full() 全市场重下代价极大，改为只告警。
_MARKET_MISSING_MAX_AGE_DAYS = 7

# 连续缺失 ≥N 个交易日 → 判为长期停牌：只报告，不计断档、不参与修复
_LONG_SUSPEND_TRADE_DAYS = 20

# 个股断档：只自动修复缺口结束日在最近 N 天内的。更久的缺口几乎全是历史临时
# 停牌（源端同样无 K 线），重下既补不上又会让"修复后再扫仍是同样断档"，故只报告不修复。
# 与全市场缺失日的 _MARKET_MISSING_MAX_AGE_DAYS 同思路，但个股窗口放宽（单只股票
# 近期缺口更可能是真实下载遗漏，而非日历口径问题）。
_GAP_REPAIR_MAX_AGE_DAYS = 60

# ── 辅助函数 ──

def _gap_repair_cutoff() -> str:
    """个股断档可修复的截止日期（YYYYMMDD）：今天往前 _GAP_REPAIR_MAX_AGE_DAYS 天。"""
    return (datetime.now() - timedelta(days=_GAP_REPAIR_MAX_AGE_DAYS)).strftime('%Y%m%d')


def _is_a_share(code: str) -> bool:
    return len(code) == 6 and code.isdigit() and code.startswith(_A_PREFIXES)


def _is_local_a_share(mkt: str, code: str) -> bool:
    """本地文件是否为个股；排除沪市指数（000/999）与深市指数（399/899）。"""
    if not _is_a_share(code):
        return False
    if mkt == 'sh' and code.startswith(('000', '999')):
        return False
    if mkt == 'sz' and code.startswith(('399', '899')):
        return False
    return True

def _code_from_fname(fname: str) -> str:
    '''sh600001.day -> 600001'''
    if fname.startswith(('sh', 'sz')) and len(fname) >= 8:
        return fname[2:8]
    return fname[:6]

def _market_sub(code: str) -> str:
    return 'sh' if code.startswith(('60', '68')) else 'sz'

def _read_day_dates(filepath: str) -> Tuple[Optional[List[str]], Optional[str]]:
    '''
    读取 .day 文件所有日期列表。
    返回: (dates_list, error_msg)
    - dates_list: ['20240101', ...] 或 None（损坏）
    - error_msg: None 正常，否则描述错误
    '''
    try:
        sz = os.path.getsize(filepath)
    except OSError as e:
        return None, f'无法读取: {e}'

    if sz < 32:
        return None, f'文件过小 ({sz} bytes)'
    if sz % 32 != 0:
        return None, f'文件损坏 (size={sz}, 非32倍数)'

    dates = []
    try:
        with open(filepath, 'rb') as fh:
            while True:
                buf = fh.read(32)
                if len(buf) < 32:
                    break
                date_str = str(_DAY_STRUCT.unpack(buf)[0])
                dates.append(date_str)
    except Exception as e:
        return None, f'读取异常: {e}'

    if not dates:
        return None, '文件为空'

    # 检验日期单调递增
    for i in range(1, len(dates)):
        if dates[i] <= dates[i-1]:
            return None, f'日期非单调递增 (pos={i}, {dates[i-1]} -> {dates[i]})'

    return dates, None


def _read_tail_dates(filepath: str, count: int = 60) -> Tuple[Optional[List[str]], Optional[str]]:
    '''读 .day 文件尾部 count 条日期（旧→新），quick 模式用，避免全量读取。'''
    try:
        sz = os.path.getsize(filepath)
    except OSError as e:
        return None, f'无法读取: {e}'
    if sz < 32:
        return None, f'文件过小 ({sz} bytes)'
    if sz % 32 != 0:
        return None, f'文件损坏 (size={sz}, 非32倍数)'
    n = min(count, sz // 32)
    dates = []
    try:
        with open(filepath, 'rb') as fh:
            fh.seek(-n * 32, os.SEEK_END)
            for _ in range(n):
                buf = fh.read(32)
                if len(buf) < 32:
                    break
                dates.append(str(_DAY_STRUCT.unpack(buf)[0]))
    except Exception as e:
        return None, f'读取异常: {e}'
    if not dates:
        return None, '文件为空'
    return dates, None


def _read_tail_closes(filepath: str, count: int = 60) -> Tuple[Optional[dict], Optional[str]]:
    '''读 .day 文件尾部 count 条日期到收盘价映射，用于分钟线价格一致性校验。'''
    try:
        sz = os.path.getsize(filepath)
    except OSError as e:
        return None, f'无法读取: {e}'
    if sz < 32:
        return None, f'文件过小 ({sz} bytes)'
    if sz % 32 != 0:
        return None, f'文件损坏 (size={sz}, 非32倍数)'
    n = min(count, sz // 32)
    closes = {}
    try:
        with open(filepath, 'rb') as fh:
            fh.seek(-n * 32, os.SEEK_END)
            for _ in range(n):
                buf = fh.read(32)
                if len(buf) < 32:
                    break
                date_str, _o, _h, _l, close = _DAY_STRUCT.unpack(buf)[:5]
                closes[str(date_str)] = close / 100.0
    except Exception as e:
        return None, f'读取异常: {e}'
    if not closes:
        return None, '文件为空'
    return closes, None


def _iter_trade_days(start: str, end: str, holiday_set: set):
    '''枚举 (start, end) 之间的交易日（YYYYMMDD），按日期升序。'''
    try:
        sd = datetime.strptime(start, '%Y%m%d')
        ed = datetime.strptime(end, '%Y%m%d')
    except ValueError:
        return
    d = sd + timedelta(days=1)
    while d < ed:
        ds = d.strftime('%Y%m%d')
        if d.weekday() < 5 and ds not in holiday_set:
            yield ds
        d += timedelta(days=1)


def _detect_gaps(dates: List[str], holiday_set: set,
                 suspension: Optional[dict] = None, code: str = "",
                 long_suspend_days: int = _LONG_SUSPEND_TRADE_DAYS) -> List[Dict]:
    '''
    检测日期列表中的断档。
    连续两条日期之间间隔 > 4 天（跨过周末）且中间有交易日=断档。
    两类缺口判为"停牌"（记 gap_suspended，不计断档、不参与修复）：
    1. 缺失日全部在停牌清单里；
    2. 缺失交易日 ≥ long_suspend_days（长期停牌，本地数据本来就没有 K 线）。
    返回: [{'from': ..., 'to': ..., 'missing_trade_days': 10,
            'suspended': False, 'long_suspended': False, ...}, ...]
    '''
    gaps = []
    for i in range(len(dates) - 1):
        sd = datetime.strptime(dates[i], '%Y%m%d')
        ed = datetime.strptime(dates[i+1], '%Y%m%d')
        gap_days = (ed - sd).days
        if gap_days <= 4:
            continue  # 正常间隔（含周末）
        # 枚举中间缺失的交易日（周末+节假日排除）
        missing = list(_iter_trade_days(dates[i], dates[i+1], holiday_set))
        if not missing:
            continue
        # 停牌豁免：缺失日全部在停牌清单 → suspended（不参与修复）
        uncovered = missing
        if suspension and code in suspension:
            uncovered = [d for d in missing if d not in suspension.get(code, {})]
        by_list = not uncovered
        by_long = len(missing) >= max(2, int(long_suspend_days))
        gaps.append({
            'from': dates[i],
            'to': dates[i+1],
            'missing_trade_days': len(uncovered) if uncovered else len(missing),
            'suspended': by_list or by_long,
            'long_suspended': bool(by_long and not by_list),
            'gap_start': uncovered[0] if uncovered else missing[0],
            'gap_end': uncovered[-1] if uncovered else missing[-1],
        })
    return gaps


# ── 数据结构 ──

class IntegrityIssue:
    '''单只股票的一个问题。'''
    __slots__ = ('code', 'market', 'issue_type', 'detail', 'gap_start', 'gap_end', 'missing_days')
    def __init__(self, code, market, issue_type, detail='',
                 gap_start='', gap_end='', missing_days=0):
        self.code = code
        self.market = market
        self.issue_type = issue_type  # 'gap' | 'corrupt' | 'missing'
        self.detail = detail
        self.gap_start = gap_start
        self.gap_end = gap_end
        self.missing_days = missing_days

    def __repr__(self):
        return f'<Issue {self.code} {self.issue_type}: {self.detail[:50]}>'


class IntegrityReport:
    '''完整性检查报告。'''
    __slots__ = ('total_files', 'total_ok', 'issues', 'earliest', 'latest', 'data_dir', 'quick', 'minute', 'minute_depth_days', 'minute_repair_depth', 'holiday_verify', 'universe', 'short_files', 'short_stocks')
    def __init__(self):
        self.total_files = 0
        self.total_ok = 0
        self.issues: List[IntegrityIssue] = []
        self.earliest = ''
        self.latest = ''
        self.data_dir = ''
        self.quick = False
        self.minute = None  # check_minute 结果 dict
        self.minute_depth_days = 22
        self.minute_repair_depth = 60
        self.holiday_verify = None  # 休市日实测交叉验证结果
        self.universe = None  # download_manifest 顶层覆盖快照
        self.short_files = 0  # 历史深度不足的文件数
        self.short_stocks = []  # 短文件代码（最多保留 200 个）

    @property
    def coverage_stale(self) -> bool:
        """快照的本地数量与当前扫描文件数不一致。"""
        if not self.universe:
            return False
        return int(self.universe.get("local_count", -1)) != self.total_files

    @property
    def coverage_incomplete(self) -> bool:
        """快照可信且覆盖不足 80%。"""
        if not self.universe or self.coverage_stale:
            return False
        return bool(self.universe.get("severe"))

    @property
    def history_incomplete(self) -> bool:
        """短文件超过阈值：需要区间修复。"""
        if self.total_files <= 0:
            return False
        return self.short_files > max(10, int(self.total_files * 0.005))

    @property
    def gaps(self) -> int:
        return sum(1 for i in self.issues if i.issue_type == 'gap')

    @property
    def recent_gaps(self) -> int:
        """可修复的近期断档数：缺口结束日在 _GAP_REPAIR_MAX_AGE_DAYS 天内。

        历史停牌缺口（结束日很久以前）不计入——它们不参与修复，也不应把
        decide() 推向 repair（见 build_repair_plan 的同口径过滤）。
        """
        cutoff = _gap_repair_cutoff()
        return sum(1 for i in self.issues
                   if i.issue_type == 'gap' and i.gap_end and i.gap_end >= cutoff)

    @property
    def suspended_gaps(self) -> int:
        """停牌导致的缺口（含长期停牌）：只报告，不计断档、不参与修复。"""
        return sum(1 for i in self.issues if i.issue_type == 'gap_suspended')

    @property
    def corrupted(self) -> int:
        return sum(1 for i in self.issues if i.issue_type == 'corrupt')

    @property
    def missing(self) -> int:
        return sum(1 for i in self.issues if i.issue_type == 'missing')

    @property
    def affected_stocks(self) -> int:
        return len(set(i.code for i in self.issues))

    @property
    def market_missing_days(self) -> list:
        """聚合出的"全市场缺失日"列表（YYYYMMDD）。"""
        return [i.gap_start for i in self.issues
                if i.issue_type == 'market_missing' and i.gap_start]

    def summary(self) -> str:
        lines = [
            f'扫描目录: {self.data_dir}',
            f'总文件数: {self.total_files}  正常: {self.total_ok}',
            f'断档: {self.gaps}  损坏: {self.corrupted}  缺失: {self.missing}',
            f'影响股票数: {self.affected_stocks}',
        ]
        if self.suspended_gaps:
            lines.append(f'停牌缺口(不计断档): {self.suspended_gaps}')
        if self.short_files:
            lines.append(f'短文件: {self.short_files}（历史不足）')
        mm = self.market_missing_days
        if mm:
            lines.append(f'全市场缺失日: {", ".join(mm)}')
        if self.universe:
            u = self.universe
            local = int(u.get("local_count", 0) or 0)
            source = int(u.get("source_count", 0) or 0)
            pct = float(u.get("coverage_pct", 0) or 0)
            if self.coverage_stale:
                lines.append(
                    "市场覆盖: 上次校准 %d / %d，当前本地 %d（快照已过期）"
                    % (local, source, self.total_files))
            elif not u.get("source_complete", True):
                lines.append(
                    "市场覆盖: 本地 %d / 源端 %d (%.1f%%)，源端名单可能不全，暂不校准"
                    % (local, source, pct))
            else:
                line = "市场覆盖: 本地 %d / 源端 %d (%.1f%%)" % (local, source, pct)
                missing = int(u.get("missing_count", 0) or 0)
                if missing:
                    mb = u.get("missing_by_market") or {}
                    line += "，缺 %d（沪 %d / 深 %d）" % (
                        missing, int(mb.get("sh", 0) or 0), int(mb.get("sz", 0) or 0))
                if u.get("severe"):
                    line += " [本地库疑似不全]"
                lines.append(line)
        else:
            lines.append("市场覆盖: 未校准（完成一次全量/智能下载后生成）")
        if self.minute and self.minute.get("periods"):
            parts = []
            for period, st in sorted(self.minute["periods"].items()):
                gap_cnt = sum(len(v) for v in (st.get("gap_days") or {}).values())
                deep_cnt = sum(len(v) for v in (st.get("deep_gap_days") or {}).values())
                seg = (
                    f'{period}分: 检查{st.get("checked", 0)} '
                    f'缺{len(st.get("missing_codes", []))} 缺口{gap_cnt}')
                if deep_cnt:
                    seg += f' 深缺口{deep_cnt}'
                parts.append(seg)
            lines.append('分钟线: ' + ' | '.join(parts))
        if self.earliest:
            lines.append(f'覆盖范围: {self.earliest} ~ {self.latest}')
        return '\n'.join(lines)


def report_to_dict(rpt):
    """Serialize IntegrityReport for the health ledger cache."""
    return {
        "total_files": rpt.total_files,
        "total_ok": rpt.total_ok,
        "earliest": rpt.earliest,
        "latest": rpt.latest,
        "quick": getattr(rpt, "quick", False),
        "minute": rpt.minute,
        "minute_depth_days": getattr(rpt, "minute_depth_days", 22),
        "minute_repair_depth": getattr(rpt, "minute_repair_depth", 60),
        "holiday_verify": getattr(rpt, "holiday_verify", None),
        "universe": getattr(rpt, "universe", None),
        "short_files": getattr(rpt, "short_files", 0),
        "short_stocks": list(getattr(rpt, "short_stocks", []) or []),
        "issues": [
            {
                "code": i.code,
                "market": i.market,
                "issue_type": i.issue_type,
                "detail": i.detail,
                "gap_start": i.gap_start,
                "gap_end": i.gap_end,
                "missing_days": i.missing_days,
            }
            for i in rpt.issues
        ],
    }


def report_from_dict(data):
    """Rebuild IntegrityReport from health ledger cache."""
    rpt = IntegrityReport()
    rpt.total_files = int(data.get("total_files", 0))
    rpt.total_ok = int(data.get("total_ok", 0))
    rpt.earliest = data.get("earliest", "") or ""
    rpt.latest = data.get("latest", "") or ""
    rpt.quick = bool(data.get("quick", False))
    rpt.minute = data.get("minute")
    rpt.minute_depth_days = int(data.get("minute_depth_days", 22))
    rpt.minute_repair_depth = int(data.get("minute_repair_depth", 60))
    rpt.holiday_verify = data.get("holiday_verify")
    rpt.universe = data.get("universe") or None
    rpt.short_files = int(data.get("short_files", 0) or 0)
    rpt.short_stocks = list(data.get("short_stocks") or [])
    rpt.issues = []
    for item in data.get("issues") or []:
        rpt.issues.append(IntegrityIssue(
            code=item.get("code", ""),
            market=item.get("market", ""),
            issue_type=item.get("issue_type", ""),
            detail=item.get("detail", ""),
            gap_start=item.get("gap_start", ""),
            gap_end=item.get("gap_end", ""),
            missing_days=int(item.get("missing_days", 0)),
        ))
    return rpt


# ── 主引擎 ──

class IntegrityEngine:
    '''数据完整性检查引擎。'''

    def __init__(
        self,
        data_dir: str,
        on_log: Callable[[str], None] = print,
        on_progress: Callable[[int, int], None] = lambda c, t: None,
        holiday_csv: Optional[str] = None,
        stop_event: Optional[threading.Event] = None,
        suspension: Optional[dict] = None,
    ):
        self.data_dir = data_dir
        self.on_log = on_log
        self.on_progress = on_progress
        self._holiday_set: set = self._load_holidays(holiday_csv)
        self._last_report: Optional[IntegrityReport] = None
        self._stop_event = stop_event
        # 停牌清单：None 表示 check() 时懒加载（下载器维护的 suspension_skip.json）
        self._suspension = suspension

    # ── 节假日加载 ──

    def _load_holidays(self, csv_path: Optional[str] = None) -> set:
        '''加载节假日集合：优先 domain/calendar（YYYYMMDD），失败才回退 csv。

        先用实测行情（指数 + 全市场）交叉验证并补齐休市日表，避免把真实休市日
        当成交易日、报出"全市场缺失日"；pytest 环境只读不写。
        '''
        try:
            from engine.holiday_verify import verify_holidays, in_test_env
            self._holiday_verify = verify_holidays(
                self.data_dir, apply=not in_test_env(), on_log=self.on_log)
        except Exception:
            self._holiday_verify = None
        try:
            from domain.calendar import get_holidays
            hols = get_holidays()
            if hols:
                return set(hols)
        except Exception:
            pass
        candidates = []
        if csv_path:
            candidates.append(csv_path)
        candidates.extend([
            os.path.join(self.data_dir, 'holidays.csv'),
            os.path.join(os.path.dirname(self.data_dir), 'data', 'holidays.csv'),
            os.path.join(self.data_dir, 'data', 'holidays.csv'),
        ])
        for p in candidates:
            if os.path.isfile(p):
                try:
                    with open(p, 'r', encoding='utf-8') as f:
                        return set(line.strip().split(',')[0] for line in f if line.strip())
                except Exception:
                    pass
        self.on_log('[integrity] 未找到节假日文件，仅按周末过滤')
        return set()

    def _try_load_suspension(self) -> dict:
        '''懒加载下载器维护的停牌清单；失败返回空（不阻塞检查）。'''
        try:
            from engine.downloader import _load_suspension_list
            return _load_suspension_list(self.data_dir)
        except Exception:
            return {}

    # ── 扫描 ──

    def check(self, stock_codes: Optional[set] = None,
              mode: str = "full") -> IntegrityReport:
        '''
        扫描 data_dir/vipdoc/{sh,sz}/lday/ 下所有 .day 文件，
        检测断档 / 损坏 / 缺失。
        '''
        report = IntegrityReport()
        report.data_dir = self.data_dir
        report.quick = (mode == "quick")

        self.on_log('=' * 50)
        self.on_log('  数据完整性扫描')
        self.on_log('-' * 50)

        # 收集所有 .day 文件
        all_files = []
        for mkt in ('sh', 'sz'):
            lday = os.path.join(self.data_dir, 'vipdoc', mkt, 'lday')
            if not os.path.isdir(lday):
                self.on_log(f'  目录不存在: {lday}')
                continue
            for fname in os.listdir(lday):
                if fname.endswith('.day'):
                    code = _code_from_fname(fname)
                    if _is_local_a_share(mkt, code):
                        all_files.append((code, mkt, os.path.join(lday, fname)))

        total = len(all_files)
        report.total_files = total
        self.on_log(f'  共 {total} 只 A 股数据文件')
        self.on_progress(0, total)

        earliest = '99999999'
        latest = ''
        ok_cnt = 0

        for idx, (code, mkt, fpath) in enumerate(all_files):
            if self._stop_event is not None and self._stop_event.is_set():
                self.on_log('  扫描已中止（用户退出）')
                break
            self.on_progress(idx + 1, total)

            if mode == "quick":
                dates, err = _read_tail_dates(fpath, 60)
            else:
                dates, err = _read_day_dates(fpath)

            if err:
                # 损坏
                report.issues.append(IntegrityIssue(
                    code=code, market=mkt, issue_type='corrupt', detail=err
                ))
                self.on_log(f'  [损坏] {code} {err}')
                continue

            # 正常文件 — 检查断档（停牌覆盖的缺口标 gap_suspended，不参与修复）
            susp = self._suspension
            if susp is None:
                susp = self._try_load_suspension()
            gaps = _detect_gaps(dates, self._holiday_set, suspension=susp, code=code)
            for g in gaps:
                itype = 'gap_suspended' if g.get('suspended') else 'gap'
                detail = f'{g["from"]} -> {g["to"]} (缺 {g["missing_trade_days"]} 交易日)'
                if g.get('long_suspended'):
                    detail += ' [疑似长期停牌]'
                report.issues.append(IntegrityIssue(
                    code=code, market=mkt, issue_type=itype,
                    detail=detail,
                    gap_start=g['gap_start'], gap_end=g['gap_end'],
                    missing_days=g['missing_trade_days'],
                ))

            # 跟踪全局日期范围（quick 只读尾部，earliest 无意义）
            if not report.quick:
                if dates[0] < earliest:
                    earliest = dates[0]
            if dates[-1] > latest:
                latest = dates[-1]

            ok_cnt += 1

        report.earliest = earliest if earliest != '99999999' else ''
        report.latest = latest
        report.total_ok = ok_cnt

        # missing 检测：调用方给出"应有股票集合"（如下载记录）时，缺 .day 文件报 missing
        if stock_codes:
            for code in sorted(stock_codes):
                mkt = _market_sub(code)
                fpath = os.path.join(self.data_dir, 'vipdoc', mkt, 'lday',
                                     f'{mkt}{code}.day')
                if not os.path.isfile(fpath):
                    report.issues.append(IntegrityIssue(
                        code=code, market=mkt, issue_type='missing',
                        detail='缺少 .day 文件'))

        # 全市场异常日聚合：同一缺失日出现在绝大多数股票的 gap 里 →
        # 合并为一条 market_missing，避免数千条重复 gap
        if report.total_files >= 100:
            from collections import Counter
            day_cnt = Counter()
            for iss in report.issues:
                if iss.issue_type == 'gap' and iss.gap_start:
                    day_cnt[iss.gap_start] += 1
            threshold = max(100, int(report.total_files * 0.9))
            agg_days = {d for d, c in day_cnt.items() if c >= threshold}
            if agg_days:
                report.issues = [iss for iss in report.issues
                                 if not (iss.issue_type == 'gap'
                                         and iss.gap_start in agg_days)]
                for d in sorted(agg_days):
                    report.issues.append(IntegrityIssue(
                        code='', market='', issue_type='market_missing',
                        detail=f'{d} 全市场缺失：{day_cnt[d]}/{report.total_files} 只',
                        gap_start=d, gap_end=d, missing_days=0))

        self.on_progress(total, total)
        self.on_log('')
        try:
            from engine.download_manifest import read_universe
            report.universe = read_universe(self.data_dir)
        except Exception:
            report.universe = None
        try:
            from engine.daily_history import scan_short_files
            shorts = scan_short_files(self.data_dir)
            report.short_files = len(shorts)
            report.short_stocks = [s.get("code", "") for s in shorts[:200]]
        except Exception:
            report.short_files = 0
            report.short_stocks = []
        self.on_log(report.summary())
        report.holiday_verify = getattr(self, "_holiday_verify", None)
        self._last_report = report
        return report

    # ── 下载决策 ──

    def decide_download(self, report: Optional[IntegrityReport] = None,
                        target_date: str = "") -> Dict:
        '''依据检查报告给出下载决策：skip / incremental / repair / full。'''
        rpt = report or self._last_report
        if rpt is None:
            return {"action": "full", "reasons": ["无检查报告"], "repair_plan": {}}
        reasons = []
        if not rpt.total_files:
            return {"action": "full", "reasons": ["数据目录为空或不存在"], "repair_plan": {}}
        if rpt.history_incomplete:
            return {"action": "range",
                    "reasons": [f"短文件 {rpt.short_files} 个，历史不足"],
                    "repair_plan": {}}
        if rpt.quick:
            # quick 只扫尾部，看不到中间缺口 → 只给 skip / incremental / full（保守）
            if rpt.corrupted:
                return {"action": "full",
                        "reasons": [f"quick 检测到损坏 {rpt.corrupted}，需完整检查"],
                        "repair_plan": {}}
            if rpt.coverage_incomplete:
                return {"action": "incremental",
                        "reasons": ["市场覆盖不足"],
                        "repair_plan": {}}
            latest = rpt.latest
            if latest and target_date and latest >= target_date and rpt.gaps == 0:
                return {"action": "skip", "reasons": [f"数据已最新 ({latest})"],
                        "repair_plan": {}}
            return {"action": "incremental",
                    "reasons": [f"最新 {latest or '无数据'}，走增量"],
                    "repair_plan": {}}
        if rpt.corrupted or rpt.missing:
            reasons.append(f"损坏 {rpt.corrupted} / 缺失 {rpt.missing}，需修复")
            return {"action": "repair", "reasons": reasons,
                    "repair_plan": self.build_repair_plan(rpt)}
        if rpt.coverage_incomplete:
            reasons.append("市场覆盖不足")
            return {"action": "incremental", "reasons": reasons,
                    "repair_plan": {}}
        if rpt.market_missing_days:
            cutoff = (datetime.now() - timedelta(
                days=_MARKET_MISSING_MAX_AGE_DAYS)).strftime('%Y%m%d')
            recent = [d for d in rpt.market_missing_days if d >= cutoff]
            stale = [d for d in rpt.market_missing_days if d < cutoff]
            if stale:
                self.on_log(
                    '[integrity] 全市场缺失日 %d 个均为 %d 天前的历史日期，疑似日历口径'
                    '问题，不触发全市场重下: %s'
                    % (len(stale), _MARKET_MISSING_MAX_AGE_DAYS, ', '.join(stale[:10])))
            if recent:
                reasons.append(f"全市场缺失日: {', '.join(recent)}，需补")
                plan = self.build_repair_plan(rpt, market_missing_days=recent)
                plan['allow_full_market'] = True
                return {"action": "repair", "reasons": reasons, "repair_plan": plan}
        if rpt.recent_gaps >= 20:
            reasons.append(f"近{_GAP_REPAIR_MAX_AGE_DAYS}天断档 {rpt.recent_gaps} 处，需修复"
                           f"（历史停牌缺口 {rpt.gaps - rpt.recent_gaps} 处只报告不修复）")
            return {"action": "repair", "reasons": reasons,
                    "repair_plan": self.build_repair_plan(rpt)}
        latest = rpt.latest
        if latest and target_date and latest >= target_date:
            if rpt.gaps == 0:
                return {"action": "skip", "reasons": [f"数据已最新 ({latest})"],
                        "repair_plan": {}}
            reasons.append(f"尾部已到 {latest}，剩余断档 {rpt.gaps} 处走增量")
            return {"action": "incremental", "reasons": reasons, "repair_plan": {}}
        if latest:
            reasons.append(f"最新 {latest} < 目标 {target_date}")
            return {"action": "incremental", "reasons": reasons, "repair_plan": {}}
        return {"action": "full", "reasons": ["无本地数据"], "repair_plan": {}}

# ── 修复计划 ──

    def manifest_inconsistencies(self, manifest=None):
        """对照上次下载记录检查本地落盘一致性。

        - 上次 write_errors>0 → 对 ok_codes_sample 逐只复查（缺 .day /
          最新日期落后于记录 date → 命中）
        - 记录声称成功但无抽样可复查 → 整体复查提示
        返回 IntegrityIssue(issue_type='manifest') 列表，Task 6 决定是否重下。
        """
        if manifest is None:
            from engine.download_manifest import read_manifest
            manifest = read_manifest(self.data_dir)
        daily = manifest.get("daily") if isinstance(manifest, dict) else None
        if not daily:
            return []
        issues = []
        write_errors = daily.get("write_errors", 0)
        mdate = daily.get("date", "")
        sample = daily.get("ok_codes_sample") or []
        if write_errors > 0 and sample:
            for code in sample:
                mkt = _market_sub(code)
                fpath = os.path.join(self.data_dir, "vipdoc", mkt, "lday",
                                     f"{mkt}{code}.day")
                if not os.path.isfile(fpath):
                    issues.append(IntegrityIssue(
                        code=code, market=mkt, issue_type="manifest",
                        detail="上次下载记录称成功但本地缺少 .day 文件（写盘异常需复查）"))
                    continue
                if mdate:
                    try:
                        with open(fpath, "rb") as fh:
                            fh.seek(-32, os.SEEK_END)
                            buf = fh.read(32)
                        last = str(_DAY_STRUCT.unpack(buf)[0]) if len(buf) == 32 else ""
                        if last < mdate:
                            issues.append(IntegrityIssue(
                                code=code, market=mkt, issue_type="manifest",
                                detail="上次下载后本地最新 %s < %s（写盘异常需复查）" % (last, mdate)))
                    except Exception:
                        issues.append(IntegrityIssue(
                            code=code, market=mkt, issue_type="manifest",
                            detail="上次下载记录复查读取失败（写盘异常需复查）"))
        elif not sample and daily.get("success", 0) > 0:
            issues.append(IntegrityIssue(
                code="", market="", issue_type="manifest",
                detail="上次下载记录无抽样代码可复查，建议全市场复查"))
        return issues


    # ── 修复计划 ──

    def build_repair_plan(self, report: Optional[IntegrityReport] = None,
                          market_missing_days=None) -> Dict:
        '''
        将检查报告转化为修复计划。
        全市场缺失日默认只补最近 _MARKET_MISSING_MAX_AGE_DAYS 天内的（历史日期多为
        日历口径问题或数据源本身缺该日，全市场重下代价过大），更早的只告警不列入；
        可传 market_missing_days 显式指定允许的日期集合。
        返回: {
            'repair_list': [(code, market, start_date, end_date, reason), ...],
            'total_stocks': int,
        }
        '''
        rpt = report or self._last_report
        if rpt is None:
            return {'repair_list': [], 'total_stocks': 0}

        repair_list = []
        if market_missing_days is not None:
            allowed_days = set(market_missing_days)
        else:
            cutoff = (datetime.now() - timedelta(
                days=_MARKET_MISSING_MAX_AGE_DAYS)).strftime('%Y%m%d')
            allowed_days = {d for d in rpt.market_missing_days if d >= cutoff}
        skipped_market = []
        gap_cutoff = _gap_repair_cutoff()
        skipped_historical_gaps = 0

        for issue in rpt.issues:
            if issue.issue_type == 'gap':
                # 断档：只补缺的区间；历史停牌缺口（结束日很久以前）只报告不修复，
                # 否则会对数千个源端本无数据的历史停牌日发起无效重下。
                if not issue.gap_end or issue.gap_end < gap_cutoff:
                    skipped_historical_gaps += 1
                    continue
                repair_list.append((
                    issue.code, issue.market,
                    issue.gap_start, issue.gap_end,
                    f'断档 ({issue.detail})',
                ))
            elif issue.issue_type == 'market_missing':
                # 全市场缺失日：按日补全市场（code='*' 由执行方展开为全市场下载）
                if issue.gap_start not in allowed_days:
                    skipped_market.append(issue.gap_start)
                    continue
                repair_list.append((
                    '*', '', issue.gap_start, issue.gap_end,
                    f'全市场缺失日 ({issue.detail})',
                ))
            elif issue.issue_type in ('corrupt', 'missing'):
                # 损坏/缺失：全量重下
                repair_list.append((
                    issue.code, issue.market,
                    '20180101', datetime.now().strftime('%Y%m%d'),
                    f'{issue.issue_type} ({issue.detail})',
                ))

        # 有全市场条目时按文件总数计受影响股票，否则按个股数
        has_market = any(code == '*' for code, *_ in repair_list)
        if has_market:
            total_stocks = rpt.total_files
        else:
            total_stocks = len({code for code, *_ in repair_list if code != '*'})
        if skipped_market:
            self.on_log('  跳过历史全市场缺失日（疑似日历口径/数据源缺该日，不做全市场重下）: %s'
                        % ', '.join(sorted(set(skipped_market))[:10]))
        if skipped_historical_gaps:
            self.on_log('  跳过历史断档 %d 处（缺口结束日早于 %s，多为历史临时停牌，源端无数据，只报告不修复）'
                        % (skipped_historical_gaps, gap_cutoff))
        self.on_log(f'\n  修复计划: {len(repair_list)} 项 (涉及 {total_stocks} 只股票)')
        plan = {
            'repair_list': repair_list,
            'total_stocks': total_stocks,
            # 计划里真的列了全市场条目（只能是近期缺失日）才授权全市场重下
            'allow_full_market': bool(has_market),
        }
        # 分钟线修复段（report 带 minute 时）：由 RepairWorker 按序执行
        minute = getattr(rpt, 'minute', None) or {}
        if minute.get("periods"):
            plan['minute'] = {
                'periods': {
                    int(k): {
                        'missing_codes': v.get('missing_codes', []),
                        'gap_days': v.get('gap_days', {}),
                        'deep_gap_days': v.get('deep_gap_days', {}),
                        'price_mismatch_days': v.get('price_mismatch_days', {}),
                    } for k, v in minute['periods'].items()},
                'depth_days': getattr(rpt, 'minute_depth_days', 22),
                'repair_depth': getattr(rpt, 'minute_repair_depth', 60),
            }
        return plan

    # ── 执行修复（调用下载引擎） ──

    def repair(self, plan: Dict, download_engine, recheck: bool = True) -> bool:
        """Execute repair plan using download engine.
        Priority: download_stock_range then _download_one_full then download_full.
        """
        repair_list = plan.get("repair_list", [])
        if not repair_list:
            self.on_log("Nothing to repair")
            return True

        total = len(repair_list)
        self.on_log("\nStart repair %d items..." % total)
        self.on_progress(0, total)

        success = 0
        fail = 0

        for idx, (code, market, start, end, reason) in enumerate(repair_list):
            if self._stop_event is not None and self._stop_event.is_set():
                self.on_log("\n  Repair aborted")
                return False
            self.on_progress(idx + 1, total)
            self.on_log("  [%d/%d] %s %s~%s (%s)" % (idx+1, total, code, start, end, reason))
            try:
                if code == '*':
                    # 全市场缺失日：下载该日全部股票
                    if not plan.get("allow_full_market"):
                        self.on_log("    [skip] 未授权全市场重下（历史全市场缺失日不做全市场补），跳过")
                        continue
                    dl = download_engine.download_full(start, end)
                    result = "ok" if not dl.get("error") else "fail"
                elif hasattr(download_engine, "download_stock_range"):
                    result = download_engine.download_stock_range(code, start, end)
                elif hasattr(download_engine, "_download_one_full"):
                    result = download_engine._download_one_full(code, market, [], start, end)
                else:
                    dl = download_engine.download_full(start, end)
                    result = "ok" if not dl.get("error") else "fail"

                if result in ("ok", "skip"):
                    success += 1
                else:
                    fail += 1
            except Exception as e:
                self.on_log("    Repair exception: %s" % e)
                fail += 1

        self.on_log("\n  Repair done: %d success, %d fail" % (success, fail))
        self.on_progress(total, total)

        if recheck and fail == 0:
            self.on_log("\n--- Recheck ---")
            new_report = self.check()
            return new_report.total_ok >= (new_report.total_files - 1)

        return fail == 0

    def check_minute(self, periods=(1, 15), depth_days=22, sample=200,
                     ref_date: Optional[str] = None, deep_days: int = 60,
                     start_date: Optional[str] = None,
                     end_date: Optional[str] = None) -> dict:
        """分钟线完整性检查：以日线为交易基准。

        返回:
            {"periods": {period: {"checked": n, "missing_codes": [...],
                                  "gap_days": {code: [date, ...]},
                                  "deep_gap_days": {code: [date, ...]}}}}
        - checked: 有分钟数据且已核对日线窗口的股票数
        - missing_codes: 窗口内日线有交易但分钟线无任何数据
        - gap_days: 窗口内日线有交易但分钟线缺的具体交易日（可补）
        - deep_gap_days: 窗口外（早于窗口起点）且在 deep_days 范围内的缺口
        """
        from data.minute_store import (MINUTE_PERIODS, minute_path,
                                       read_minute_file, minute_ts_date,
                                       MINUTE_STRUCT)
        from domain.calendar import is_trade_day

        if start_date and end_date:
            s = datetime.strptime(start_date, "%Y%m%d")
            e = datetime.strptime(end_date, "%Y%m%d")
            if s > e:
                s, e = e, s
            trade_days = []
            d = s
            while d <= e:
                if is_trade_day(d):
                    trade_days.append(d.strftime("%Y%m%d"))
                d += timedelta(days=1)
            trade_days = sorted(trade_days)
            window_start = trade_days[0] if trade_days else start_date
            deep_set = set()
        else:
            ref = datetime.strptime(ref_date, "%Y%m%d") if ref_date else datetime.now()
            trade_days = []
            d = ref
            while len(trade_days) < depth_days:
                if is_trade_day(d):
                    trade_days.append(d.strftime("%Y%m%d"))
                d -= timedelta(days=1)
            trade_days = sorted(trade_days)
            window_start = trade_days[0] if trade_days else "99999999"

            # 深缺口检测范围：窗口起点往前 deep_days 个交易日
            deep_trade = []
            d = datetime.strptime(window_start, "%Y%m%d") - timedelta(days=1)
            while len(deep_trade) < deep_days:
                if is_trade_day(d):
                    deep_trade.append(d.strftime("%Y%m%d"))
                d -= timedelta(days=1)
            deep_set = set(deep_trade)

        # 候选股票 = 日线 .day 文件（日线是交易基准）
        candidates = []
        for mkt in ("sh", "sz"):
            lday = os.path.join(self.data_dir, "vipdoc", mkt, "lday")
            if not os.path.isdir(lday):
                continue
            for fn in os.listdir(lday):
                if not fn.endswith(".day"):
                    continue
                code = fn[2:8] if fn[:2] in ("sh", "sz") else fn[:6]
                if _is_local_a_share(mkt, code):
                    candidates.append((mkt, code))
        candidates.sort()
        if sample and len(candidates) > sample:
            step = max(1, len(candidates) // sample)
            candidates = candidates[::step]

        # 日线尾部缓存（跨周期复用，避免重复读盘）：code -> (dates, closes)
        day_cache = {}
        tail_n = max(150, len(trade_days) + max(deep_days, 0) + 10)

        result = {}
        total_codes = len(candidates)
        log_step = max(total_codes // 10, 1)
        for period in periods:
            subdir, ext = MINUTE_PERIODS[period]
            checked = 0
            missing_codes = []
            gap_days = {}
            deep_gap_days = {}
            price_mismatch_days = {}
            for idx, (mkt, code) in enumerate(candidates):
                if idx % log_step == 0:
                    # 规划阶段心跳：全市场读盘（实测 ~10 分钟）期间无回调，
                    # 会被看门狗按「无活动」降级/中止，这里按 10% 步进报进度。
                    self.on_progress(idx, total_codes)
                    if idx:
                        self.on_log(f"[分钟] 缺口检查（{period}分）{idx}/{total_codes}")
                if self._stop_event is not None and self._stop_event.is_set():
                    break
                if code not in day_cache:
                    day_fpath = os.path.join(self.data_dir, "vipdoc", mkt, "lday",
                                             f"{mkt}{code}.day")
                    day_dates, _err = _read_tail_dates(day_fpath, tail_n)
                    day_closes, _close_err = _read_tail_closes(day_fpath, tail_n)
                    day_cache[code] = (day_dates or [], day_closes or {})
                day_dates, day_closes = day_cache[code]
                day_set = set(day_dates)
                if not day_set:
                    continue
                if not any(td in day_set for td in trade_days):
                    continue  # 窗口内日线无交易→不查
                recs = read_minute_file(minute_path(self.data_dir, code, period))
                if not recs:
                    missing_codes.append(code)
                    continue
                have = {minute_ts_date(ts).replace("-", "") for ts in recs}
                minute_close_by_date = {}
                for ts in sorted(recs.keys()):
                    day = minute_ts_date(ts).replace("-", "")
                    minute_close_by_date[day] = float(MINUTE_STRUCT.unpack(recs[ts])[4])
                missing = [td for td in trade_days
                           if td in day_set and td not in have]
                if missing:
                    gap_days[code] = missing
                deep = [td for td in sorted(day_set)
                        if td < window_start and td in deep_set and td not in have]
                if deep:
                    deep_gap_days[code] = deep
                mismatches = []
                for td in trade_days:
                    day_close = day_closes.get(td)
                    minute_close = minute_close_by_date.get(td)
                    if (day_close and minute_close and day_close > 0 and minute_close > 0
                            and abs(minute_close / day_close - 1.0) > _MINUTE_PRICE_DEVIATION):
                        mismatches.append(td)
                if mismatches:
                    price_mismatch_days[code] = mismatches
                checked += 1
            if self._stop_event is not None and self._stop_event.is_set():
                self.on_log(f"[分钟] 缺口检查（{period}分）被中断")
            else:
                self.on_progress(total_codes, total_codes)
                self.on_log(f"[分钟] 缺口检查（{period}分）完成 {total_codes} 只")
            result[period] = {
                "checked": checked,
                "missing_codes": missing_codes,
                "gap_days": gap_days,
                "deep_gap_days": deep_gap_days,
                "price_mismatch_days": price_mismatch_days,
            }
        return {"periods": result}

    # ── 快速验证（不含断档检测） ──

    def quick_validate(self, target_date: str) -> dict:
        '''快速检查数据是否覆盖到目标日（只扫最新日期）。'''
        total = 0
        behind = 0
        latest = ''
        for mkt in ('sh', 'sz'):
            lday = os.path.join(self.data_dir, 'vipdoc', mkt, 'lday')
            if not os.path.isdir(lday):
                continue
            for fname in os.listdir(lday):
                if not fname.endswith('.day'):
                    continue
                code = _code_from_fname(fname)
                if not _is_local_a_share(mkt, code):
                    continue
                total += 1
                fpath = os.path.join(lday, fname)
                try:
                    with open(fpath, 'rb') as fh:
                        fh.seek(-32, os.SEEK_END)
                        buf = fh.read(32)
                        if len(buf) == 32:
                            lt = str(_DAY_STRUCT.unpack(buf)[0])
                            if lt > latest:
                                latest = lt
                            if lt < target_date:
                                behind += 1
                except Exception as e:
                    self.on_log(f"[Integrity] Data scan: {e}")
        return {
            'ok': latest >= target_date if latest else False,
            'total': total,
            'behind': behind,
            'latest': latest or '无数据',
            'target': target_date,
        }


# ── Qt 包装器（供 DataDialog 使用） ──

try:
    from PyQt5.QtCore import QThread, pyqtSignal

    class _SafeWorkerBase(QThread):
        """与 ui/safe_worker.SafeWorker 等价的基类：run() 兆未捕获异常，子类实现 _run()。

        为避免 engine 向 ui 包反向导入引发循环（ui/__init__ 会加载 main_window），
        在本模块内内联等价实现，不依赖 ui.safe_worker 模块。
        """
        sig_error = pyqtSignal(str)

        def run(self):
            try:
                self._run()
            except Exception as e:
                try:
                    self.sig_error.emit(str(e))
                except Exception:
                    pass

    class IntegrityWorker(_SafeWorkerBase):
        '''Qt 线程包装器，扫描 .day 文件不会阻塞 UI。'''

        sig_progress = pyqtSignal(int, int)   # cur, total
        sig_log = pyqtSignal(str)
        sig_finished = pyqtSignal(object)     # IntegrityReport

        def __init__(self, data_dir: str, parent=None, minute_depth_days: int = 22,
                     minute_periods=(1, 15)):
            super().__init__(parent)
            self.data_dir = data_dir
            self.minute_depth_days = minute_depth_days
            self.minute_periods = tuple(minute_periods or (1,))
            self._engine: Optional[IntegrityEngine] = None
            self._stop = threading.Event()

        def abort(self):
            self._stop.set()
            if self._engine is not None:
                try:
                    self._engine._stop_event = self._stop
                except Exception:
                    pass

        def _run(self):
            self._engine = IntegrityEngine(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit(m),
                on_progress=lambda c, t: self.sig_progress.emit(c, t),
                stop_event=self._stop,
            )
            report = self._engine.check()
            report.minute_depth_days = self.minute_depth_days
            # 附上分钟线检查结果（日线为交易基准，只查已下载周期）
            try:
                repair_depth = self._read_repair_depth()
                report.minute_repair_depth = repair_depth
                report.minute = self._engine.check_minute(
                    periods=self.minute_periods, depth_days=self.minute_depth_days,
                    sample=200, deep_days=repair_depth)
            except Exception:
                report.minute = None
            self._save_full_audit(report)
            self.sig_finished.emit(report)

        def _save_full_audit(self, report) -> None:
            """把 full 审查结果写入健康台账。"""
            try:
                from engine.data_health import save_audit
                save_audit(self.data_dir, report, mode="full")
            except Exception:
                pass

        def _read_repair_depth(self) -> int:
            """读取分钟线深缺口重拉深度（task/minute_download/repair_depth，默认 60）。"""
            try:
                from PyQt5.QtCore import QSettings
                from engine.app_settings import INI_FORMAT, INI_PATH
                val = QSettings(INI_PATH, INI_FORMAT).value(
                    "task/minute_download/repair_depth", 60)
                return max(1, int(val or 60))
            except Exception:
                return 60

except ImportError:
    IntegrityWorker = None  # type: ignore
    _SafeWorkerBase = None  # type: ignore

if _SafeWorkerBase is not None:

    class RepairWorker(_SafeWorkerBase):
        """Qt thread wrapper for IntegrityEngine.repair().
        Runs repair plan against a DownloadEngine in background.
        """
        sig_progress = pyqtSignal(int, int)
        sig_log = pyqtSignal(str)
        sig_finished = pyqtSignal(bool, str)  # success, summary

        def __init__(self, data_dir: str, plan: dict, parent=None):
            super().__init__(parent)
            self.data_dir = data_dir
            self.plan = plan
            self._stop = threading.Event()
            self._engine = None
            self._integrity = None

        def abort(self):
            self._stop.set()
            if self._engine is not None:
                try:
                    self._engine.abort()
                except Exception:
                    pass

        def _run(self):
            from engine.downloader import DownloadEngine, try_acquire_download, release_download
            if not try_acquire_download():
                self.sig_log.emit("[修复] 已有下载在进行，本次跳过")
                self.sig_finished.emit(False, "已有下载在进行，本次跳过")
                return
            ie = IntegrityEngine(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit(m),
                on_progress=lambda c, t: self.sig_progress.emit(c, t),
                stop_event=self._stop,
            )
            dl_engine = DownloadEngine(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit("[Download] " + m),
                on_progress=lambda c, t: None,
            )
            self._integrity = ie
            self._engine = dl_engine
            try:
                ok = ie.repair(self.plan, dl_engine, recheck=False)
                # 分钟线定点补缺（计划带 minute 段时，日线修复后按序执行）
                minute_ok = self._repair_minute()
                if self._stop.is_set():
                    self.sig_finished.emit(False, "Repair aborted")
                elif ok and minute_ok:
                    # 日线复验（与旧行为一致，修复全部成功才复验）
                    self.sig_log.emit("\n--- Recheck ---")
                    new_report = ie.check()
                    ok = new_report.total_ok >= (new_report.total_files - 1)
                    self.sig_finished.emit(ok, "Repair completed successfully" if ok else "Repair completed with failures")
                else:
                    self.sig_finished.emit(False, "Repair completed with failures")
            except Exception as e:
                self.sig_finished.emit(False, "Repair exception: " + str(e))
            finally:
                release_download()

        def _repair_minute(self) -> bool:
            """计划内分钟线补缺（MinuteDownloader.repair，无此段则直接过）。"""
            minute = self.plan.get("minute") or {}
            periods = minute.get("periods") or {}
            if not periods:
                return True
            try:
                from engine.minute_downloader import MinuteDownloader
                self.sig_log.emit("[修复] 开始分钟线定点补缺...")
                md = MinuteDownloader(
                    self.data_dir,
                    on_log=lambda m: self.sig_log.emit(m),
                    on_progress=lambda c, t: self.sig_progress.emit(c, t))
                specs = {}
                for period, st in periods.items():
                    codes = list((st.get("gap_days") or {}).keys())
                    codes += list(st.get("missing_codes") or [])
                    codes = list(dict.fromkeys(codes))
                    deep_codes = [c for c in (st.get("deep_gap_days") or {}).keys()
                                  if c not in codes]
                    specs[int(period)] = {
                        "codes": codes,
                        "deep_codes": deep_codes,
                        "mismatch_dates": st.get("price_mismatch_days") or {},
                    }
                mres = md.repair(
                    specs, depth_days=minute.get("depth_days", 22),
                    repair_depth=minute.get("repair_depth", 60))
                all_ok = True
                for period, st in (mres.get("periods") or {}).items():
                    self.sig_log.emit(
                        f"[修复] {period}分: 成功 {st['ok']} 不变 {st['unchanged']} 失败 {st['fail']}")
                    if st.get("fail", 0):
                        all_ok = False
                return all_ok
            except Exception as e:
                self.sig_log.emit(f"[修复] 分钟线补缺异常: {e}")
                return False

else:
    RepairWorker = None  # type: ignore
