# -*- coding: utf-8 -*-
"""有灵选股 V4.0 -- 入口"""
import sys, os, traceback, datetime
from config import APP_NAME, APP_VERSION, LOG_DIR, ROOT_DIR
from log_setup import setup_file_logging


def _setup_crash_handler():
    """全局异常钩子: 未捕获的异常写入 crash.log."""
    def _handler(exc_type, exc_value, exc_tb):
        tb_str = ''.join(traceback.format_exception(exc_type, exc_value, exc_tb))
        ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        msg = f'[{ts}] CRASH\n{tb_str}\n'
        try:
            if sys.stderr is not None:
                print(msg, file=sys.stderr, end="")
        except Exception:
            pass
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_DIR / 'crash.log', 'a', encoding='utf-8') as f:
                f.write(msg)
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc_value, exc_tb)
    sys.excepthook = _handler


def _prepare_qt_env():
    """确保 Qt 平台插件从项目自带 venv 的 PyQt5 加载。

    微软商店版 Python 作为 base 解释器时，QApplication 会把平台插件路径
    解析到 ``sys.base_prefix/platforms``，导致 ``qwindows.dll`` 找不到而闪退。
    这里在导入 PyQt5 之前显式指定 venv 内的 Qt plugins/bin 目录。
    """
    qt_dir = ROOT_DIR / "venv" / "Lib" / "site-packages" / "PyQt5" / "Qt5"
    if not (qt_dir / "plugins" / "platforms").exists():
        return
    plugins_dir = qt_dir / "plugins"
    bin_dir = qt_dir / "bin"
    if bin_dir.exists():
        existing = os.environ.get("PATH", "")
        if str(bin_dir) not in existing.split(os.pathsep):
            os.environ["PATH"] = str(bin_dir) + os.pathsep + existing
        try:
            os.add_dll_directory(str(bin_dir))
        except Exception:
            pass
    for key in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        current = os.environ.get(key)
        os.environ[key] = str(plugins_dir) + (os.pathsep + current if current else "")


def _hide_console():
    """隐藏 Windows 控制台窗口（python.exe 启动时附带的黑框）。"""
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def _set_app_user_model_id(app_id="YouLing.YouLingV4"):
    """显式设置 Windows AppUserModelID。

    不设置时任务栏会把窗口归到 python.exe 的图标下，即使 setWindowIcon 也
    看不到自定义图标。
    """
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def main():
    print(f"{APP_NAME} {APP_VERSION}")
    print("Usage:")
    print("  python main.py ui     -- 启动图形界面")


def try_single_instance(data_dir):
    """单实例锁：成功返回持有的 QLockFile，失败（另一实例在跑）返回 None。"""
    os.makedirs(data_dir, exist_ok=True)
    from PyQt5.QtCore import QLockFile
    lock = QLockFile(os.path.join(str(data_dir), "app.lock"))
    if not lock.tryLock(100):
        return None
    return lock


def _warn_already_running():
    """第二个实例启动时弹 Windows 原生提示（不依赖 QApplication）。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "程序已在运行，请勿重复打开。", APP_NAME, 0x40)
    except Exception:
        print("程序已在运行，请勿重复打开。")


def _report_startup_failure(exc):
    """启动失败也要看得见：pythonw + 隐藏控制台时否则就是「双击没反应」。

    换机/换环境的三大坑（依赖没装、Python 版本不对、目录不可写）都发生在
    这里之前，用户看不到任何界面，只能自己找到 logs/crash.log。所以这里既落
    盘，也弹一个 Windows 原生对话框（不依赖 QApplication，Qt 起不来也能弹）。
    """
    log_path = LOG_DIR / "crash.log"
    try:
        detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("[%s] 启动失败\n%s\n"
                    % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), detail))
    except Exception:
        pass
    msg = ("程序启动失败：\n\n%s: %s\n\n完整信息见：%s\n\n"
           "常见原因：\n"
           "1) 依赖没装好 —— 先双击「一键安装.bat」；\n"
           "2) Python 不是 3.10~3.12（微软商店版请换 python.org 安装包）；\n"
           "3) 程序目录不可写，或放在了 OneDrive/坚果云等同步盘里。"
           % (type(exc).__name__, exc, log_path))
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, APP_NAME, 0x10)
    except Exception:
        print(msg)


def run_ui(start_minimized=False):
    """启动 PyQt5 图形界面.

    start_minimized：开机自启动且选择「最小化启动」时为 True（命令行带 --minimized），
    此时只创建主窗口与托盘、不显示界面，后台定时任务照常执行。
    """
    try:
        _run_ui_impl(start_minimized)
    except SystemExit:
        raise
    except BaseException as exc:
        # 启动期任何异常（PyQt5 导入失败、插件缺失、目录不可写）都要有可见出口，
        # 否则 pythonw 下就是「双击没反应」。
        _report_startup_failure(exc)


def _run_ui_impl(start_minimized=False):
    _prepare_qt_env()
    from engine.app_settings import configure_settings, apply_network_config
    configure_settings(ROOT_DIR)
    # 统一网络出口：把设置里的「网络」分组（出口模式 + 自定义代理）注入 domain/net_egress，
    # 让推送、配图上传、休市日校准、一键更新都从同一条出口发出，并自动绕过
    # Clash 退出后残留的系统代理（WinError 10061 的根因）。失败不影响启动。
    try:
        cfg = apply_network_config(ROOT_DIR)
        print("[网络] 出口模式: %s" % cfg.get("mode", "auto"))
    except Exception as exc:
        print("[网络] 出口配置失败（按默认自动处理）: %s" % exc)
    _setup_crash_handler()
    _hide_console()
    _set_app_user_model_id()
    lock = try_single_instance(ROOT_DIR / "market_data")
    if lock is None:
        _warn_already_running()
        return
    setup_file_logging()
    from ui.main_window import run_ui
    run_ui(str(ROOT_DIR / "market_data"), start_minimized=start_minimized)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "ui":
        # 开机自启动命令行：pythonw main.py ui --autostart [--minimized]
        # （写入位置见 engine/autostart.py；--minimized = 自启动时不显示主窗口）
        run_ui(start_minimized="--minimized" in sys.argv[2:])
    elif len(sys.argv) == 1:
        # 零参数直接起界面：一键部署脚本的收尾提示用的就是「python main.py」，
        # 之前这里只打印用法，等于把最常用的入口留给用户自己猜。
        run_ui()
    else:
        main()
