# -*- coding: utf-8 -*-
"""安全清理已经找不到对应策略的历史分析归档。

只处理带 strategy_hash 的 __分析.meta.json__（且 date 目录有分析.json）：
- hash 仍属于任一现行策略（含隐藏模板和旧口径指纹）→ 保留；
- 无 meta / 无 hash → 信息不足，保留，避免误删旧数据；
- 只有“hash 明确不属于任何现存策略”的日期归档才会被移入隔离区。

隔离 = 从 data_analysis/<策略>/<日期> 移到
data_analysis/_orphaned_archive/<时间戳>/<策略>/<日期>/ 并写 manifest.json。
不是永久删除，出问题可以按 manifest 移回。清理前应在重命名流程中先迁移归档，
确保“只是改名”的历史分析不会被当作孤儿。
"""
import json
import os
import shutil
import time

DATE_LEN = 10


def _is_date_dir(name):
    return (len(str(name)) == DATE_LEN and str(name)[4] == "_"
            and str(name).replace("_", "").isdigit())


def _data_root(base_dir):
    return os.path.join(str(base_dir), "data_analysis")


def find_orphaned_analysis_dates(base_dir, keep_hashes):
    """返回 hash 明确不属于 keep_hashes 的日期分析归档（只读，不改文件）。"""
    keep = {str(h).strip() for h in (keep_hashes or ()) if str(h).strip()}
    if not keep:
        # 没拿到任何当前指纹时绝不据此删除/隔离任何东西。
        return []
    root = _data_root(base_dir)
    if not os.path.isdir(root):
        return []
    candidates = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    for sname in names:
        if sname == "回测" or sname == "_orphaned_archive" or sname.startswith("."):
            continue
        sdir = os.path.join(root, sname)
        if not os.path.isdir(sdir):
            continue
        try:
            dates = sorted(os.listdir(sdir))
        except OSError:
            continue
        for date_str in dates:
            if not _is_date_dir(date_str):
                continue
            ddir = os.path.join(sdir, date_str)
            if not os.path.isdir(ddir):
                continue
            meta_path = os.path.join(ddir, "分析.meta.json")
            analysis_path = os.path.join(ddir, "分析.json")
            if not os.path.isfile(meta_path) or not os.path.isfile(analysis_path):
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                h = str(meta.get("strategy_hash") or "").strip()
            except (OSError, ValueError, TypeError):
                continue
            if not h or h in keep:
                continue
            candidates.append({"strategy": sname, "date": date_str,
                                "strategy_hash": h, "path": ddir})
    return candidates


def quarantine_orphaned_analysis(base_dir, keep_hashes, *, apply=False,
                                 stamp=None):
    """把孤立日期归档移到隔离区（默认只预演）；返回计数与清单。"""
    candidates = find_orphaned_analysis_dates(base_dir, keep_hashes)
    result = {"apply": bool(apply), "candidate_count": len(candidates),
              "moved": 0, "candidates": candidates, "quarantine_dir": ""}
    if not apply or not candidates:
        return result

    stamp = str(stamp or time.strftime("%Y%m%d-%H%M%S"))
    qbase = os.path.join(_data_root(base_dir), "_orphaned_archive", stamp)
    for item in candidates:
        src = item["path"]
        dst = os.path.join(qbase, item["strategy"], item["date"])
        try:
            if not os.path.isdir(src):
                continue
            if os.path.exists(dst):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            result["moved"] += 1
        except OSError:
            continue
    if result["moved"]:
        result["quarantine_dir"] = qbase
        os.makedirs(qbase, exist_ok=True)
        try:
            with open(os.path.join(qbase, "manifest.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"created_at": stamp, "moved": result["moved"],
                           "items": candidates}, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
        # 清掉已经被搬空的策略归档目录（不删非空目录）
        for sname in {c["strategy"] for c in candidates}:
            sdir = os.path.join(_data_root(base_dir), sname)
            try:
                if os.path.isdir(sdir) and not os.listdir(sdir):
                    os.rmdir(sdir)
            except OSError:
                pass
    return result


def migrate_analysis_archive_strategy(base_dir, old_name, new_name,
                                      hash_map):
    """改名后把旧名归档迁到新名，并重写策略 hash；冲突则保留旧目录不覆盖。"""
    if not old_name or not new_name or old_name == new_name:
        return {"moved": 0, "conflicts": 0, "updated": 0}
    root = _data_root(base_dir)
    src = os.path.join(root, str(old_name).replace(" ", "_"))
    dst = os.path.join(root, str(new_name).replace(" ", "_"))
    result = {"moved": 0, "conflicts": 0, "updated": 0}
    if not os.path.isdir(src):
        return result
    mapping = {str(k): str(v) for k, v in (hash_map or {}).items()
               if k and v and str(k) != str(v)}

    os.makedirs(dst, exist_ok=True)
    moved_dirs = []
    for name in sorted(os.listdir(src)):
        sp = os.path.join(src, name)
        dp = os.path.join(dst, name)
        if os.path.exists(dp):
            result["conflicts"] += 1
            continue
        try:
            shutil.move(sp, dp)
            moved_dirs.append(dp)
            result["moved"] += 1
        except OSError:
            result["conflicts"] += 1

    for dd in moved_dirs:
        if not _is_date_dir(os.path.basename(dd)):
            continue
        meta_path = os.path.join(dd, "分析.meta.json")
        if not os.path.isfile(meta_path):
            continue
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            h = str(meta.get("strategy_hash") or "")
            if h not in mapping:
                continue
            meta["strategy_hash"] = mapping[h]
            tmp = meta_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            os.replace(tmp, meta_path)
            result["updated"] += 1
        except (OSError, ValueError):
            pass

    try:
        if os.path.isdir(src) and not os.listdir(src):
            os.rmdir(src)
    except OSError:
        pass
    return result
