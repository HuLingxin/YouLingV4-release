# -*- coding: utf-8 -*-
"""有灵 V4 设计 token：颜色 / 圆角 / 间距 / 字号阶梯的唯一来源。

约定
----
* 深色取 GitHub-dark 家族（冷灰底 + 绿色主操作），与主界面既有配色一致；
  ``canvas_deep`` 留给 K 线等需要更深底色的绘图区。
* 组件内不要再写裸 hex，一律从这里取值；换肤只改本文件。
* ``SPACE`` / ``FONT`` 是**未缩放**基数，取用时必须过 ``ui.utils.scaled_size`` /
  ``ui.utils.fs``，这样仍受「设置 → 外观 → 字体缩放」控制。
"""

# ── 深色（GitHub-dark）──
DARK = {
    "canvas": "#1a1a2e",            # 窗口 / 对话框底
    "canvas_deep": "#0d1117",       # K 线等绘图区
    "surface": "#161b22",           # 卡片 / 面板 / 日志底
    "surface_raised": "#21262d",    # 按钮底
    "input": "#161b22",             # 输入控件底
    "hover": "#30363d",             # hover 底
    "border": "#30363d",
    "border_strong": "#3d444d",
    "border_disabled": "#484f58",
    "text": "#e6edf3",
    "text_muted": "#8b949e",
    "primary": "#238636",
    "primary_hover": "#2ea043",
    "on_primary": "#ffffff",
    "focus": "#58a6ff",             # hover/focus 描边
    "selected": "#1f6feb",          # 选中/勾选填充
    "info_soft": "#79c0ff",         # 蓝色按钮 hover 描边
    "info": "#58a6ff",
    "info_hover": "#388bfd",
    "success": "#3fb950",
    "warn": "#d29922",
    "danger": "#f85149",
    "danger_hover": "#da3633",
}

# ── 浅色（GitHub-light）──
LIGHT = {
    "canvas": "#ffffff",
    "canvas_deep": "#ffffff",
    "surface": "#f6f8fa",
    "surface_raised": "#ffffff",
    "input": "#ffffff",
    "hover": "#f0f0f0",
    "border": "#d0d7de",
    "border_strong": "#c6cdd3",
    "border_disabled": "#8c959f",
    "text": "#24292f",
    "text_muted": "#656d76",
    "primary": "#238636",
    "primary_hover": "#2ea043",
    "on_primary": "#ffffff",
    "focus": "#58a6ff",
    "selected": "#1f6feb",
    "info_soft": "#79c0ff",
    "info": "#0969da",
    "info_hover": "#1f6feb",
    "success": "#1a7f37",
    "warn": "#9a6700",
    "danger": "#cf222e",
    "danger_hover": "#a40e26",
}

RADIUS = 4            # 按钮 / 输入框 / 卡片统一圆角
TRANSITION_MS = 160   # hover 过渡（100-200ms）

# 4/8 栅格：xs 4 / sm 8 / md 12 / lg 16 / xl 24 / xxl 32
SPACE = {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 24, "xxl": 32}

# 字号阶梯（6 档）：xs 11 / sm 12 / base 14 / title 16 / heading 19 / display 21
FONT = {"xs": 11, "sm": 12, "base": 14, "title": 16, "heading": 19, "display": 21}

# 控件尺寸（未缩放基数，取用时过 scaled_size）
SIZE = {
    "btn_h": 34,          # 弹窗按钮高
    "btn_min_w": 88,      # 弹窗按钮最小宽
    "field_combo": 240,   # 下拉/较长字段上限宽
    "field_narrow": 200,  # 窄字段（复权模式/显示根数/主题）上限宽
    "field_num": 120,     # 数值框上限宽
    "field_param": 160,   # 策略参数输入上限宽
    "date_min_w": 110,    # 日期框最小宽（默认最小值会把卡片撑出横向滚动条）
    "dialog_min_w": 560,  # 设置页最小宽
    "dialog_min_h": 420,  # 设置页最小高
}

# 表格/日志数据区字号（密度优先，比正文大一档；取用时过 _scale_qss 或 fs）
FONT_DATA = {"table_body": 18, "table_header": 19}

# ── 贪恐指数 V2 七档色带 ────────────────────────────────────────────────────
# 【特殊备注：可回滚·贪恐V2】纯新增常量，删除本段即复原。
# 阈值口径必须与 engine/emotion/config.LEVEL_BANDS 一一对应（上界左闭右开），
# 改档位阈值时两个文件要一起改，否则图上色带与 level 文案会错位。
# 色相与贪恐进度条同向：0 绿（恐慌）→ 50 灰（中性）→ 100 红（贪婪）。
EMOTION_LEVELS = (
    (0.0, 15.0, "极度恐慌", "#1a7f37"),
    (15.0, 30.0, "恐慌", "#2ea043"),
    (30.0, 42.0, "偏恐慌", "#56d364"),
    (42.0, 58.0, "中性", "#8b949e"),
    (58.0, 70.0, "偏贪婪", "#d29922"),
    (70.0, 85.0, "贪婪", "#f0883e"),
    (85.0, 100.01, "极度贪婪", "#f85149"),
)

# 多序列分类色（贪恐 V2 的因子/子项曲线共用；按顺序取用，深浅色下都可分辨）
# 【特殊备注：可回滚·贪恐V2】纯新增常量，删除本段即复原。
EMOTION_SERIES = (
    "#58a6ff", "#3fb950", "#d29922", "#f85149", "#bc8cff",
    "#39c5cf", "#db6d28", "#8b949e", "#e3b341",
)

def palette(is_dark):
    """返回当前主题的语义色表（副本，调用方可安全改写）。"""
    return dict(DARK if is_dark else LIGHT)


def data_dialog_palette(is_dark):
    """数据维护页历史键名 → token 映射（沿用既有键名，便于最小改动）。"""
    p = palette(is_dark)
    return {
        "window": p["canvas"],
        "panel": p["surface"],
        "input": p["input"],
        "text": p["text"],
        "muted": p["text_muted"],
        "border": p["border"],
        "card_border": p["border_strong"],
        "disabled_border": p["border_disabled"],
        "btn_bg": p["surface_raised"],
        "btn_hover": p["hover"],
        "btn_text": p["text"],
        "primary": p["primary"],
        "primary_hover": p["primary_hover"],
        "info": p["info"],
        "info_hover": p["info_hover"],
        "focus": p["focus"],
        "on_primary": p["on_primary"],
        "success": p["success"],
        "warn": p["warn"],
        "danger": p["danger"],
        "danger_hover": p["danger_hover"],
        "canvas_deep": p["canvas_deep"],
    }
