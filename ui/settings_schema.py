# -*- coding: utf-8 -*-
"""设置清单（P1-A）：设置对话框的 UI 字段 / 默认值 / 说明的唯一来源。

范围（用户确认）：本阶段 schema 只描述「设置对话框里的界面选项、默认值、说明」，
**不改键名**；主窗口/引擎等处仍直接读 QSettings。统一 getter 留到 P2。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Tuple

# 设置对话框的 5 组（与 P0 的分组合并保持一致）
GROUPS = ("数据源", "选股与策略", "显示", "推送", "启动与更新", "通用")


@dataclass(frozen=True)
class SettingField:
    key: str                       # QSettings 键名（永远不改）
    label: str                     # 界面标签
    kind: str                      # "bool" | "choice" | "int" | "str"
    default: Any
    choices: Tuple[str, ...] = ()   # kind == "choice" 时的候选
    desc: str = ""                  # 一句话说明
    group: str = ""                # 所属设置组
    aliases: Tuple[str, ...] = ()   # 旧键名/别名（只读兼容，写入仍用 key）


# 与 settings_dialog.py 里现有控件/默认值一一对应（键名、默认值均照旧代码抄）
_F = SettingField
FIELDS: Tuple[SettingField, ...] = (
    # 数据源
    _F("data_source", "数据引擎", "choice", "Eltdx",
       choices=("Eltdx", "TDX"), desc="行情/日线读取走哪个数据源", group="数据源"),
    _F("tdx_path", "TDX路径", "str", "", desc="本地通达信数据的目录", group="数据源"),
    _F("perf_mode", "性能模式", "choice", "自动",
       choices=("自动", "低", "中", "高"), desc="扫描的并行策略（默认自动）", group="数据源"),
    # 选股与策略
    _F("inc_sh", "沪市主板", "bool", True, desc="选股范围是否包含沪市主板", group="选股与策略"),
    _F("inc_sz", "深市主板", "bool", True, desc="选股范围是否包含深市主板", group="选股与策略"),
    _F("inc_cy", "创业板", "bool", True, desc="选股范围是否包含创业板", group="选股与策略"),
    _F("inc_kc", "科创板", "bool", False, desc="选股范围是否包含科创板", group="选股与策略"),
    _F("inc_st", "ST", "bool", False, desc="选股范围是否包含 ST/摘帽股", group="选股与策略"),
    _F("inc_xst", "次新", "bool", False, desc="选股范围是否包含次新股", group="选股与策略"),
    # 显示
    _F("theme", "主题", "choice", "浅色", choices=("浅色", "深色"),
       desc="界面配色，保存后立即生效", group="显示"),
    _F("font_scale", "字体缩放", "int", 100, desc="界面字体缩放百分比", group="显示"),
    _F("adj_mode", "复权方式", "choice", "前复权",
       choices=("前复权", "后复权", "不复权"), desc="K 线 / 扫描使用的复权方式", group="显示"),
    _F("ma_enabled", "显示均线", "bool", True, desc="K 线图显示移动平均线", group="显示"),
    _F("ma_periods", "均线周期", "str", "5,10,20,60", desc="均线周期，逗号分隔", group="显示"),
    _F("mp_enabled", "显示 MP 指标", "bool", True, desc="K 线显示 MP 指标连线", group="显示"),
    _F("kline_view_bars", "K 线显示根数", "str", "",
       desc="K 线图显示多少根（留空=自动）", group="显示"),
    # 推送
    _F("push_image_enabled", "K线图附件", "bool", True,
       desc="推送时附上 K 线截图", group="推送"),
    # 启动与更新
    _F("startup/minimized", "最小化启动", "bool", False,
       desc="开机/程序启动后直接最小化到托盘", group="启动与更新"),
    _F("refresh/index_minutes", "四大指数刷新间隔", "choice", "10",
       choices=("5", "10", "30", "60"), desc="盘中多久拉一次四大指数与涨跌家数", group="通用"),
    _F("refresh/concept_minutes", "Top5概念刷新间隔", "choice", "2",
       choices=("1", "2", "5", "10"), desc="盘中多久生成一次概念快照", group="通用"),
    _F("refresh/emotion_minutes", "贪恐指数检查间隔", "choice", "2",
       choices=("2", "5", "15"), desc="贪恐指数定时检查节拍（固定计算时点不变）", group="通用"),
    _F("refresh/detect_minutes", "数据源状态灯检测间隔", "choice", "60",
       choices=("15", "30", "60", "120"), desc="多久检查一次数据源连接状态", group="通用"),
)

BY_KEY = {f.key: f for f in FIELDS}


def get_field(key: str) -> Optional[SettingField]:
    return BY_KEY.get(key)


def fields_for_group(group: str) -> Tuple[SettingField, ...]:
    return tuple(f for f in FIELDS if f.group == group)


def default_for(key: str, fallback: Any = None) -> Any:
    f = BY_KEY.get(key)
    return f.default if f is not None else fallback


def get_setting(settings, key: str):
    """P2 统一读取入口：按 schema 的 kind 做类型转换，键缺失才返回默认值。

    - 已存的 False / 0 / "" 原样返回（不当缺失）；
    - 只读，不写回，不做 choices 校验（旧值/别名需调用方自行处理）；
    - 不在 schema 的键会抛 KeyError，避免拼错键名。
    """
    f = BY_KEY.get(key)
    if f is None:
        raise KeyError("未在 settings_schema 登记的设置键: %s" % key)
    if f.kind == "bool":
        return bool(settings.value(key, f.default, type=bool))
    if f.kind == "int":
        return int(settings.value(key, f.default, type=int))
    return settings.value(key, f.default)
