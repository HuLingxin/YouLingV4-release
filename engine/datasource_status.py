# -*- coding: utf-8 -*-
"""数据源可用性判定与文案（概念追踪等界面共用）。

只做**判定与文案**：不发请求、不建客户端、不读盘（Key 的解析仍走
``engine.concept.fuyao.resolve_api_key``）。「有没有官方源 / 没配 Key 时该提示什么」
原来散在 ui/concept_panel.py 里各写一遍，这里收口成一份，界面按状态取文案。
"""

READY = "ready"          # 官方源可用（客户端已建）
NO_CLIENT = "no_client"  # 有 Key，但客户端还没建起来（会话中途填 Key / 重建失败）
NO_KEY = "no_key"        # 连 Key 都没有 → 只能走等权自算

_NO_KEY_HINT = "未配同花顺 Key：当日走等权自算（慢）、成分表用本地/随包快照"
_NO_CLIENT_HINT = "同花顺客户端未就绪：当日先走等权自算，稍后自动重试"


def client_ready(service) -> bool:
    """服务对象存在、且内部客户端非空（＝官方源可用）。``service`` 可为 None。"""
    return getattr(service, "client", None) is not None


def key_present(settings=None, env=None) -> bool:
    """设置/环境里有没有可用的同花顺 Key（懒加载 fuyao，避免拖慢 import）。"""
    try:
        from engine.concept import fuyao
        return bool(fuyao.resolve_api_key(settings=settings, env=env))
    except Exception:
        return False


def state(service, settings=None, env=None) -> str:
    """当前官方源状态：READY / NO_CLIENT / NO_KEY。"""
    if client_ready(service):
        return READY
    return NO_CLIENT if key_present(settings, env) else NO_KEY


def hint_for(value: str) -> str:
    """状态 → 信息栏那句话（READY 返回空串，调用方不必特判）。"""
    if value == NO_KEY:
        return _NO_KEY_HINT
    if value == NO_CLIENT:
        return _NO_CLIENT_HINT
    return ""


def unavailable_hint() -> str:
    """没配 Key 时的提示（等价 ``hint_for(NO_KEY)``，保留给直呼其名的调用点）。"""
    return _NO_KEY_HINT