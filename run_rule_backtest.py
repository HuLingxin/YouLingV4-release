# -*- coding: utf-8 -*-
"""规则回测独立启动器。

只启动回测窗口，不加载主界面/调度器/推送等业务，便于把回测当作独立引擎使用。
以后若整体撤掉回测功能，直接删除本文件即可，不影响主程序。
"""
import importlib
import json
import sys
from pathlib import Path

from PyQt5.QtCore import QSettings
from PyQt5.QtWidgets import QApplication, QMessageBox

from config import STRATEGY_DIR
from engine.app_settings import INI_FORMAT, INI_PATH
from ui.settings_schema import get_setting
from data import TdxProvider, MootdxProvider, PyTdxProvider
from engine.scanner import Scanner
from engine.strategy_manager import StrategyManager
from ui.backtest_dialog import BacktestDialog


class BacktestHost:
    """回测窗口所需的最小宿主：策略表 + 数据源 + Scanner。"""

    def __init__(self):
        self._settings = QSettings(INI_PATH, INI_FORMAT)
        self._strategies = {}
        self._load_strategies()
        self._init_provider()
        self.scanner = Scanner(self.provider, adj_mode=self._scanner_adj_mode())

    def _scanner_adj_mode(self):
        adj = get_setting(self._settings, "adj_mode")
        return {"前复权": "qfq", "后复权": "hfq", "不复权": "none"}.get(adj, "qfq")

    def _init_provider(self):
        ds = get_setting(self._settings, "data_source")
        tdx_path = str(self._settings.value("tdx_path", "") or "")
        if ds == "Mootdx":
            self.provider = MootdxProvider(tdx_path)
        elif ds == "PyTdx":
            self.provider = PyTdxProvider(tdx_path)
        elif ds == "MiniQmt":
            raise SystemExit("MiniQMT 数据源已移除，请使用 TDX/Mootdx/PyTdx")
        else:
            self.provider = TdxProvider(tdx_path)

    def _load_strategies(self):
        importlib.invalidate_caches()
        for stale in list(sys.modules.keys()):
            if stale.startswith("strategies.") and not stale.endswith(".__init__"):
                del sys.modules[stale]

        strat_dir = Path(str(STRATEGY_DIR))
        if not strat_dir.exists():
            return

        mgr = StrategyManager(strat_dir)
        candidates = []
        for f in sorted(strat_dir.glob("*.py")):
            if not f.name.startswith("_") and f.name != "__init__.py":
                candidates.append(f)
        for sub in sorted(strat_dir.glob("*/strategy.py")):
            candidates.append(sub)

        for f in candidates:
            try:
                mod_name = f.stem if f.parent == strat_dir else f.parent.name
                cls, scorer = mgr.load_strategy(mod_name)
                if cls is None:
                    continue
                inst = cls()
                inst.scorer = scorer
                sname = getattr(inst, "name", mod_name)
                saved_params = self._settings.value("strategy_params/" + sname)
                if saved_params:
                    overrides = json.loads(saved_params)
                    for key, value in overrides.items():
                        info = inst.params.get(key)
                        if isinstance(info, dict) and "value" in info:
                            info["value"] = value
                self._strategies[sname] = inst
            except Exception as exc:
                print(f"[Backtest] 跳过策略 {f}: {exc}")


def main():
    # 设置位置与主程序一致：程序目录内 INI（首次会从旧注册表迁移）
    from engine.app_settings import configure_settings
    configure_settings()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)

    host = BacktestHost()
    if not host._strategies:
        QMessageBox.warning(None, "规则回测", "未找到可用策略，请检查 strategies/ 目录。")
        return 1

    BacktestDialog(host).exec_()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
