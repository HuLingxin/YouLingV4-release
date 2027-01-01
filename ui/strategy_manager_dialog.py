# -*- coding: utf-8 -*-
"""策略管理弹窗 —— 浏览 / 打开编辑 / 新建 / 删除 / 重命名策略。

- 左侧选择策略，右侧直接打开该策略 strategy.py（存在 scorer.py 时可切换编辑）。
- 「保存修改」会先做语法检查，通过后写回磁盘并重新加载策略，编辑对象为当前
  正在使用的策略时同步主窗口与调度器实例。
- 新建策略自动复制模板，并把类名 / name 替换成新策略名，保证可独立编辑。
"""
import os, re
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
    QListWidget, QListWidgetItem, QMessageBox, QInputDialog,
    QPlainTextEdit, QSplitter, QComboBox, QWidget, QShortcut,
)
from PyQt5.QtGui import QFont, QFontDatabase, QKeySequence
from PyQt5.QtCore import Qt

# 模板文件路径（用于新建策略时复制）
# 优先用随程序发布的空白骨架 assets/strategy_template.py —— 发布包不含策略源码，
# 异机新装时 strategies/ 下没有【模板】，必须能回落到骨架，否则「新建策略」会失败。
_HERE = os.path.dirname(__file__)
_TEMPLATE_PATH = os.path.join(_HERE, "..", "assets", "strategy_template.py")
_LEGACY_TEMPLATE_PATH = os.path.join(_HERE, "..", "strategies", "【模板】放量突破", "strategy.py")


def template_path() -> str:
    """返回可用的策略模板路径：优先空白骨架，其次旧的【模板】策略文件。"""
    for path in (_TEMPLATE_PATH, _LEGACY_TEMPLATE_PATH):
        if os.path.isfile(path):
            return path
    return _TEMPLATE_PATH


def sanitize_class_name(display_name: str) -> str:
    """把显示名转成合法的 Python 类名（支持中文，去掉特殊字符）。"""
    name = re.sub(r"\W", "_", display_name.strip()) or "MyStrategy"
    if name[0].isdigit():
        name = "Strategy_" + name
    return name


def build_strategy_code(template: str, display_name: str, class_name: str = "") -> str:
    """复制模板生成新策略代码：替换类名与 name 属性为当前策略名。"""
    code = template
    cls = class_name or sanitize_class_name(display_name)
    # 替换首个类定义行的类名（保留原缩进与继承括号）
    code = re.sub(r"(?m)^class\s+\w+", "class " + cls, code, count=1)
    # 替换首个 name = "..."（即策略显示名）
    m = re.search(r"(?m)^(\s*name\s*=\s*)([\"'])(.*?)(\2)", code)
    if m:
        quote = m.group(2)
        safe = display_name.replace("\\", "\\\\").replace(quote, "\\" + quote)
        code = code[:m.start(3)] + safe + code[m.end(3):]
    return code


