# -*- coding: utf-8 -*-
"""涨跌停价与涨跌停判定的**唯一权威实现**（口径收口模块）。

【模块定位】与 ``domain/calendar.py``（交易日口径）同类：把「涨跌停口径」从散落的 6 处实现
收口到一处，避免各处阈值再次分叉。调用方分两类：

1. 策略侧（``strategies/**`` 5 个文件）与 ``engine/rule_backtester.py``：
   默认 ``tol=DEFAULT_TOL``，与收口前的旧实现**逐位一致**（含浮点最后一位），行为零变化；
2. 贪恐指数 V2（``engine/emotion/``）：用 ``get_limit_pct()`` + ``limit_price()`` + ``is_sealed()``
   统计「真实涨停家数」，**不用**旧口径里的宽松容差。

【旧实现到底是什么口径】旧代码是 ``close / prev >= lv - 0.005``，``lv`` 硬编码为
1.095 / 1.195 / 1.295 —— 这个常量自身已把真实涨跌幅 10% / 20% / 30% 放宽了 0.005，
再显式减 0.005，所以**等效阈值是 9.0% / 19.0% / 29.0%**（不是 9.5%/19.5%/29.5%）。
本模块把这一层如实记录为 ``_LEVEL_BY_PCT``（带余量的板级常量）+ ``DEFAULT_TOL``（显式那段 0.005）。

【为什么必须用字面常量表、不能写成 ``1 + pct - 0.005``】浮点最后一位不同：
``1.195 - 0.005`` 与 ``1.0 + 0.20 - 0.005`` 相差 1 个 ULP（前者更大），
会让「正好 +19.00%」这类临界值在两个口径下得出相反结论。收口目的之一是行为不变，
所以这里用实测相等的字面常量。

【禁止顺手收紧】收紧/放宽阈值都会直接改变选股结果（9.0%~10% 这一段是真实存在的判定差异），
属「口径变更」，必须单独立项、单独评估，不得夹带在收口重构里。

【ST】主板 ST 实际涨跌幅是 5%，旧实现完全没有这个分支。本模块支持 ``name`` 入参
（缺省空串 = 非 ST）；策略侧不传 name → 行为与旧实现一字不差，贪恐统计传 name 以算准涨停家数。
注意创业板/科创板的 ST **仍按 20%**（注册制后不降幅）。

【无涨跌幅限制期】主板/创业板/科创板上市后前 5 个交易日不设涨跌幅限制。
本模块不做「上市天数」判断（那需要行情数据），由调用方传 ``unlimited=True`` 表达；
本模块保持纯函数、无 IO、无配置依赖。
"""

from decimal import Decimal
from decimal import ROUND_HALF_UP


# ── 板块 ────────────────────────────────────────────────────────────────────
BOARD_MAIN = "主板"
BOARD_GEM = "创业板"
BOARD_STAR = "科创板"
BOARD_BSE = "北交所"

# ── 涨跌幅（真实口径：算涨停价、统计真实涨停家数用）─────────────────────────
LIMIT_PCT = {
    BOARD_MAIN: 0.10,
    BOARD_GEM: 0.20,
    BOARD_STAR: 0.20,
    BOARD_BSE: 0.30,
}
# ST 专用：仅主板降为 5%，创业板/科创板/北交所不变
ST_LIMIT_PCT = dict(LIMIT_PCT, **{BOARD_MAIN: 0.05})

# ── 旧口径板级常量与容差（逐位等价，勿改数值/勿化简写法）───────────────────
# 值 = 真实涨跌幅 + 0.005 的旧写法结果（字面量，见模块 docstring 的浮点说明）
_LEVEL_BY_PCT = {
    0.05: 1.045,     # ST 主板（旧实现无此分支，这里按同一余量规则延伸）
    0.10: 1.095,
    0.20: 1.195,
    0.30: 1.295,
}
DEFAULT_TOL = 0.005      # 旧实现里显式那一段：``lv - 0.005``
TICK = 0.01              # A 股最小价格变动
EPS = 1e-9               # 浮点比较容差（收盘价/涨停价都是 2 位小数，1e-9 足够且不会误判）


def board_of(code: str) -> str:
    """按代码前缀判板块。

    前缀与旧实现完全一致（30/68 → 创业板·科创板，4/8 → 北交所，其余 → 主板），
    **不要新增前缀**（如北交所新码段 920）：那会改变现有选股结果，属口径变更，须单独立项。
    """
    code = str(code or "")
    if code.startswith("30"):
        return BOARD_GEM
    if code.startswith("68"):
        return BOARD_STAR
    if code.startswith(("4", "8")):
        return BOARD_BSE
    return BOARD_MAIN


