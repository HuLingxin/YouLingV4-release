# -*- coding: utf-8 -*-
"""概念板块追踪 · 配置与常量（【特殊备注：可回滚·概念追踪】）。"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Tuple

from config import DATA_DIR

# ── 落盘路径（与 data/emotion/ 同口径：运行期产物，不提交）────────────────────
CONCEPT_DIR = DATA_DIR / "concept"
BOARDS_FILE = CONCEPT_DIR / "boards.json"                    # 主缓存：目录 + 成分 + 来源 + 时间
# 随包兜底快照（异机无 QMT / 无 key 时唯一能拿到的板块目录 + 成分）：
# **必须放 data/ 根目录**（与 turnover_industry_fallback.json 并列）。放 CONCEPT_DIR 里
# 会被 .gitignore 的 data/concept/ 整目录挡掉，发布包里根本没有，异机连板块目录都建不起来。
BOARDS_FALLBACK_FILE = DATA_DIR / "concept_boards_fallback.json"
DAYS_SUBDIR = "days"                                         # 单日全板块文件 {YYYYMMDD}.json
INTRADAY_FILENAME = "intraday.json"                          # 当日盘中快照（半日口径，隔离存放）
CHANGES_FILE = CONCEPT_DIR / "constituent_changes.jsonl"     # 成分变更流水
STAMP_FILE = CONCEPT_DIR / "refreshed.json"                  # 各类刷新上一次完成时间

# ── 官方数据源（同花顺 Fuyao）────────────────────────────────────────────────
FUYAO_BASE_URL = "https://fuyao.aicubes.cn"
# Key 只走环境变量或设置里的「数据源」表：**绝不进仓库、绝不进发布包**
FUYAO_KEY_ENV = "FUYAO_API_KEY"
FUYAO_KEY_SETTING = "datasource_keys"          # 设置页签「数据源」的 QSettings 键（JSON 数组）
FUYAO_KEY_NAME_HINTS = ("fuyao", "同花顺")      # 表内按名称识别哪一行是官方源

# ── 板块族 ───────────────────────────────────────────────────────────────────
# (族 key, 界面名, thscode 前缀)——族按 thscode 前缀判定，见 family_of()
FAMILIES: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("concept", "概念", ("885", "886")),
    ("sub_industry", "细分行业", ("884",)),
    ("industry", "一级行业", ("881",)),
    ("region", "地域", ("882",)),
    ("special", "特色", ("883",)),
)
FAMILY_KEYS: Tuple[str, ...] = tuple(f[0] for f in FAMILIES)
FAMILY_LABELS: Dict[str, str] = {key: label for key, label, _pre in FAMILIES}
FAMILY_PREFIXES: Dict[str, Tuple[str, ...]] = {key: pre for key, _l, pre in FAMILIES}

# 板块宇宙的来源：/api/meta/tickers/list?asset_type=a-share-index（分页取尽）。
# 为什么不用 catalog/ths-index-list 的四个 tag：tag=tszs 只给 105 个特色板块，
# 漏掉 883300~883304（沪深300/上证50/上证180/上证380/中证500 样本股）与 883981
# 可转债指数共 6 个；代码表口径是 .TI 全量 855 个，按前缀筛出 5 族共 854 个
# （余下 991001.TI 上证指数(旧) 不属于任何族，跳过）。
INDEX_ASSET_TYPE = "a-share-index"
UNIVERSE_PAGE = 10000  # 代码表单页上限（文档标注最大 10000）

# ── 请求预算（数值均来自 2026-09-21 实测）──────────────────────────────────
REQUEST_TIMEOUT_S = 20.0
SNAPSHOT_BATCH = 500        # 单次 thscodes 上限：500 可行（实测 0.89s），800 触发 URI 过长
RETRIES = 2                 # 限流/瞬时失败的重试次数（长任务：成分校核 / 历史回填用）
# 当日快照类只重试 1 次、退避也短：这条路上「取不到」都有明确的替代方案
# （官方板块指数取不到就退回等权自算、官方个股快照取不到就退回本地行情），
# 多等几轮只会把界面卡住（见 service.snapshot 的 rank / with_equal 参数）。
SNAPSHOT_RETRIES = 1
BACKOFF_BASE_S = 0.5        # 指数退避基数（旧值 2.0s：一次限流要等 2s+4s，快照类等不起）

# ── 刷新与校核节奏 ───────────────────────────────────────────────────────────
# 盘中自动刷新间隔（界面 QTimer 常开，到点自己判时段：09:30 前/非交易日不取数）。
# 走官方板块指数（846 个板块 2 个请求实测 1.43s）→ 2 分钟一轮很轻；
# 等权自算（全市场个股快照 4.6s）只在盘后定稿时算一次。
INTRADAY_REFRESH_S = 120
CONSTITUENT_REFRESH_DAYS = 7  # 成分校核周期：每周一次，另给手动刷新
BACKFILL_SESSIONS = 130       # 历史回填默认回看的交易日数（约半年，覆盖界面的 1/3/6 月）
FULL_MARKET_LIMIT = 6000      # 官方 A 股快照单页取全市场（实测 5575 只 5.5s）
MISMATCH_ALERT_PP = 0.2       # 自算等权 vs 官方指数的差值报警阈值（百分点）
# 缺日自愈（days/ 断档）：逐板块官方指数历史（单只 200~250ms）
# 4 路并发把 854 只从约 3.5 分钟压到约 1 分钟；限流（code=4001）由客户端的
# 指数退避重试兜底。并发只用在「补缺口」这一条路径上（当日快照仍是 2 个请求）。
HEAL_CONCURRENCY = 4
# 不参与「成分疑似过期」告警的族：883 特色族里有一批**动态选股型指数**
# （近期强势 / 最近多板 / 近期新高 / 破发次新股 / 融资盘高持仓 / 近期异动 …），
# 它们的成分表是「当日的选股结果」，而指数点位是从基期延续下来的，两者本就不构成
# 等权平均关系。2026-09-21 全量实测：特色族 104 个板块偏差均值 0.132pp、最大 3.03pp、
# 23 个超 0.05pp；而概念/细分行业/一级行业/地域四族偏差均值只有 0.003~0.004pp、
# 最大 0.17pp。所以对特色族保留差值展示但不打「过期」标记，避免天天误报。
MISMATCH_SKIP_FAMILIES: Tuple[str, ...] = ("special",)

# 上市首日新股要从板块等权里剔除（2026-09-22 实测定档）：
# 首日新股的「前收」是**发行价**（301686.SZ 开 267.76 / 前收 55.28 = +683%；
# 920229.BJ +742%），把它算进等权，13 只成分的「纺织服装设备」会变成 +57.15%，
# 而官方指数是 +0.05%——剔除这一只后自算 = +0.05%，逐位吻合。
# 判据用「开盘相对前收的跳空」：过了首日的股票跳空受涨跌幅限制约束，最大 30%
# （北交所次日 30%、创业板/科创板 20%），首日则不受限（发行价到开盘价常常跳几十
# 到几百个百分点）。取 44% 是给北交所以上留余量；创业板/科创板「上市前 5 日不限价」
# 里第 2~5 天的高开理论上可能超过这个阈值，属已知的极小概率误剔。
LISTING_DAY_GAP_PCT = 44.0


def family_of(thscode: str) -> str:
    """thscode -> 板块族 key（按 3 位前缀）；识别不出返回空串。"""
    pre = str(thscode or "")[:3]
    for key, prefixes in FAMILY_PREFIXES.items():
        if pre in prefixes:
            return key
    return ""