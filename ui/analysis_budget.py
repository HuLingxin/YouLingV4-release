# -*- coding: utf-8 -*-
"""分析面板内存预算（P5 Task9c）：扫描本月结果行数超阈值时提示分批/仅统计。"""
ANALYSIS_MONTH_ROW_LIMIT = 100000


def month_rows_hint(total: int, limit: int = ANALYSIS_MONTH_ROW_LIMIT) -> str:
    """返回提示文案；未超限返回空串（调用方据此决定是否提示）。"""
    if total < limit:
        return ""
    return (f"本月入选 {total} 行，超过 {limit // 10000} 万行限制，"
            f"建议按日分批查看或仅保留统计")