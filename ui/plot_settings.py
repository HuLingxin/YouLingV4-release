# -*- coding: utf-8 -*-
"""图表页设置的持久化读写（QSettings）——概念页 / 情绪页共用一份。

只做「按 spec 读写 + 类型校验 + 脏数据回落默认」：存哪份 QSettings、键前缀叫什么，
都由调用方决定（本程序里是 ``data/settings.ini``，见 ``engine.app_settings.qsettings``）。

spec 形式：``{键: (类型, 默认值)}``，类型取 ``bool`` / ``int`` / ``float`` / ``str`` /
``list``（集合类读回来是 ``list[str]``，写字用逗号分隔）。

约定：任何一步出错都不抛——UI 构造期最怕为了一个坏设置崩掉；拿不准就回落默认值。
"""

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def default_settings():
    """主程序那份 QSettings（取不到返回 None，调用方据此跳过持久化）。"""
    try:
        from engine.app_settings import qsettings
        return qsettings()
    except Exception:
        return None


def _key(section, name):
    return "%s/%s" % (section, name)


def _coerce(kind, raw, default):
    try:
        if kind is bool:
            if isinstance(raw, bool):
                return raw
            text = str(raw).strip().lower()
            if text in _TRUE:
                return True
            if text in _FALSE:
                return False
            return default
        if kind is int:
            return int(str(raw).strip())
        if kind is float:
            return float(str(raw).strip())
        if kind is str:
            text = "" if raw is None else str(raw)
            return text if text != "" else default
        if kind is list:
            items = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
            return [str(x).strip() for x in items if str(x).strip()]
    except (TypeError, ValueError):
        return default
    return default


def load(section, spec, settings=None):
    """按 spec 读一组设置；缺项 / 坏值一律回落默认（``settings`` 为空时全默认）。"""
    if settings is None:
        settings = default_settings()
    out = {}
    for name, (kind, default) in spec.items():
        raw = None
        if settings is not None:
            try:
                raw = settings.value(_key(section, name), None)
            except Exception:
                raw = None
        out[name] = _coerce(kind, raw, default)
    return out


def save(section, values, settings=None):
    """写一组设置（集合类写逗号分隔的字符串）；返回是否全部写成功。"""
    if settings is None:
        settings = default_settings()
    if settings is None:
        return False
    ok = True
    for name, value in (values or {}).items():
        try:
            if isinstance(value, (list, tuple)):
                value = ",".join(str(v) for v in value)
            settings.setValue(_key(section, name), value)
        except Exception:
            ok = False
    try:
        settings.sync()
    except Exception:
        pass
    return ok