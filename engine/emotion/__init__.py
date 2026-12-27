# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""贪恐指数 V2（多因子 + 滚动分位）。

对外只暴露 EmotionEngine；其余模块为内部实现细节。
包内任何模块都不得 import PyQt5 / ui.* / engine.scheduler / engine.push_engine /
strategies.*（见 docs/plan-emotion-index.md §4.1 的依赖方向约定）。

为什么用惰性导出（PEP 562）而不是在此 import：
  1. 只 import 子模块（如 config/normalizer）做单测时，不被迫加载整条链路；
  2. 回滚期间若删掉部分文件，`import engine.emotion.config` 仍可用，不会因入口缺失而全包报错。
"""

__all__ = ["EmotionEngine"]


def __getattr__(name):
    """按需导出 EmotionEngine，避免 import 期副作用。"""
    if name == "EmotionEngine":
        from .engine import EmotionEngine
        return EmotionEngine
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")