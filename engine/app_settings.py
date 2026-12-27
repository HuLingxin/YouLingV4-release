# -*- coding: utf-8 -*-
"""应用设置的存储位置（程序目录内 INI）与旧注册表一次性迁移。

为什么要显式路径：Qt5 的 ``QSettings(组织, 应用)`` 构造固定走
NativeFormat（即注册表），``QSettings.setDefaultFormat(IniFormat)`` 对它不生效。
历史上代码写的就是这个构造，于是“设置搬到程序目录”其实没生效。
现在所有调用点统一用 **显式路径**：``QSettings(INI_PATH, INI_FORMAT)``。

迁移：首次运行（INI 里没有 MIGRATE_MARK）时把旧注册表里的键整体拷进 INI；
注册表侧不删除，留作回滚/备份。之后只读写 INI。
"""
import os

from PyQt5.QtCore import QSettings

from config import ROOT_DIR

ORG = "YouLing"
APP = "V4"

# 迁移完成标记（写在 INI 内，只迁移一次）
MIGRATE_MARK = "meta/settings_migrated_from_registry"

# ── 「网络」分组的键与默认值 ────────────────────────────────────────────
# 键名集中在这里：main.py（启动注入）与设置页（保存后即时生效）共用同一份字面量，
# 避免两边各写一遍而漂移。取值语义见 domain/net_egress.py 的四种模式。
NET_MODE_KEY = "net/mode"
NET_PROXY_KEY = "net/proxy_url"
DEFAULT_NET_MODE = "auto"
# 出口记忆落盘文件（按域名记住"哪条路能通"），位于程序目录 data/ 下
NET_PROFILE_REL = os.path.join("data", "net_profile.json")


def settings_path(root_dir=None) -> str:
    """设置 INI 的绝对路径（不保证已存在）。"""
    return os.path.join(str(root_dir or ROOT_DIR), "data", "settings.ini")


# 调用点直接用它们：QSettings(INI_PATH, INI_FORMAT)
INI_PATH = settings_path()
# 格式单独导出：调用点写 QSettings(INI_PATH, INI_FORMAT)，
# 测试用 2 参数替身覆盖模块内 QSettings 时不会碰到属性缺失。
INI_FORMAT = QSettings.IniFormat


def qsettings(root_dir=None) -> QSettings:
    """返回绑定到程序目录内 INI 的设置对象（新代码首选）。"""
    return QSettings(settings_path(root_dir), QSettings.IniFormat)


def _native_settings() -> QSettings:
    """旧注册表设置（迁移来源；单独成函数便于测试替身）。"""
    return QSettings(QSettings.NativeFormat, QSettings.UserScope, ORG, APP)


def migrate_from_registry(ini_path: str) -> bool:
    """把旧注册表设置整体拷进 INI；已迁移过或注册表为空则返回 False。"""
    try:
        new = QSettings(str(ini_path), QSettings.IniFormat)
        if new.value(MIGRATE_MARK, False, type=bool):
            return False
        old = _native_settings()
        keys = old.allKeys()
        if not keys:
            return False
        for key in keys:
            new.setValue(key, old.value(key))
        new.setValue(MIGRATE_MARK, True)
        new.sync()
        return True
    except Exception:
        return False


def configure_settings(root_dir=None) -> str:
    """确保程序目录内 INI 可用（首次把旧注册表设置整体迁移过来）。"""
    ini = settings_path(root_dir)
    directory = os.path.dirname(ini)
    if directory:
        try:
            os.makedirs(directory, exist_ok=True)
        except Exception:
            pass
    migrate_from_registry(ini)
    return ini


def network_config(root_dir=None, settings=None) -> dict:
    """读「网络」分组配置 → ``{"mode": …, "proxy_url": …}``（读不到就用默认值）。

    mode 取值：auto（自动，默认）/ direct（直连）/ system（跟随系统代理）/
    manual（自定义代理）。任何异常都回退默认值，保证启动流程不被设置问题卡住。
    ``settings`` 可传入已打开的设置对象（设置页传自己的那份，保证与界面同源；
    传 None 则按 ``root_dir`` 重新打开 INI）。
    """
    mode, proxy = DEFAULT_NET_MODE, ""
    try:
        s = settings if settings is not None else qsettings(root_dir)
        mode = str(s.value(NET_MODE_KEY, DEFAULT_NET_MODE) or DEFAULT_NET_MODE).strip()
        proxy = str(s.value(NET_PROXY_KEY, "") or "").strip()
    except Exception:
        mode, proxy = DEFAULT_NET_MODE, ""
    return {"mode": mode, "proxy_url": proxy}


def apply_network_config(root_dir=None, settings=None) -> dict:
    """把「网络」分组配置注入统一网络出口（启动时与设置页保存后各调一次）。

    为什么要有这个函数：HTTP 出口（推送、配图上传、休市日校准、一键更新）全都走
    ``domain/net_egress``，而它位于最底层、不能反向 import 本模块去读设置，
    所以由这里"推"给它（与 PushEngine.set_image_host 同风格）。
    ``settings`` 见 network_config；出口记忆文件始终落在程序目录 data/ 下。
    返回生效的配置，便于调用方写日志；本身不抛异常。
    """
    from domain import net_egress
    cfg = network_config(root_dir, settings)
    profile = os.path.join(str(root_dir or ROOT_DIR), NET_PROFILE_REL)
    net_egress.configure(mode=cfg["mode"], proxy_url=cfg["proxy_url"],
                         profile_path=profile)
    cfg["status"] = net_egress.status_text()
    return cfg
