"""
有灵选股 V4.0 — 全局配置
========================
版本号、路径、默认参数 — 全项目唯一修改点。
"""
from pathlib import Path

APP_NAME    = "有灵选股"
APP_VERSION = "V5.0.12"
ROOT_DIR    = Path(__file__).parent

DATA_DIR     = ROOT_DIR / "data"
ANALYSIS_DIR = ROOT_DIR / "data_analysis"
STRATEGY_DIR = ROOT_DIR / "strategies"
LOG_DIR      = ROOT_DIR / "logs"
ICON_FILE    = ROOT_DIR / "assets" / "app.ico"

DEFAULT_TDX_PATH = ""

DEFAULT_MAX_BARS_PREFILTER = 200
DEFAULT_MAX_BARS_SCAN      = 800
DEFAULT_MIN_BARS           = 95

DEFAULT_STOCK_READ_TIMEOUT_S = 15.0  # 单只K线读取硬时限，防网络因子下载拖死整轮扫描
DEFAULT_L1_CHUNK_TIMEOUT_S = 120.0  # L1 单个批次(200只)的完成时限，超时跳过该块

DEFAULT_INC_SH       = True
DEFAULT_INC_SZ       = True
DEFAULT_INC_CHUANGYE = True
DEFAULT_INC_KECHUANG = False
DEFAULT_INC_ST       = False
DEFAULT_INC_XST      = False

DEFAULT_POST_MARKET_HOUR   = 15
DEFAULT_POST_MARKET_MINUTE = 35
