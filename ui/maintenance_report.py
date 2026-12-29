# -*- coding: utf-8 -*-
"""数据维护完成后的简短报告（新增了什么 / 删除了什么 / 多大）。

输入：daily（DownloadWorker result）、minute（MinuteDownloadWorker result）、
维护前后的数据目录体积与用时。纯函数，便于单测。
"""

import os
import re


def human_size(n) -> str:
    """字节数 → 人类可读（B / KB / MB / GB）。"""
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        n = 0.0
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def dir_size_bytes(path) -> int:
    """目录总大小（字节）；不存在/无权限时返回 0。"""
    total = 0
    try:
        for root, dirs, files in os.walk(str(path or "")):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    except Exception:
        return total
    return total


def _n(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _audit_counts(summary: str):
    """从完整性报告 summary 里抠出「断档/损坏/缺失/影响股票数」。"""
    s = str(summary or "")
    m = re.search(r"断档[:：]\s*(\d+)\s+损坏[:：]\s*(\d+)\s+缺失[:：]\s*(\d+)", s)
    if not m:
        return None
    out = [int(m.group(1)), int(m.group(2)), int(m.group(3))]
    m2 = re.search(r"影响股票数[:：]\s*(\d+)", s)
    out.append(int(m2.group(1)) if m2 else None)
    return out


def build_maintenance_report(ctx: dict) -> str:
    """生成维护完成报告文本（空行分隔，约 5~8 行）。"""
    ctx = ctx or {}
    daily = ctx.get("daily") or {}
    minute = ctx.get("minute") or {}

    lines = ["数据维护完成报告"]

    # 用时 + 数据大小变化
    t = float(ctx.get("elapsed") or 0.0)
    dur = (f"{int(t // 60)} 分 {int(t % 60)} 秒" if t >= 60 else f"{t:.0f} 秒")
    s0 = _n(ctx.get("size0"))
    s1 = _n(ctx.get("size1"))
    delta = s1 - s0
    lines.append(
        f"用时 {dur} · 数据大小 {human_size(s0)} → {human_size(s1)}"
        f"（{'+' if delta >= 0 else '-'}{human_size(abs(delta))}）")

    # 新增 / 更新
    parts = [f"日线 {_n(daily.get('downloaded'))} 只"
             f"（已最新 {_n(daily.get('skipped'))}，失败 {_n(daily.get('failed'))}）"]
    xdxr = daily.get("xdxr") or {}
    if xdxr:
        parts.append(f"复权因子 {_n(xdxr.get('downloaded'))} 只")
    per = minute.get("periods") or {}
    for p in sorted(per, key=lambda x: str(x)):
        st = per.get(p) or {}
        parts.append(f"{p}分钟 成功 {_n(st.get('success'))} / "
                     f"失败 {_n(st.get('failed'))}")
    if minute.get("mode") == "skip":
        parts.append("分钟线已是最新")
    lines.append("新增/更新：" + "；".join(parts))

    # 删除 / 清理（去重）
    ma = minute.get("audit") or {}
    da = daily.get("audit") or {}
    audit_summary = ma.get("summary") or da.get("summary")
    dedupe = ma.get("dedupe") or da.get("dedupe") or {}
    removed = _n(dedupe.get("duplicates_removed"))
    rewritten = _n(dedupe.get("rewritten"))
    if removed or rewritten:
        lines.append(f"删除/清理：去重清除重复记录 {removed} 条，重写 {rewritten} 个文件")
    else:
        lines.append("删除/清理：无重复记录需要清理")

    # 审查结果
    counts = _audit_counts(audit_summary)
    if counts:
        g, c, m, aff = counts
        tail = f"，影响 {aff} 只" if aff is not None else ""
        lines.append(f"审查：断档 {g} · 损坏 {c} · 缺失 {m}{tail}")
    if _n(daily.get("failed")) > 0:
        lines.append(f"提示：失败 {_n(daily.get('failed'))} 只多为停牌/无数据的股票"
                     "，已记停牌豁免（3 天内不再重试）")
    err = daily.get("error") or minute.get("error")
    if err:
        lines.append(f"异常：{err}")
    return "\n".join(lines)
