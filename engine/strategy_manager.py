# -*- coding: utf-8 -*-
"""策略管理引擎——纯 Python，零 Qt 依赖。

职责：
  1. 扫描/创建/删除策略（兼容旧 .py + 新文件夹格式）
  2. 管理标注数据（原子写入）
  3. 构建/读取特征画像（中位数 + Q1/Q3）"""
import math
import os, json, importlib.util, shutil, inspect, zipfile
from pathlib import Path
import numpy as np

def _json_default(o):
    """json 序列化兜底：numpy 数值转原生类型。"""
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


# 导入策略包时允许解出的文件后缀（防止把 exe/dll 之类塞进程序目录）
_IMPORT_SUFFIXES = {".py", ".json", ".md", ".txt", ".csv", ".yaml", ".yml",
                    ".ini", ".pkl", ".npy", ".npz"}


def _safe_zip_rel(name: str):
    """zip 条目名 → 安全的相对路径；绝对路径/含 .. 的一律拒绝（返回 None）。"""
    rel = str(name or "").replace("\\", "/").lstrip("/")
    if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


class StrategyManager:
    """策略生命周期管理。"""

    def __init__(self, strategies_dir: str):
        self._root = Path(strategies_dir)

    # ── 策略列表 ──
    def list_strategies(self) -> dict:
        """返回 {name: {type: folder|file, path, has_scorer}}。兼容旧 .py + 新文件夹。"""
        result = {}
        if not self._root.is_dir():
            return result
        for item in sorted(self._root.iterdir()):
            if item.name.startswith("_") or item.name.startswith("."):
                continue
            if item.is_dir():
                sp = item / "strategy.py"
                scp = item / "scorer.py"
                if sp.is_file():
                    result[item.name] = {"type": "folder", "path": str(item), "has_scorer": scp.is_file()}
            elif item.suffix == ".py" and not item.name.startswith("__"):
                name = item.stem
                result[name] = {"type": "file", "path": str(item), "has_scorer": False}
        return result

    # ── 创建策略 ──
    def create_strategy(self, name: str, strategy_template: str = "", scorer_template: str = "") -> str:
        """创建策略文件夹，含 strategy.py、scorer.py、annotations/。返回路径。"""
        folder = self._root / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "annotations").mkdir(exist_ok=True)
        if not strategy_template:
            strategy_template = _DEFAULT_STRATEGY_TEMPLATE.format(name=name)
        (folder / "strategy.py").write_text(strategy_template, encoding="utf-8")
        if scorer_template:
            (folder / "scorer.py").write_text(scorer_template, encoding="utf-8")
        return str(folder)

    # ── 导入策略包（zip）──────────────────────────────────────────────
    def import_zip(self, zip_path: str, overwrite: bool = False) -> dict:
        """从 zip 导入策略文件夹。

        支持的包结构（自动识别公共前缀层）：
           策略名/strategy.py            ← 单个或多个策略直接打包
           strategies/策略名/strategy.py ← 整个 strategies 目录打包
           外层目录/策略名/strategy.py   ← 外面多套了一层也行

        安全：拒绝绝对路径与 `..`（防目录穿越）；只解出白名单后缀的文件。

        :return: {"imported": [名称...], "skipped": [名称...], "blocked": [条目...]}
        """
        imported, skipped, blocked = [], [], []
        path = Path(str(zip_path))
        if not path.is_file():
            raise FileNotFoundError(f"找不到更新包: {zip_path}")
        self._root.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path) as zf:
            entries = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = _safe_zip_rel(info.filename)
                if rel is None:
                    blocked.append(info.filename)
                    continue
                if Path(rel).suffix.lower() not in _IMPORT_SUFFIXES:
                    blocked.append(info.filename)
                    continue
                entries.append((rel, info))
            if not entries:
                raise ValueError("压缩包里没有可导入的策略文件（需要 strategy.py）")
            # 找出所有「策略根」= strategy.py 所在目录
            roots = []
            for rel, _info in entries:
                parts = rel.split("/")
                if parts[-1] == "strategy.py" and len(parts) >= 2:
                    roots.append("/".join(parts[:-1]))
            roots = sorted(set(roots))
            if not roots:
                raise ValueError("压缩包里没有找到 strategy.py，无法识别策略")
            for root in roots:
                name = root.split("/")[-1]
                target = self._root / name
                if target.exists() and not overwrite:
                    skipped.append(name)
                    continue
                for rel, info in entries:
                    if not rel.startswith(root + "/"):
                        continue
                    sub = rel[len(root) + 1:]
                    dst = target / sub
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(dst, "wb") as out:
                        shutil.copyfileobj(src, out)
                (target / "annotations").mkdir(exist_ok=True)
                imported.append(name)
        return {"imported": imported, "skipped": skipped, "blocked": blocked}

    # ── 删除策略 ──
    def delete_strategy(self, name: str) -> bool:
        """删除策略文件夹。旧 .py 文件也支持。返回是否成功。"""
        folder = self._root / name
        file = self._root / (name + ".py")
        if folder.is_dir():
            shutil.rmtree(folder)
            return True
        if file.is_file():
            file.unlink()
            return True
        return False

    # ── 加载策略 ──
    def load_strategy(self, name: str):
        """加载策略类和打分器。返回 (Strategy子类, Scorer实例|None)。"""
        folder = self._root / name
        file = self._root / (name + ".py")
        if folder.is_dir():
            sp = folder / "strategy.py"
            if not sp.is_file():
                return None, None
            strat_cls = self._import_class(sp, name)
            return strat_cls, self.load_scorer(name)
        elif file.is_file():
            strat_cls = self._import_class(file, name)
            return strat_cls, None
        return None, None

    def load_scorer(self, name: str):
        """加载策略打分器实例。无 scorer.py 或加载失败返回 None。"""
        scp = self._root / name / "scorer.py"
        if not scp.is_file():
            return None
        try:
            scorer_cls = self._import_class(scp, name + "_scorer")
            if scorer_cls is None:
                return None
            return scorer_cls()
        except Exception as e:
            print(f"[Scorer] 加载 {name} 打分器失败: {e}")
            return None

    def _import_class(self, path: Path, module_name: str):
        """从 .py 文件动态导入第一个可用的策略/打分器类。"""
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for attr_name in dir(mod):
            obj = getattr(mod, attr_name)
            # ???????????? import ?????/???
            if not isinstance(obj, type) or getattr(obj, "__module__", "") != module_name:
                continue
            if inspect.isabstract(obj):
                continue
            if hasattr(obj, "prefilter") and hasattr(obj, "evaluate"):
                return obj
            if attr_name.endswith("Scorer") and hasattr(obj, "score"):
                return obj
        return None

    # ── 标注 ──
    def get_annotations(self, name: str) -> list:
        """获取策略的所有标注数据。返回 [{date, code, label, ...}]。"""
        ad = self._root / name / "annotations"
        if not ad.is_dir():
            return []
        results = []
        for f in sorted(ad.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                date_str = f.stem
                for label_key in ["correct", "wrong"]:
                    for item in data.get(label_key, []):
                        item["date"] = date_str
                        item["label"] = "正确" if label_key == "correct" else "错误"
                        results.append(item)
            except Exception:
                continue
        return results

    def add_annotation(self, name: str, date: str, code: str, label: str, signal: dict = None) -> bool:
        """添加一条标注（原子写入）。date: YYYYMMDD, label: 正确/错误。"""
        ad = self._root / name / "annotations"
        ad.mkdir(parents=True, exist_ok=True)
        fp = ad / f"{date}.json"
        data = {"correct": [], "wrong": []}
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                pass
        entry = {"code": code}
        entry["name"] = signal.get("name", "") if signal else ""
        entry["tag"] = signal.get("tag", "") if signal else ""
        feats = signal.get("features") if signal else None
        if feats:
            entry["features"] = feats
        key = "correct" if label == "正确" else "wrong"
        # 同 code 覆盖旧标注（以最近一次为准），保留已收集的特征
        old_feats = None
        for group in ("correct", "wrong"):
            for e in data[group]:
                if e.get("code") == code and e.get("features"):
                    old_feats = e["features"]
        for group in ("correct", "wrong"):
            data[group] = [e for e in data[group] if e.get("code") != code]
        if feats is None and old_feats is not None:
            entry["features"] = old_feats
        data[key].append(entry)
        tmp = str(fp) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=_json_default)
        os.replace(tmp, str(fp))
        return True

    def remove_annotation(self, name: str, code: str) -> int:
        """移除某策略下指定 code 的全部标注（所有日期）。返回移除条数。"""
        ad = self._root / name / "annotations"
        if not ad.is_dir():
            return 0
        removed = 0
        for fp in sorted(ad.glob("*.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            dirty = False
            for group in ("correct", "wrong"):
                before = len(data.get(group, []))
                data[group] = [e for e in data.get(group, []) if e.get("code") != code]
                removed += before - len(data[group])
                dirty = dirty or len(data[group]) < before
            if not dirty:
                continue
            tmp = str(fp) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, default=_json_default)
            os.replace(tmp, str(fp))
        return removed

    # ── 策略指纹（观察名单/归档判断策略是否变更用）────────────────────────
    def strategy_fingerprint(self, name: str, params=None,
                             strategies_root=None) -> str:
        """返回策略指纹：规范化后的 strategy.py/scorer.py 源码 + 当前参数。

        换行/BOM/行尾空白一律先规范化再参与哈希——纯格式改动不算策略变更；
        params 参与哈希，参数调整会触发依赖方（如 A 日观察名单）自动重建。
        源码缺失时只哈希名称+参数（保证外部构造的策略对象仍可比较）。
        """
        return strategy_fingerprint(name, params=params,
                                    strategies_root=strategies_root)
    # ── 画像 ──
    def get_profile(self, name: str) -> dict | None:
        """读取策略的画像 profile.json。"""
        fp = self._root / name / "profile.json"
        if not fp.is_file():
            return None
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            return None

    def build_profile(self, name: str, min_samples: int = 20, min_wrong: int = 10) -> dict | None:
        """从标注数据构建画像。正确标注数 >= min_samples 才生效。
        统计正确/错误两组的特征分布，写入 profile.json。
        返回 profile dict 或 None。"""
        annotations = self.get_annotations(name)
        corrects = [a for a in annotations if a.get("label") == "正确"]
        wrongs = [a for a in annotations if a.get("label") == "错误"]
        if len(corrects) < min_samples:
            return None

        def _collect(group):
            out = {}
            for a in group:
                feats = a.get("features", {})
                if not feats:
                    continue
                for k, v in feats.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                        out.setdefault(k, []).append(v)
            return out

        def _stats(vals):
            arr = np.array(vals)
            return {
                "median": float(np.median(arr)),
                "q1": float(np.percentile(arr, 25)),
                "q3": float(np.percentile(arr, 75)),
            }

        cfeats = _collect(corrects)
        wfeats = _collect(wrongs)
        features = {}
        for k, vals in cfeats.items():
            entry = {"correct": _stats(vals)}
            if k in wfeats and len(wfeats[k]) >= min_wrong:
                entry["wrong"] = _stats(wfeats[k])
            features[k] = entry
        profile = {
            "generated_at": "",
            "samples": {"correct": len(corrects), "wrong": len(wrongs)},
            "features": features,
        }
        fp = self._root / name / "profile.json"
        tmp = str(fp) + ".tmp"
        import datetime
        profile["generated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(fp))
        return profile

# ── 默认策略模板 ──
_DEFAULT_STRATEGY_TEMPLATE = """# -*- coding: utf-8 -*-
from domain.strategy import Strategy
import pandas as pd

class {name}(Strategy):
    name = "{name}"
    params = {{}}

    def prefilter(self, df: pd.DataFrame) -> bool:
        if df is None or len(df) < 100:
            return False
        return True

    def evaluate(self, code: str, df: pd.DataFrame, target_date: str, check_bottom: bool = True):
        # TODO: 实现选股逻辑
        return None

    @staticmethod
    def validate_methods():
        return []
"""


# ── 模块级指纹工具（无 Qt 依赖，供调度器/UI 共用）──────────────────────

def _norm_source_bytes(path) -> bytes:
    """读取策略源码并规范化：去 BOM、统一换行、去行尾空白与尾部空行。"""
    p = Path(str(path))
    try:
        raw = p.read_bytes()
    except OSError:
        return b""
    try:
        text = raw.decode("utf-8-sig", errors="surrogateescape")
    except Exception:
        return raw
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines).encode("utf-8", errors="surrogateescape")


def strategy_fingerprint(name: str, params=None, strategies_root=None) -> str:
    """规范化策略指纹（strategy.py + scorer.py + params）。"""
    import hashlib
    import json as _json
    h = hashlib.sha256()
    h.update(str(name).encode("utf-8", errors="surrogateescape"))
    if strategies_root:
        base = Path(str(strategies_root))
        sp = base / str(name) / "strategy.py"
        if not sp.is_file():
            sp = base / (str(name) + ".py")
        if sp.is_file():
            h.update(b"strategy:")
            h.update(_norm_source_bytes(sp))
        scp = base / str(name) / "scorer.py"
        if scp.is_file():
            h.update(b"scorer:")
            h.update(_norm_source_bytes(scp))
    try:
        effective = {
            k: (v.get("value") if isinstance(v, dict) else v)
            for k, v in sorted((params or {}).items())
        }
        h.update(b"params:")
        h.update(_json.dumps(effective, sort_keys=True,
                             ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass
    return h.hexdigest()