class StrategyManagerDialog(QDialog):
    """策略管理——左列选择策略，右栏打开内容编辑；支持新建/删除/重命名。"""

    def __init__(self, main_window=None, parent=None, strategies_dir=None):
        super().__init__(parent or main_window)
        self._mw = main_window
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self._strategies_dir = strategies_dir or os.path.join(base_dir, "strategies")
        self.setWindowTitle("策略管理")
        self.resize(1020, 660)

        self._current_key = None      # 列表项 UserRole：文件夹名或 .py 主干名
        self._current_abs = None      # 当前正在编辑的完整文件路径
        self._dirty = False           # 编辑器是否有未保存修改
        self._loading_list = False
        self._loading_editor = False

        self._init_ui()
        self._refresh_list()

    # ── UI ──
    def _init_ui(self):
        lay = QVBoxLayout(self)
        hint = QLabel("左侧选择策略即可打开内容编辑；改完点「保存修改」（或 Ctrl+S）写回磁盘并生效。")
        hint.setStyleSheet("color: #6e7781;")
        lay.addWidget(hint)

        splitter = QSplitter(Qt.Horizontal)
        # 左：策略列表
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        title = QLabel("已安装的策略")
        f = QFont()
        f.setBold(True)
        title.setFont(f)
        lv.addWidget(title)
        self._list = QListWidget()
        self._list.setStyleSheet(
            "QListWidget { font-size: 15px; }"
            "QListWidget::item { padding: 8px 10px; }"
        )
        lv.addWidget(self._list)
        splitter.addWidget(left)
        splitter.setStretchFactor(0, 2)

        # 右：编辑器
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        self._lbl_info = QLabel("未选择策略")
        self._lbl_info.setStyleSheet("font-weight: bold;")
        head.addWidget(self._lbl_info)
        head.addStretch(1)
        head.addWidget(QLabel("编辑文件:"))
        self._file_combo = QComboBox()
        self._file_combo.setMinimumWidth(180)
        head.addWidget(self._file_combo)
        rv.addLayout(head)
        self._editor = QPlainTextEdit()
        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        mono.setPointSize(10)
        self._editor.setFont(mono)
        self._editor.setTabStopDistance(4 * self._editor.fontMetrics().horizontalAdvance(" "))
        self._editor.setPlaceholderText("选择一个策略后，这里显示 strategy.py 内容，可直接修改后保存。")
        rv.addWidget(self._editor, 1)
        self._lbl_status = QLabel("")
        rv.addWidget(self._lbl_status)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 5)
        lay.addWidget(splitter, 1)

        btn_row = QHBoxLayout()
        btn_new = QPushButton("+ 新建策略")
        btn_new.clicked.connect(self._on_new)
        btn_row.addWidget(btn_new)
        btn_new.setWhatsThis("输入策略名称（中文即可），自动复制模板生成完整策略代码并出现在编辑区。")

        btn_rename = QPushButton("重命名")
        btn_rename.clicked.connect(self._on_rename)
        btn_row.addWidget(btn_rename)
        btn_rename.setWhatsThis("修改策略显示名，文件夹名也会同步更新。")

        btn_import = QPushButton("导入策略包")
        btn_import.clicked.connect(self._on_import)
        btn_row.addWidget(btn_import)
        btn_import.setWhatsThis(
            "从 zip 导入策略：把「策略名/strategy.py」这样的文件夹打包成 zip，"
            "选中即可导入；同名策略会先问你覆盖还是跳过。")

        btn_del = QPushButton("删除")
        btn_del.clicked.connect(self._on_delete)
        btn_row.addWidget(btn_del)
        btn_del.setWhatsThis("删除整个策略文件夹（含标注数据），不可恢复。")

        btn_reveal = QPushButton("打开文件夹")
        btn_reveal.clicked.connect(self._on_reveal)
        btn_row.addWidget(btn_reveal)
        btn_reveal.setWhatsThis("在系统文件管理器中打开该策略所在位置。")

        btn_row.addStretch()
        btn_save = QPushButton("保存修改")
        btn_save.clicked.connect(self._on_save)
        btn_save.setStyleSheet("font-weight: bold; padding: 4px 18px;")
        btn_row.addWidget(btn_save)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

        self._list.currentRowChanged.connect(self._on_row_changed)
        self._list.itemDoubleClicked.connect(self._on_double_clicked)
        self._file_combo.currentIndexChanged.connect(self._on_file_switched)
        self._editor.textChanged.connect(self._on_text_changed)
        QShortcut(QKeySequence.Save, self, activated=self._on_save)

    def _btn_style(self):
        return "QPushButton { padding: 4px 12px; }"

    # ── 列表 / 文件加载 ──
    def _refresh_list(self, select_key=None):
        """重建策略列表，尽量保持当前选择。"""
        self._loading_list = True
        self._list.blockSignals(True)
        self._list.clear()
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(self._strategies_dir)
        want = select_key or self._current_key
        keys = list(mgr.list_strategies().keys())
        for sname in keys:
            fpath = os.path.join(self._strategies_dir, sname)
            display = self._extract_name(fpath)
            tag = " [打分器]" if (os.path.isdir(fpath)
                                  and os.path.exists(os.path.join(fpath, "scorer.py"))) else ""
            item = QListWidgetItem(f"{display}{tag}")
            item.setData(Qt.UserRole, sname)
            self._list.addItem(item)
            if want is not None and sname == want:
                self._list.setCurrentItem(item)
        if self._list.currentItem() is None and self._list.count():
            self._list.setCurrentRow(0)
        self._list.blockSignals(False)
        self._loading_list = False
        if self._list.currentItem() is not None:
            self._load_editor(self._list.currentItem().data(Qt.UserRole))

    def _selected_key(self):
        item = self._list.currentItem()
        return item.data(Qt.UserRole) if item is not None else None

    def _files_of(self, key: str):
        """返回该策略可编辑文件 [(显示名, 绝对路径)]。"""
        folder = os.path.join(self._strategies_dir, key)
        if os.path.isdir(folder):
            files = []
            sp = os.path.join(folder, "strategy.py")
            if os.path.exists(sp):
                files.append(("strategy.py", sp))
            scp = os.path.join(folder, "scorer.py")
            if os.path.exists(scp):
                files.append(("scorer.py", scp))
            return files
        fp = os.path.join(self._strategies_dir, key + ".py")
        if os.path.exists(fp):
            return [("strategy.py", fp)]
        return []

    def _load_editor(self, key):
        files = self._files_of(key)
        if not files:
            self._current_key = key
            self._current_abs = None
            self._lbl_info.setText(key)
            self._loading_editor = True
            self._editor.setPlaceholderText("该策略没有可编辑的代码文件。")
            self._editor.setPlainText("")
            self._loading_editor = False
            self._dirty = False
            return
        self._current_key = key
        self._file_combo.blockSignals(True)
        self._file_combo.clear()
        for label, path in files:
            self._file_combo.addItem(label, path)
        self._file_combo.setCurrentIndex(0)
        self._file_combo.blockSignals(False)
        self._load_current_file()

    def _load_current_file(self):
        path = self._file_combo.currentData()
        self._current_abs = path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                content = fh.read()
        except Exception as e:
            content = ""
            self._lbl_status.setText(f"读取失败: {e}")
        self._loading_editor = True
        self._editor.setPlainText(content)
        self._loading_editor = False
        self._dirty = False
        fname = os.path.basename(path)
        display = self._extract_name(os.path.dirname(path)) if fname == "strategy.py" else self._current_key
        self._editor.setPlaceholderText("选择一个策略后，这里显示 strategy.py 内容，可直接修改后保存。")
        self._lbl_info.setText(f"{display}  ·  {fname}")
        self._lbl_status.setText("")

    # ── 事件 ──
    def _on_row_changed(self, row):
        if self._loading_list or row < 0:
            return
        item = self._list.item(row)
        if item is None:
            return
        key = item.data(Qt.UserRole)
        if key == self._current_key:
            return
        if not self._confirm_save():
            self._restore_selection()
            return
        self._load_editor(key)

    def _restore_selection(self):
        self._loading_list = True
        self._list.blockSignals(True)
        for i in range(self._list.count()):
            it = self._list.item(i)
            if it.data(Qt.UserRole) == self._current_key:
                self._list.setCurrentItem(it)
                return
        if self._list.count():
            self._list.setCurrentRow(0)
        self._list.blockSignals(False)
        self._loading_list = False

    def _on_double_clicked(self, _item):
        self._editor.setFocus()

    def _on_file_switched(self, _index):
        if self._loading_list or self._current_key is None:
            return
        old = self._current_abs
        if not self._confirm_save():
            self._file_combo.blockSignals(True)
            for i in range(self._file_combo.count()):
                if self._file_combo.itemData(i) == old:
                    self._file_combo.setCurrentIndex(i)
                    break
            self._file_combo.blockSignals(False)
            return
        self._load_current_file()

    def _on_text_changed(self):
        if self._loading_editor:
            return
        if not self._dirty:
            self._dirty = True
            self._lbl_status.setText("⚠ 内容已修改，尚未保存（Ctrl+S 保存）")

    # ── 保存 ──
    def _confirm_save(self) -> bool:
        """未保存修改时弹窗：保存/放弃/取消。返回 True 表示可以继续。"""
        if not self._dirty:
            return True
        ret = QMessageBox.question(
            self, "未保存的修改",
            "当前文件有未保存的修改，是否先保存？",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes)
        if ret == QMessageBox.Yes:
            return self._on_save()
        if ret == QMessageBox.No:
            self._dirty = False
            return True
        return False

    def _on_save(self) -> bool:
        key = self._current_key
        path = self._current_abs
        if not key or not path:
            return True
        code = self._editor.toPlainText()
        try:
            compile(code, path, "exec")
        except SyntaxError as e:
            QMessageBox.warning(
                self, "无法保存",
                f"代码存在语法错误，已取消保存：\n\n{e}")
            return False
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(code)
        except Exception as e:
            QMessageBox.warning(self, "保存失败", f"写入文件失败：\n{e}")
            return False

        is_principal = os.path.basename(path) == "strategy.py"
        if is_principal:
            # 尝试重新加载，及时暴露运行时问题
            try:
                from engine.strategy_manager import StrategyManager
                mgr = StrategyManager(self._strategies_dir)
                cls, _scorer = mgr.load_strategy(key)
                if cls is None:
                    raise RuntimeError("未在文件里找到可用的策略类（需继承 Strategy 并实现 prefilter/evaluate）")
            except Exception as e:
                QMessageBox.warning(
                    self, "已保存但加载失败",
                    f"文件已写回，但重新加载失败，请修正后再试：\n{e}")
        self._dirty = False
        self._lbl_status.setText("✓ 已保存并写回磁盘")
        # 名称与文件夹不一致时提示同步（避免重名/错名问题）
        new_key = key
        if is_principal and os.path.isdir(os.path.join(self._strategies_dir, key)):
            attr = self._extract_name(os.path.join(self._strategies_dir, key))
            if attr and attr != key:
                ret = QMessageBox.question(
                    self, "名称不一致",
                    f"策略文件里 name = 「{attr}」，与文件夹名「{key}」不一致。\n"
                    "是否把文件夹同步重命名为「{attr}」？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
                if ret == QMessageBox.Yes:
                    dst = os.path.join(self._strategies_dir, attr)
                    src = os.path.join(self._strategies_dir, key)
                    if os.path.exists(dst):
                        QMessageBox.warning(self, "无法同步", f"文件夹「{attr}」已存在，未改名")
                    else:
                        try:
                            os.rename(src, dst)
                            new_key = attr
                        except Exception as e:
                            QMessageBox.warning(self, "无法同步", f"文件夹改名失败：{e}")
        self._reload_main_window(new_key)
        self._refresh_list(select_key=new_key)
        self._load_editor(new_key)
        return True

    # ── 新建 / 重命名 / 删除 / 打开位置 ──
    def _on_new(self):
        if not self._confirm_save():
            return
        from PyQt5.QtWidgets import QFormLayout, QLineEdit, QDialogButtonBox
        dlg = QDialog(self)
        dlg.setWindowTitle("新建策略")
        dlg.resize(380, 110)
        fl = QFormLayout(dlg)
        name_edit = QLineEdit()
        name_edit.setPlaceholderText("例: 我的新策略")
        fl.addRow("策略名称:", name_edit)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        fl.addRow(btns)
        if dlg.exec_() != QDialog.Accepted:
            return
        display_name = name_edit.text().strip()
        if not display_name:
            QMessageBox.warning(self, "提示", "策略名称不能为空")
            return
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(self._strategies_dir)
        if display_name in mgr.list_strategies():
            QMessageBox.warning(self, "提示", f"策略「{display_name}」已存在")
            return
        tpl_path = template_path()
        if not os.path.exists(tpl_path):
            QMessageBox.warning(self, "提示", f"模板文件不存在: {tpl_path}")
            return
        try:
            with open(tpl_path, "r", encoding="utf-8-sig") as fh:
                template = fh.read()
        except Exception as e:
            QMessageBox.warning(self, "提示", f"读取模板失败: {e}")
            return
        class_name = sanitize_class_name(display_name)
        code = build_strategy_code(template, display_name, class_name)
        try:
            mgr.create_strategy(display_name, strategy_template=code)
        except Exception as e:
            QMessageBox.warning(self, "错误", f"创建策略失败: {e}")
            return
        self._mw_log(f"[策略] 新建: {display_name}")
        self._reload_main_window(display_name)
        self._refresh_list(select_key=display_name)
        self._load_editor(display_name)

    def _on_rename(self):
        key = self._selected_key()
        if not key:
            QMessageBox.information(self, "提示", "请先选中一个策略")
            return
        if not self._confirm_save():
            return
        fpath = os.path.join(self._strategies_dir, key)
        old_name = self._extract_name(fpath)
        new_name, ok = QInputDialog.getText(
            self, "重命名策略", "新的显示名:", text=old_name)
        if not ok or not new_name.strip():
            return
        new_name = new_name.strip()
        mw = self._mw
        old_inst = getattr(mw, "_strategies", {}).get(old_name)
        old_hashes = []
        for fname in ("_analysis_strategy_hash", "_analysis_strategy_hash_legacy"):
            fn = getattr(mw, fname, None)
            try:
                old_hashes.append(fn(old_inst) if callable(fn) and old_inst is not None else "")
            except Exception:
                old_hashes.append("")
        try:
            if os.path.isdir(fpath):
                sp = os.path.join(fpath, "strategy.py")
                with open(sp, "r", encoding="utf-8-sig") as fh:
                    content = fh.read()
                content = content.replace(f'name = "{old_name}"', f'name = "{new_name}"')
                content = content.replace(f"name = '{old_name}'", f'name = "{new_name}"')
                with open(sp, "w", encoding="utf-8") as fh:
                    fh.write(content)
                new_fpath = os.path.join(self._strategies_dir, new_name)
                if new_fpath != fpath and not os.path.exists(new_fpath):
                    os.rename(fpath, new_fpath)
            else:
                with open(fpath, "r", encoding="utf-8-sig") as fh:
                    content = fh.read()
                content = content.replace(f'name = "{old_name}"', f'name = "{new_name}"')
                content = content.replace(f"name = '{old_name}'", f'name = "{new_name}"')
                with open(fpath, "w", encoding="utf-8") as fh:
                    fh.write(content)
        except Exception as e:
            QMessageBox.warning(self, "错误", f"重命名失败: {e}")
            return
        self._migrate_saved_params(old_name, new_name)
        self._mw_log(f"[策略] 重命名: {old_name} -> {new_name}")
        self._reload_main_window(new_name)
        self._refresh_list(select_key=new_name)
        self._load_editor(new_name)
        if new_name != old_name:
            try:
                new_inst = getattr(self._mw, "_strategies", {}).get(new_name)
                new_hashes = []
                for fname in ("_analysis_strategy_hash",
                              "_analysis_strategy_hash_legacy"):
                    fn = getattr(self._mw, fname, None)
                    new_hashes.append(
                        fn(new_inst) if callable(fn) and new_inst is not None else "")
                if all(old_hashes) and all(new_hashes):
                    from engine.archive_cleanup import migrate_analysis_archive_strategy
                    try:
                        base_dir = self._mw._analysis_base_dir
                    except Exception:
                        from config import ROOT_DIR
                        base_dir = str(ROOT_DIR)
                    hmap = {old_hashes[i]: new_hashes[i]
                            for i in range(len(old_hashes))
                            if old_hashes[i] != new_hashes[i]}
                    moved = migrate_analysis_archive_strategy(
                        base_dir, old_name, new_name, hmap)
                    if moved.get("moved"):
                        self._mw_log(
                            f"[分析] 已迁移改名策略的历史归档 {moved['moved']} 个日期")
            except Exception:
                pass

    def _migrate_saved_params(self, old_name: str, new_name: str) -> None:
        """重命名后把已保存的参数覆盖迁到新名下，否则参数会悄悄回到默认值。"""
        mw = self._mw
        settings = getattr(mw, "_settings", None) if mw is not None else None
        if settings is None or not old_name or old_name == new_name:
            return
        old_key = "strategy_params/" + old_name
        raw = settings.value(old_key)
        if not raw:
            return
        settings.setValue("strategy_params/" + new_name, raw)
        settings.remove(old_key)

    # ── 导入策略包（zip）──────────────────────────────────────────────
    def _on_import(self):
        """从 zip 导入策略文件夹；同名策略先问覆盖还是跳过。"""
        if not self._confirm_save():
            return
        from PyQt5.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "选择策略包", "", "策略包 (*.zip)")
        if not path:
            return
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(self._strategies_dir)
        existing = set(mgr.list_strategies())
        # 先探一次包里有哪些策略名，好问「覆盖/跳过」
        overwrite = False
        try:
            preview = mgr.import_zip(path, overwrite=False)
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        clashes = [n for n in preview["skipped"] if n in existing]
        if clashes:
            reply = QMessageBox.question(
                self, "策略已存在",
                "以下策略已存在：\n  " + "、".join(clashes) +
                "\n\n是否用包里的版本覆盖？（选「否」则保留本地版本）",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            overwrite = reply == QMessageBox.Yes
            if overwrite:
                try:
                    preview = mgr.import_zip(path, overwrite=True)
                except Exception as e:
                    QMessageBox.warning(self, "导入失败", str(e))
                    return
        imported = preview.get("imported") or []
        skipped = preview.get("skipped") or []
        blocked = preview.get("blocked") or []
        self._mw_log(f"[策略] 导入包: 新增 {len(imported)} 个"
                     f"{('，跳过 ' + str(len(skipped))) if skipped else ''}"
                     f"{('，忽略 ' + str(len(blocked)) + ' 个非策略文件') if blocked else ''}")
        msg = "已导入：" + ("、".join(imported) if imported else "（无）")
        if skipped:
            msg += "\n已跳过（同名保留本地）：" + "、".join(skipped)
        if blocked:
            msg += f"\n忽略 {len(blocked)} 个非策略文件（仅支持 .py/.json 等）"
        QMessageBox.information(self, "导入完成", msg)
        if imported:
            self._reload_main_window(imported[-1])
        self._refresh_list(select_key=(imported[-1] if imported else None))

    def _on_delete(self):
        key = self._selected_key()
        if not key:
            QMessageBox.information(self, "提示", "请先选中一个策略")
            return
        if key == "【模板】放量突破":
            QMessageBox.warning(self, "提示", "模板文件不可删除")
            return
        display_name = self._extract_name(os.path.join(self._strategies_dir, key))
        current_name = ""
        mw = self._mw
        if mw is not None:
            cur = getattr(mw, "_current_strategy", None)
            if cur is not None:
                current_name = getattr(cur, "name", "")
        warn = f"确定要删除策略「{display_name}」吗？\n\n此操作不可恢复。"
        if display_name == current_name:
            warn += "\n\n⚠ 这是当前正在使用的策略！"
        reply = QMessageBox.question(
            self, "确认删除", warn,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(self._strategies_dir)
        if not mgr.delete_strategy(key):
            QMessageBox.warning(self, "错误", "删除失败")
            return
        self._mw_log(f"[策略] 已删除: {display_name}")
        if self._current_key == key:
            self._current_key = None
            self._current_abs = None
        self._reload_main_window(None)
        self._refresh_list()

    def _on_reveal(self):
        key = self._current_key or self._selected_key()
        if not key:
            return
        folder = os.path.join(self._strategies_dir, key)
        if not os.path.isdir(folder):
            folder = os.path.join(self._strategies_dir, key + ".py")
        if not os.path.exists(folder):
            QMessageBox.information(self, "提示", "找不到该策略文件")
            return
        try:
            os.startfile(os.path.dirname(folder) if os.path.isfile(folder) else folder)
        except Exception as e:
            QMessageBox.warning(self, "提示", f"无法打开文件夹: {e}")

    # ── 辅助 ──
    def _extract_name(self, fpath: str) -> str:
        """从策略文件/文件夹中提取策略 name 属性。"""
        target = fpath
        if os.path.isdir(fpath):
            target = os.path.join(fpath, "strategy.py")
        try:
            with open(target, "r", encoding="utf-8-sig") as fh:
                content = fh.read()
            m = re.search(r'name\s*=\s*"([^"]*)"', content)
            if m:
                return m.group(1)
            m = re.search(r"name\s*=\s*'([^']*)'", content)
            if m:
                return m.group(1)
        except Exception:
            pass
        return os.path.splitext(os.path.basename(fpath))[0]

    def _mw_log(self, msg):
        mw = self._mw
        if mw is None:
            return
        log = getattr(mw, "_log", None)
        if callable(log):
            try:
                log(msg)
            except Exception:
                pass

    def _reload_main_window(self, active_key=None):
        """重载主窗口策略列表；active_key 为正在使用的策略时同步当前实例与调度器。"""
        mw = self._mw
        if mw is None:
            return
        try:
            mw._load_strategies()
        except Exception:
            return
        combo = getattr(mw, "_strat_combo", None)
        strategies = getattr(mw, "_strategies", {}) or {}
        keys = list(strategies.keys())
        try:
            settings = getattr(mw, "_settings", None)
            saved = str(settings.value("strategy_name", "")) if settings is not None else ""
        except Exception:
            saved = ""
        if combo is not None:
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(keys)
            # 目标策略优先级：正在操作的那个 > 上次保存的 > 第一个。
            # 必须让「下拉框显示」与「实际生效的策略」一致：以前只 setCurrentText(saved)
            # 再切 active_key，会出现界面显示策略A、实际扫的是策略B。
            target = active_key if (active_key and active_key in keys) else (
                saved if saved in keys else (keys[0] if keys else ""))
            if target:
                combo.setCurrentText(target)
            combo.blockSignals(False)
        try:
            if target:
                mw._on_strategy_changed(target)
            elif not keys:
                # 策略被删/删空：必须清掉旧实例，否则会继续用已删除的策略扫描
                mw._current_strategy = None
                try:
                    mw.scheduler.strategy = None
                except Exception:
                    pass
        except Exception:
            pass

    def accept(self):
        if self._confirm_save():
            super().accept()

    def reject(self):
        if self._confirm_save():
            super().reject()
