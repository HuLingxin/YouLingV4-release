# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""贪恐指数 V2 的全部可调参数。

为什么集中放一个文件：本模块是「可能回调」的实验特性，权重/阈值/窗口都可能反复调整，
集中一处便于整体对照与回滚（改口径只动这一个文件，不动算法代码）。
"""

# ── 模块标识 ────────────────────────────────────────────────────────────────
# 用于缓存键与产物标注：算法语义变化时请一并改动，避免新旧结果混算。
MODULE_TAG = "emotion-v2"

# ── 滚动窗口 ────────────────────────────────────────────────────────────────
WINDOW_DAYS = 500        # 分位窗口：≈2 年交易日，覆盖更多牛熊阶段（决策 D5）
MIN_PERIODS = 120        # 分位最少样本数：不足则输出 NaN（按同比例 500*24% 设定）
PREHEAT_DAYS = MIN_PERIODS   # 抽取时需要预热的额外交易日数（窗口外的前置样本）

# ── 标准化 ──────────────────────────────────────────────────────────────────
WINSOR_LOWER = 0.025     # 扩张窗口裁剪下分位
WINSOR_UPPER = 0.975     # 扩张窗口裁剪上分位

# ── 平滑 ────────────────────────────────────────────────────────────────────
EMA_SPAN = 3             # EMA(span=3, adjust=False)，alpha=0.5
# 旧口径（engine/fear_greed.py 的 3 日定点权重），仅用于分布报告的对照，不参与正式合成
LEGACY_SMOOTH_WEIGHTS = (0.5, 0.3, 0.2)

# ── 因子权重（和必须为 1.00；缺失因子会对其余权重重新归一化）────────────────
FACTOR_WEIGHTS = {
    "breadth": 0.18,
    "limit": 0.16,
    "momentum": 0.14,
    "risk_appetite": 0.12,
    "high_low": 0.10,
    "activity": 0.10,
    "volume_breadth": 0.10,
    "volatility": 0.10,
}

# 核心因子全集：confidence 的分母；缺失计入 NaN 并降低 confidence。
CORE_FACTORS = (
    "breadth", "limit", "momentum", "risk_appetite",
    "high_low", "activity", "volume_breadth", "volatility",
)

# 一期内可算出的因子（其余保持 NaN，并把 cycle_reliable 置 False）。
PHASE1_FACTORS = (
    "breadth", "momentum", "high_low", "activity", "volume_breadth", "volatility",
)

# ── 因子内部参数 ────────────────────────────────────────────────────────────
MOMENTUM_WINDOWS = ((5, 0.25), (20, 0.50), (60, 0.25))   # (交易日, 权重)
HIGH_LOW_LOOKBACK = 20      # 新高/新低回看天数
VOL_LOOKBACK = 20           # 波动率回看天数
ANNUALIZE_DAYS = 250        # 年化因子（与 WINDOW_DAYS 是两个独立概念，勿混）
INDEX_CODE = "000001"       # 上证指数（波动率用）
# 三期已接线：RiskAppetite = 小盘 N 日收益 − 大盘 N 日收益（小数口径，与 momentum 一致）。
# 两只指数随上证指数一起由一键维护 / 启动自检补全（engine/downloader.EXTRA_INDEX_SYMBOLS）；
# 本地缺文件时该因子**保持 NaN**、不填 0（缺失必须可见，见 §4.7）。
SMALL_CAP_INDEX = "000852"  # 中证1000（三期 RiskAppetite 用）
LARGE_CAP_INDEX = "000300"  # 沪深300（三期 RiskAppetite 用）
RISK_APPETITE_WINDOW = 20   # 小盘/大盘收益差的天数（raw 键名里的 20 即指它）

# 因子名 → 原始量键名。两者不同名时必须在此登记，否则合成时取不到原始值（曾因此把波动率算成缺失）。
RAW_KEYS = {
    "volatility": "vol20",
}

# 反向因子：原始量越大代表越「恐惧」，合成前需要取反（score = 100 - pct）。
# 目前只有波动率：波动越高 → 情绪越差。
INVERT_FACTORS = ("volatility",)

# ── 二期：复合因子（一个因子由多个原始量各自标准化后加权合成）────────────────
# 结构：因子名 -> ((raw 键, 子权重, 是否取反), ...)；子权重之和必须为 1.00。
# 为什么要复合：Limit 不是一个原始量——涨跌停家数差（limit_balance）、封板率（seal_rate）、
# 炸板率（break_rate）各自都有情绪含义，但必须作为**一个**因子参与总分与 confidence，
# 所以在 engine._snapshots 里先算子项分位再加权（normalizer 保持纯单列，不动）。
# 注意：日线口径下 break_rate = 1 - seal_rate（互补），故实际权重折算为
# 0.45 × limit_balance + 0.55 × seal_rate；保留第三项是为了三期换成分钟级“真炸板率”
# 时不需要改结构（见 docs/plan-emotion-index.md §5.2.4）。
COMPOSITE_FACTORS = {
    "limit": (
        ("limit_balance", 0.45, False),
        ("seal_rate", 0.30, False),
        ("break_rate", 0.25, True),
    ),
}

# 二期新增可算因子（RiskAppetite 仍待三期）
PHASE2_FACTORS = ("limit",)

# 三期新增可算因子：上线后 CORE_FACTORS 8 个全部可算，confidence 上限 = 1.0。
PHASE3_FACTORS = ("risk_appetite",)

# 无涨跌幅限制期：主板/创业板/科创板上市后前 5 个交易日不设涨跌幅。
# 本地日线不足此根数的股票不进涨跌停统计（否则会把新股首日 +200% 当成“涨停”）。
NEW_LISTING_MIN_BARS = 6

# ── 情绪等级（上界左闭右开；最后一档含 100）────────────────────────────────
LEVEL_BANDS = (
    (0.0, 15.0, "极度恐慌"),
    (15.0, 30.0, "恐慌"),
    (30.0, 42.0, "偏恐慌"),
    (42.0, 58.0, "中性"),
    (58.0, 70.0, "偏贪婪"),
    (70.0, 85.0, "贪婪"),
    (85.0, 100.01, "极度贪婪"),
)

# ── 情绪趋势（按 delta_3d 判定）
# 边界口径：区间左闭右开 → +3 归「上升」、-3 归「下降」，横盘实际是 (-3, +3)；
# ±8 同理归入「强势上升 / 快速下降」。─────────────────────────────────────────────
TREND_STRONG_UP = 8.0     # >= +8 强势上升
TREND_UP = 3.0            # +3 ~ +8 上升
TREND_FLAT = 3.0          # -3 ~ +3 横盘
TREND_DOWN = -3.0         # -8 ~ -3 下降
TREND_STRONG_DOWN = -8.0  # <= -8 快速下降

# ── 情绪周期 ────────────────────────────────────────────────────────────────
CYCLE_ICE_SCORE = 20.0        # 冰点：score <= 20
CYCLE_ICE_LIMIT = 25.0        #       且 Limit <= 25
CYCLE_ICE_BREADTH = 25.0      #       且 Breadth <= 25
CYCLE_REPAIR_SCORE = 35.0     # 修复：score <= 35
CYCLE_REPAIR_DELTA3 = 5.0     #       且 delta_3d >= +5
CYCLE_FERMENT_LO = 35.0       # 发酵：35 < score <= 60
CYCLE_FERMENT_HI = 60.0       #       且 delta_3d > 0
CYCLE_CLIMAX_SCORE = 78.0     # 高潮：score >= 78
CYCLE_CLIMAX_LIMIT = 75.0     #       且 Limit >= 75
CYCLE_CLIMAX_BREADTH = 75.0   #       且 Breadth >= 75
CYCLE_EBBS_PREV_SCORE = 70.0  # 退潮：前一日 score >= 70
CYCLE_EBBS_DELTA3 = -8.0      #       且 delta_3d <= -8

# ── 指数与情绪背离 ──────────────────────────────────────────────────────────
# 都是「门槛」：指数涨跌幅（%）与 score 变化（分）的绝对值要同时超过才判定背离。
DIVERGENCE_INDEX_THRESHOLD = 0.5   # 指数涨跌门槛（%）
DIVERGENCE_SCORE_THRESHOLD = 3.0   # score 变化门槛（分）

# ── 数据质量 ────────────────────────────────────────────────────────────────
MIN_DATES_ACTIVE = 200   # 交易日历下限：当日有数据的股票数低于此值，视为非交易日/数据缺失日，不产出行
MIN_ACTIVE = 1000        # 可靠性门槛：当日有效股票数低于此值仍出数，但标 unreliable（便于回放观察）
XDXR_MISSING_RATIO = 0.05  # 复权因子缓存缺失比例上限；超过则该日标 unreliable

# ── 存储路径（相对项目根）──────────────────────────────────────────────────
DATA_SUBDIR = "emotion"
FEATURES_SUBDIR = "features"
SERIES_FILENAME = "series.jsonl"
LATEST_FILENAME = "latest.json"
INTRADAY_FILENAME = "intraday.json"     # 盘中当日快照（不写 series.jsonl，见 intraday.py）
CACHE_FILENAME = "cache.json"
DIST_REPORT_FILENAME = "dist_report.md"

# ── 默认抽取规模 ────────────────────────────────────────────────────────────
# 每只股票需要预热的根数：窗口 + 预热 + 一点余量，保证回放区间起点也有足够历史。
DEFAULT_BARS = WINDOW_DAYS + PREHEAT_DAYS + 20

# ── 盘中口径（A 方案，2026-09-21）───────────────────────────────────────────
# 当日 bar 由实时行情拼、历史 raw 接 series.jsonl，折算系数见 intraday.session_fraction。
INTRADAY_BARS = 75        # 盘中读本地日线的根数：60 日动量 + 余量
INTRADAY_DATES = 70       # 参与计算的日期轴长度（含当日）
INTRADAY_MIN_ACTIVE = 800  # 当日有效实时价下限：低于此不出盘中值（防半截行情）
INTRADAY_TTL_S = 180.0    # 盘中缓存有效期（推送最多容忍 3 分钟前的快照）
INTRADAY_WAIT_S = 4.0     # 推送最多等几秒（语义同 V1 LiveIndexCache 的硬保证）
# 单个实时行情来源的等待上限：全市场 5154 只实测 Mootdx 4.69s / PyTdx 4.17s。
# **不要**沿用 V1 的 REALTIME_BUDGET_S=3.0 —— 那个预算下这条链每次都超时，
# 盘中永远拿不到实时行情（见 ui/main_window.py::_fetch_emotion_quotes）。
INTRADAY_QUOTES_BUDGET_S = 20.0
# 成交额折算倍数上限：开盘一小时按线性外推会把 09:35 的累计额放大 48 倍，
# 那种值比不折算还离谱，所以封顶（封顶时 meta.scale_capped=True，可见）。
INTRADAY_MAX_SCALE = 4.0

# ── 短周期情绪（二期，此处先固化权重便于一处可查）─────────────────────────
SHORT_TERM_WEIGHTS = {
    "limit_up": 0.15,
    "limit_down_inverse": 0.10,
    "seal_rate": 0.15,
    "yesterday_limit_up_premium": 0.20,
    "first_board_to_second": 0.15,
    "max_board": 0.10,
    "high_level_risk": 0.15,
}
# 短线情绪子项 → raw 键（raw 由 features.py 单遍算出）；子项**只输出、不并入 score**。
SHORT_TERM_RAW_KEYS = {
    "limit_up": "limit_up_cnt",
    "limit_down_inverse": "limit_down_cnt",
    "seal_rate": "seal_rate",
    "yesterday_limit_up_premium": "st_lu_prev_ret",
    "first_board_to_second": "st_first_board_ratio",
    "max_board": "st_max_board",
    "high_level_risk": "st_high_level_ret",
}

# 取反的子项（原始量越大 = 情绪越差）
SHORT_TERM_INVERT = ("limit_down_inverse",)
