# -*- coding: utf-8 -*-
"""开机自启动（Windows 当前用户的 Run 键）。

边界（刻意保持很窄）：
- 只读写 ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`` 下的**一个值**
  （``VALUE_NAME``），不碰任何其它注册表键、不写文件、不依赖 Qt；
- 只用标准库 ``winreg``，不引入新依赖；非 Windows 一律视为不可用；
- 命令里是绝对路径（venv 的 pythonw.exe + main.py），因此换目录/换机后
  只要重新保存一次设置，就会按当前程序目录重写，不会留下指向旧路径的死项；
- 所有函数都不抛异常，统一返回 ``(是否成功, 说明)``，由调用方决定提示方式。

主程序侧只用到 ``--minimized`` 这一个开关：带它启动时主窗口不显示、只驻留托盘。
"""
from __future__ import annotations

import os

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "YouLingV4"
MINIMIZED_FLAG = "--minimized"


def is_supported() -> bool:
    """仅 Windows 支持写入自启动项。"""
    return os.name == "nt"


def _reg():
    """延迟导入 winreg：非 Windows 下 import 本模块不会失败，测试可注入替身。"""
    import winreg
    return winreg


def pythonw_path(root_dir) -> str:
    """venv 内的无控制台解释器路径；没有 venv 时返回空串（视为不可自启动）。"""
    path = os.path.join(str(root_dir), "venv", "Scripts", "pythonw.exe")
    return path if os.path.exists(path) else ""


def command_for(root_dir, minimized: bool = False) -> str:
    """自启动命令行：全部绝对路径并加引号（程序目录含空格时也不会被拆开）。"""
    exe = pythonw_path(root_dir)
    if not exe:
        return ""
    entry = os.path.join(str(root_dir), "main.py")
    args = f'"{entry}" ui --autostart'
    if minimized:
        args += f" {MINIMIZED_FLAG}"
    return f'"{exe}" {args}'


def is_enabled() -> bool:
    """注册表里当前是否已登记自启动项。"""
    if not is_supported():
        return False
    try:
        reg = _reg()
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as key:
            value, _kind = reg.QueryValueEx(key, VALUE_NAME)
        return bool(str(value).strip())
    except Exception:
        # 键不存在 / 值不存在 / 无权限读取，一律当作「未开启」
        return False


def enable(root_dir, minimized: bool = False) -> tuple:
    """写入或覆盖自启动项；返回 (是否成功, 命令行或失败原因)。"""
    if not is_supported():
        return False, "当前系统不支持开机自启动（仅 Windows）"
    command = command_for(root_dir, minimized)
    if not command:
        return False, "未找到 venv 的 pythonw.exe，请先运行「一键安装.bat」"
    try:
        reg = _reg()
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
            reg.SetValueEx(key, VALUE_NAME, 0, reg.REG_SZ, command)
        return True, command
    except Exception as exc:
        return False, f"写入注册表失败: {exc}"


def disable() -> tuple:
    """移除自启动项；本来就不存在也算成功（幂等，便于反复保存设置）。"""
    if not is_supported():
        return True, "非 Windows，无需处理"
    try:
        reg = _reg()
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
            try:
                reg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
        return True, "已移除"
    except FileNotFoundError:
        return True, "已移除"
    except Exception as exc:
        return False, f"移除注册表项失败: {exc}"


def sync(root_dir, want: bool, minimized: bool = False) -> tuple:
    """按勾选状态把注册表对齐到当前程序目录。

    开启时总是重写（而不是「已存在就跳过」）：换目录、换机、或改了「启动方式」
    之后重新保存设置即可自愈，不会留下指向旧路径或旧参数的死项。
    """
    if want:
        return enable(root_dir, minimized)
    return disable()