def is_st_name(name: str) -> bool:
    """名称是否带 ST/*ST 等风险标识（只做 ``ST in name``，与扫描侧过滤口径一致）。"""
    return "ST" in str(name or "").upper()


def get_limit_pct(code: str, name: str = "", board: str = "", unlimited: bool = False) -> float:
    """返回该股票当日涨跌幅比例（0.10 / 0.20 / 0.30 / 0.05；无涨跌幅限制期为 0.0）。"""
    if unlimited:
        return 0.0
    bd = board or board_of(code)
    if is_st_name(name):
        return ST_LIMIT_PCT.get(bd, LIMIT_PCT[BOARD_MAIN])
    return LIMIT_PCT.get(bd, LIMIT_PCT[BOARD_MAIN])


def limit_price(prev_close: float, pct: float) -> float:
    """按前收盘价算涨/跌停价：``prev_close * (1 + pct)``，四舍五入到分（tick = 0.01）。

    pct 带符号：涨停传 ``+0.10``，跌停传 ``-0.10``；``pct = 0``（无限制期）返回 0.0 表示无涨停价。
    交易所口径就是「乘完取整到 0.01」，所以用 Decimal 做 ROUND_HALF_UP，
    避免 Python ``round()`` 的银行家舍入在 x.xx5 处少一分。
    """
    if prev_close is None or prev_close <= 0 or not pct:
        return 0.0
    # float() 先归一化：调用方常直接传 numpy 标量（np.float64），
    # 它的 repr 是 "np.float64(10.0)"，直接喂 Decimal 会 ConversionSyntax。
    raw = Decimal(repr(float(prev_close) * (1.0 + float(pct))))
    return float(raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def up_threshold(pct: float, tol: float = DEFAULT_TOL) -> float:
    """涨停判定的比例阈值（内部/测试用）：``LEVEL - tol``，LEVEL 为旧口径板级常量。

    ``tol=DEFAULT_TOL``（0.005）→ 主板 1.090 / 创业·科创 1.190 / 北交所 1.290，与旧实现逐位一致。
    ``tol=0`` 会退化成 9.5%/19.5%/29.5% 的「半档」口径，**不要用于最终判定**；
    真实涨停判定请用 ``limit_price()`` + ``is_sealed()``。
    """
    return _LEVEL_BY_PCT.get(pct, 1.0 + pct - DEFAULT_TOL) - tol


def down_threshold(pct: float, tol: float = DEFAULT_TOL) -> float:
    """跌停判定的比例阈值（同上，逐位等价于旧实现 ``(2.0 - lv) + 0.005``）。"""
    return (2.0 - _LEVEL_BY_PCT.get(pct, 1.0 + pct - DEFAULT_TOL)) + tol


def is_limit_up(code: str, prev_close: float, close: float, name: str = "",
                board: str = "", tol: float = DEFAULT_TOL, unlimited: bool = False) -> bool:
    """是否涨停（比例口径，默认含历史宽松容差，与收口前旧实现逐位一致）。"""
    if unlimited or not prev_close or prev_close <= 0 or close is None:
        return False
    pct = get_limit_pct(code, name, board, unlimited)
    if pct <= 0:
        return False
    return close / prev_close >= up_threshold(pct, tol)


def is_limit_down(code: str, prev_close: float, close: float, name: str = "",
                  board: str = "", tol: float = DEFAULT_TOL, unlimited: bool = False) -> bool:
    """是否跌停（比例口径，默认含历史宽松容差，与收口前旧实现逐位一致）。"""
    if unlimited or not prev_close or prev_close <= 0 or close is None:
        return False
    pct = get_limit_pct(code, name, board, unlimited)
    if pct <= 0:
        return False
    return close / prev_close <= down_threshold(pct, tol)


def is_touched_up(high: float, limit_px: float) -> bool:
    """盘中是否触及涨停（最高价 >= 涨停价）。日线口径只能近似「触板」。"""
    if not high or not limit_px:
        return False
    return high >= limit_px - EPS


def is_sealed(close: float, limit_px: float) -> bool:
    """收盘是否封板（收盘价 >= 涨停价）。日线口径下「封板」即收盘价等于涨停价。"""
    if not close or not limit_px:
        return False
    return close >= limit_px - EPS