# -*- coding: utf-8 -*-
"""一键更新：远端检查、下载校验、staging、应用与依赖补齐。

约束：只用标准库，不 import PyQt5 / pandas —— 应用更新时本模块要由独立的
python.exe 进程运行（见 spawn_helper），不能持有 Qt 或数据依赖。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Iterable, Optional, Sequence

# 统一网络出口：它只依赖标准库（不 import PyQt5/pandas），所以本模块仍可由独立
# python.exe 助手进程安全导入。改这里的原因：urllib 默认 opener 读系统代理，
# Clash 退出后残留的 127.0.0.1:7890 会让"一键更新"检查/下载直接连接被拒（10061）。
from domain import net_egress

# 发布仓已迁到「公开」的 YouLingV4-release（只含程序，不含策略源码）：
# 公开仓不需要更新令牌，其它电脑也能一键更新。
RELEASE_REPO = "HuLingxin/YouLingV4-release"
API_LATEST_URL = f"https://api.github.com/repos/{RELEASE_REPO}/releases/latest"
UPDATE_ASSET_NAME = "update.json"
PACKAGE_METADATA_FILES = ("version.json", "files.list")
REQUIRED_PACKAGE_FILES = ("config.py", "main.py")
USER_AGENT = "YouLingV4-Updater"
PIP_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"

MANIFEST_REL = "data/installed_files.json"
UPDATE_TEMP_REL = os.path.join("temp", "update")
APPLY_RESULT_REL = os.path.join(UPDATE_TEMP_REL, "apply_result.json")
UPDATES_DIR_NAME = "updates"
UPDATES_README_NAME = "说明.txt"

# 更新链路永不触碰的路径（正斜杠、前缀匹配）
# 注：updates/ 不整体受保护——用户放进来的更新包从不出现在安装清单里，
# 因此永远不会被删除；只有 updates/说明.txt 允许随包更新（见 KEEP_FILES）。
KEEP_PREFIXES = ("market_data/", "logs/", "venv/", "temp/", "dist/",
                 # 策略源码私有：发布包已不含策略，更新时也绝不覆盖/删除用户策略
                 "strategies/")
KEEP_FILES = ("data/settings.ini", "data/installed_files.json", "updates/说明.txt")

_APP_VERSION_RE = re.compile(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']')


class UpdateError(Exception):
    """一键更新的可预期失败（网络、令牌、包结构、校验不通过）。"""


# ═══════════════════════════════════════════════
#  版本与清单
# ═══════════════════════════════════════════════

def normalize_version(text: str) -> tuple:
    """'V4.1.10' / 'v4.1.10' / '4.1.10' / 'v4.1.9-beta1' -> (4, 1, 10) / (4, 1, 9)。"""
    if not text:
        return ()
    head = str(text).strip().lstrip("Vv").split("-")[0]
    out = []
    for part in head.split("."):
        m = re.match(r"\d+", part.strip())
        if not m:
            break
        out.append(int(m.group()))
    return tuple(out)


def is_newer(remote: str, local: str) -> bool:
    """远端版本是否严格新于本地版本（按数字段比较，4.1.10 > 4.1.9）。"""
    remote_v, local_v = normalize_version(remote), normalize_version(local)
    if not remote_v or not local_v:
        return False
    return remote_v > local_v


def _rel(rel: str) -> str:
    return str(rel).replace("\\", "/").lstrip("/")


def is_protected(rel: str) -> bool:
    """该路径是否受保护（更新时既不覆盖也不删除）。"""
    r = _rel(rel)
    if r in KEEP_FILES:
        return True
    return any(r.startswith(p) for p in KEEP_PREFIXES)


def plan_apply(new_files: Iterable, prev_files: Iterable) -> dict:
    """新包文件全量覆盖；只删除「上一版装过、这一版没有、且不受保护」的文件。"""
    new = {_rel(f) for f in new_files if str(f).strip()}
    prev = {_rel(f) for f in prev_files if str(f).strip()}
    deletes = sorted(f for f in (prev - new) if not is_protected(f))
    return {"copy": sorted(new), "delete": deletes}


def scan_package_files(root_dir: str) -> list:
    """扫描发布包目录，返回相对路径清单（正斜杠；跳过包元数据与受保护路径）。"""
    out = []
    for base, _dirs, files in os.walk(root_dir):
        for name in files:
            full = os.path.join(base, name)
            rel = _rel(os.path.relpath(full, root_dir))
            if rel in PACKAGE_METADATA_FILES:
                continue
            out.append(rel)
    return sorted(out)


def load_installed_manifest(path: str) -> dict:
    """读取安装清单；缺失或损坏时返回 {}。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    files = data.get("files")
    data["files"] = (
        sorted(_rel(f) for f in files if str(f).strip())
        if isinstance(files, list) else []
    )
    return data


def save_installed_manifest(path: str, version: str, files: Sequence,
                            requirements_sha256: str = "") -> None:
    """写安装清单（原子替换），供下次更新精确删除被移除的文件。"""
    payload = {
        "version": str(version or ""),
        "files": sorted({_rel(f) for f in files if str(f).strip()}),
        "requirements_sha256": str(requirements_sha256 or ""),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ═══════════════════════════════════════════════
#  远端检查与下载
# ═══════════════════════════════════════════════

@dataclass
class ReleaseInfo:
    """远端最新发布版信息。无法从 update.json 取到时，size 用 zip 资产大小。"""

    version: str = ""
    tag: str = ""
    asset_name: str = ""
    asset_url: str = ""
    asset_api_url: str = ""
    size: int = 0
    sha256: str = ""
    notes: str = ""
    created_at: str = ""


def _headers(token: str = "", accept: str = "application/vnd.github+json") -> dict:
    head = {"User-Agent": USER_AGENT, "Accept": accept}
    if token:
        head["Authorization"] = f"token {token}"
    return head


def _open(url: str, token: str = "", timeout: int = 20, opener=None, accept: str = "",
          kind: str = net_egress.KIND_READ):
    """发一个 GET；``opener`` 可注入（测试用），默认走统一网络出口。

    ``kind`` 区分小 JSON 读取与 zip 下载（见 domain/net_egress.py 的换路红线）：
    读类可并行取先成功者，download 串行换路以免流量翻倍。
    """
    request = urllib.request.Request(url, headers=_headers(token, accept or "application/vnd.github+json"))
    if opener is not None:
        return opener(request, timeout=timeout)
    return net_egress.open_request(request, timeout=timeout, kind=kind)


def fetch_json(url: str, token: str = "", timeout: int = 20, opener=None,
               accept: str = "") -> dict:
    """GET 一个 JSON 端点；opener 可注入，便于测试。"""
    try:
        with _open(url, token, timeout, opener, accept=accept) as resp:
            raw = resp.read()
    except Exception as exc:
        raise UpdateError(f"请求失败: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise UpdateError(f"返回内容不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise UpdateError("返回内容不是 JSON 对象")
    return data


def fetch_asset_json(asset: dict, token: str = "", timeout: int = 20, opener=None) -> dict:
    """把一个 Release 资产的内容读为 JSON。

    私有仓库的 browser_download_url 不认令牌（直接 404），必须走 API 资产地址 +
    ``Accept: application/octet-stream``；没有令牌（公开仓）时再用 browser 地址。
    """
    api_url = str(asset.get("url") or "")
    download_url = str(asset.get("browser_download_url") or "")
    attempts = []
    if token and api_url:
        attempts.append((api_url, "application/octet-stream"))
    if download_url:
        attempts.append((download_url, ""))
    if api_url and not token:
        attempts.append((api_url, "application/octet-stream"))
    last = None
    for url, accept in attempts:
        try:
            return fetch_json(url, token, timeout, opener, accept=accept)
        except UpdateError as exc:
            last = exc
    raise last or UpdateError("资产没有可下载的地址")


def _sha256_from_asset(asset: dict) -> str:
    """GitHub 资产自带的 digest 字段（形如 sha256:...），作为 update.json 的兜底。"""
    digest = str(asset.get("digest") or "").strip().lower()
    if digest.startswith("sha256:"):
        return digest.split(":", 1)[1].strip()
    return ""


def pick_release_assets(release_json: dict) -> tuple:
    """从 release JSON 挑出 (zip 资产, update.json 资产)，后者可为 None。"""
    zip_asset = None
    meta_asset = None
    for asset in (release_json.get("assets") or []):
        name = str(asset.get("name") or "")
        if name == UPDATE_ASSET_NAME:
            meta_asset = asset
        elif name.lower().endswith(".zip") and zip_asset is None:
            zip_asset = asset
    return zip_asset, meta_asset


def check_latest(token: str = "", timeout: int = 20, opener=None,
                 api_url: str = API_LATEST_URL) -> ReleaseInfo:
    """查询最新发布版；网络或结构异常抛 UpdateError。"""
    try:
        release = fetch_json(api_url, token, timeout, opener)
    except UpdateError as exc:
        # 404 最常见的两种原因，说清楚比抛一句「HTTP Error 404」有用得多
        if "404" in str(exc):
            if token:
                raise UpdateError(
                    "查询最新版本失败（404）：发布仓还没有发布任何版本，"
                    "或更新令牌无效/没有该仓权限。请检查后重试。") from exc
            raise UpdateError(
                "查询最新版本失败（404）：发布仓还没有发布任何版本，"
                "或该仓为私有且未配置更新令牌（设置 → 网络 → 更新令牌）。"
                "也可以改用「从本地更新包安装」。") from exc
        raise
    tag = str(release.get("tag_name") or "").strip()
    zip_asset, meta_asset = pick_release_assets(release)
    if zip_asset is None:
        raise UpdateError("最新发布版里没有找到 zip 资产")
    url = str(zip_asset.get("browser_download_url") or "")
    if not url:
        raise UpdateError("zip 资产缺少下载地址")
    info = ReleaseInfo(
        version=tag,
        tag=tag,
        asset_name=str(zip_asset.get("name") or ""),
        asset_url=url,
        asset_api_url=str(zip_asset.get("url") or ""),
        size=int(zip_asset.get("size") or 0),
        notes=str(release.get("body") or "")[:2000],
        created_at=str(release.get("published_at") or ""),
    )
    if meta_asset is not None:
        try:
            meta = fetch_asset_json(meta_asset, token, timeout, opener)
        except UpdateError:
            meta = {}
        if meta:
            info.version = str(meta.get("version") or info.version)
            info.sha256 = str(meta.get("sha256") or "")
            info.size = int(meta.get("size") or info.size)
            info.asset_name = str(meta.get("asset") or info.asset_name)
    if not info.sha256:
        info.sha256 = _sha256_from_asset(zip_asset)
    return info


def sha256_file(path: str, chunk: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def download_asset(asset_url: str, dest: str, token: str = "", timeout: int = 60,
                   opener=None, expected_sha256: str = "", expected_size: int = 0,
                   progress: Optional[Callable] = None, chunk: int = 256 * 1024,
                   accept: str = "application/octet-stream") -> dict:
    """流式下载并校验尺寸与 sha256；不符则删除临时文件并抛 UpdateError。

    私有仓必须走 API 资产端点 + Accept: application/octet-stream。
    """
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    part = dest + ".part"
    digest = hashlib.sha256()
    done = 0
    try:
        with _open(asset_url, token, timeout, opener, accept=accept,
                   kind=net_egress.KIND_DOWNLOAD) as resp:
            headers = getattr(resp, "headers", None) or {}
            try:
                total = int(headers.get("Content-Length") or 0)
            except Exception:
                total = 0
            with open(part, "wb") as fh:
                while True:
                    block = resp.read(chunk)
                    if not block:
                        break
                    fh.write(block)
                    digest.update(block)
                    done += len(block)
                    if progress:
                        progress(done, total or expected_size)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError(f"下载失败: {exc}") from exc

    actual = digest.hexdigest()
    if expected_size and done != int(expected_size):
        _remove_quietly(part)
        raise UpdateError(f"下载大小不符: 期望 {expected_size}, 实际 {done}")
    if expected_sha256 and actual != str(expected_sha256).strip().lower():
        _remove_quietly(part)
        raise UpdateError("下载文件 sha256 校验不通过")
    os.replace(part, dest)
    return {"path": dest, "sha256": actual, "size": done}


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except Exception:
        pass


# ═══════════════════════════════════════════════
#  发布包 staging
# ═══════════════════════════════════════════════

@dataclass
class StageInfo:
    version: str = ""
    files: list = field(default_factory=list)
    staging_dir: str = ""


def _safe_zip_rel(name: str) -> str:
    """zip 成员名 -> 安全相对路径；绝对路径 / .. / 盘符一律拒绝。"""
    rel = _rel(name)
    if not rel or rel.endswith("/"):
        return ""
    if rel.startswith("../") or "/../" in rel or rel == "..":
        return ""
    if ":" in rel.split("/")[0]:
        return ""
    return rel


def _strip_common_prefix(rels: Sequence) -> str:
    """整包统一带一层目录（发布包是 YouLingV4.1_x.y.z/...）时剥掉它。"""
    firsts = {r.split("/")[0] for r in rels if "/" in r}
    if len(firsts) == 1 and all("/" in r for r in rels):
        return firsts.pop() + "/"
    return ""


def parse_app_version(config_py: str) -> str:
    """从 config.py 文本里取 APP_VERSION。"""
    try:
        with open(config_py, "r", encoding="utf-8", errors="replace") as fh:
            match = _APP_VERSION_RE.search(fh.read())
    except Exception:
        return ""
    return match.group(1).strip() if match else ""


def read_package_version(root_dir: str) -> str:
    """取包内版本：优先 version.json，回退解析 config.py。"""
    meta = os.path.join(root_dir, PACKAGE_METADATA_FILES[0])
    try:
        with open(meta, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        version = str(data.get("version") or "").strip()
        if version:
            return version
    except Exception:
        pass
    return parse_app_version(os.path.join(root_dir, "config.py"))


def stage_package(zip_path: str, staging_dir: str) -> StageInfo:
    """把发布包解压到 staging 并校验结构，返回版本与文件清单。"""
    if os.path.isdir(staging_dir):
        shutil.rmtree(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)
    try:
        zf = zipfile.ZipFile(zip_path)
    except Exception as exc:
        raise UpdateError(f"更新包无法打开: {exc}") from exc
    with zf:
        members = {}
        for info in zf.infolist():
            rel = _safe_zip_rel(info.filename)
            if not rel:
                continue
            members[rel] = info
        if not members:
            raise UpdateError("更新包里没有文件")
        prefix = _strip_common_prefix(list(members))
        for rel, info in members.items():
            real = rel[len(prefix):] if prefix and rel.startswith(prefix) else rel
            if not real:
                continue
            dest = os.path.join(staging_dir, real.replace("/", os.sep))
            os.makedirs(os.path.dirname(dest) or staging_dir, exist_ok=True)
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)

    files = scan_package_files(staging_dir)
    missing = [name for name in REQUIRED_PACKAGE_FILES if name not in files]
    if missing:
        raise UpdateError("更新包缺少必需文件: " + ", ".join(missing))
    return StageInfo(version=read_package_version(staging_dir), files=files,
                     staging_dir=staging_dir)


# ═══════════════════════════════════════════════
#  本地更新包（updates/）
# ═══════════════════════════════════════════════

def _peek_zip_version(zf: zipfile.ZipFile) -> str:
    """只读 zip 内的版本号，不解压整包。"""
    def _pick(basename: str) -> str:
        names = [n for n in zf.namelist()
                 if not n.endswith("/") and os.path.basename(_rel(n)) == basename]
        names.sort(key=lambda n: _rel(n).count("/"))
        return names[0] if names else ""

    meta = _pick(PACKAGE_METADATA_FILES[0])
    if meta:
        try:
            data = json.loads(zf.read(meta).decode("utf-8"))
            version = str(data.get("version") or "").strip()
            if version:
                return version
        except Exception:
            pass
    cfg = _pick("config.py")
    if cfg:
        try:
            match = _APP_VERSION_RE.search(zf.read(cfg).decode("utf-8", "replace"))
            if match:
                return match.group(1).strip()
        except Exception:
            pass
    return ""


def read_local_packages(updates_dir: str) -> list:
    """扫描 updates/*.zip -> [(版本元组, 版本字符串, 路径)]，解析失败跳过。"""
    out = []
    if not os.path.isdir(updates_dir):
        return out
    for name in sorted(os.listdir(updates_dir)):
        if not name.lower().endswith(".zip"):
            continue
        path = os.path.join(updates_dir, name)
        try:
            with zipfile.ZipFile(path) as zf:
                version = _peek_zip_version(zf)
        except Exception:
            continue
        version_tuple = normalize_version(version)
        if version and version_tuple:
            out.append((version_tuple, version, path))
    return out


def pick_local_package(updates_dir: str, current_version: str):
    """选版本最高且高于当前版本的本地包 -> (版本, 路径)；没有则 None。"""
    best = None
    for version_tuple, version, path in read_local_packages(updates_dir):
        if not is_newer(version, current_version):
            continue
        if best is None or version_tuple > best[0]:
            best = (version_tuple, version, path)
    return (best[1], best[2]) if best else None


# ═══════════════════════════════════════════════
#  应用（覆盖 + 精确删除 + 备份还原）
# ═══════════════════════════════════════════════

def backup_files(root: str, rels: Iterable, backup_dir: str) -> list:
    """把即将被覆盖/删除的文件按相对路径备份到 backup_dir。"""
    done = []
    for rel in sorted({_rel(r) for r in rels if str(r).strip()}):
        src = os.path.join(root, rel.replace("/", os.sep))
        if not os.path.isfile(src):
            continue
        dst = os.path.join(backup_dir, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dst) or backup_dir, exist_ok=True)
        try:
            shutil.copy2(src, dst)
            done.append(rel)
        except Exception:
            continue
    return done


def restore_files(root: str, backup_dir: str) -> int:
    """把备份目录里的文件按相对路径还原回 root。"""
    restored = 0
    if not os.path.isdir(backup_dir):
        return 0
    for base, _dirs, files in os.walk(backup_dir):
        for name in files:
            src = os.path.join(base, name)
            rel = os.path.relpath(src, backup_dir)
            dst = os.path.join(root, rel)
            try:
                os.makedirs(os.path.dirname(dst) or root, exist_ok=True)
                shutil.copy2(src, dst)
                restored += 1
            except Exception:
                continue
    return restored


def apply_update(root: str, staging: str, version: str,
                 manifest_path: str = "", log: Optional[Callable] = None) -> dict:
    """覆盖 staging 到 root、删除被移除的文件；零失败才更新安装清单。"""
    manifest_path = manifest_path or os.path.join(root, MANIFEST_REL)
    prev = load_installed_manifest(manifest_path)
    new_files = scan_package_files(staging)
    plan = plan_apply(new_files, prev.get("files") or [])

    def _log(msg: str) -> None:
        if log:
            log(msg)

    failed = []
    copied = 0
    for rel in plan["copy"]:
        src = os.path.join(staging, rel.replace("/", os.sep))
        dst = os.path.join(root, rel.replace("/", os.sep))
        try:
            os.makedirs(os.path.dirname(dst) or root, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
        except Exception as exc:
            failed.append({"file": rel, "error": str(exc)})

    deleted = []
    for rel in plan["delete"]:
        target = os.path.join(root, rel.replace("/", os.sep))
        try:
            if os.path.isfile(target):
                os.remove(target)
                deleted.append(rel)
        except Exception as exc:
            failed.append({"file": rel, "error": str(exc)})

    _log(f"apply: copied={copied} deleted={len(deleted)} failed={len(failed)}")
    if failed:
        _log("apply: 有文件未能替换，保留原安装清单以便重试")
    else:
        req = os.path.join(root, "requirements.txt")
        req_sha = sha256_file(req) if os.path.isfile(req) else ""
        save_installed_manifest(manifest_path, version, new_files,
                                requirements_sha256=req_sha)
    return {"copied": copied, "deleted": deleted, "failed": failed}


# ═══════════════════════════════════════════════
#  独立进程应用（等待主进程退出 / 依赖补齐 / 重启）
# ═══════════════════════════════════════════════

def wait_for_pid_exit(pid: int, timeout_s: float = 120.0) -> bool:
    """等指定进程退出；进程不存在或已退出返回 True。"""
    try:
        pid = int(pid)
    except Exception:
        return True
    if pid <= 0:
        return True
    if os.name == "nt":
        import ctypes

        SYNCHRONIZE = 0x00100000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return True
        try:
            return kernel32.WaitForSingleObject(handle, int(timeout_s * 1000)) == 0
        finally:
            kernel32.CloseHandle(handle)
    import time as _time

    deadline = _time.time() + timeout_s
    while _time.time() < deadline:
        try:
            os.kill(pid, 0)
        except Exception:
            return True
        _time.sleep(0.5)
    return False


def _run_pip(cmd: list, log_path: str) -> int:
    """跑 pip 并把输出追加到日志（供 ensure_requirements 注入替换）。"""
    parent = os.path.dirname(log_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write("\n[pip] %s %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                          " ".join(str(c) for c in cmd)))
            fh.flush()
            proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                  creationflags=flags)
        return int(proc.returncode or 0)
    except Exception:
        return 1


def ensure_requirements(root: str, manifest_path: str = "", log_path: str = "",
                        runner: Optional[Callable] = None) -> dict:
    """requirements.txt 有变化才 pip install（清华镜像优先、官方兜底）。"""
    manifest_path = manifest_path or os.path.join(root, MANIFEST_REL)
    requirements = os.path.join(root, "requirements.txt")
    if not os.path.isfile(requirements):
        return {"action": "skip", "reason": "no requirements.txt"}
    new_sha = sha256_file(requirements)
    prev = load_installed_manifest(manifest_path)
    if prev.get("requirements_sha256") == new_sha:
        return {"action": "skip", "reason": "unchanged"}
    python = os.path.join(root, "venv", "Scripts", "python.exe")
    if not os.path.isfile(python):
        return {"action": "skip", "reason": "no venv"}
    log_path = log_path or os.path.join(root, "logs", "pip_install.log")
    run = runner or _run_pip
    code = run([python, "-m", "pip", "install", "-i", PIP_MIRROR,
                "--timeout", "30", "--retries", "2", "-r", requirements], log_path)
    if code != 0:
        code = run([python, "-m", "pip", "install", "--timeout", "30",
                    "--retries", "2", "-r", requirements], log_path)
    return {"action": "install" if code == 0 else "failed",
            "returncode": code, "log": log_path}


def relaunch_app(root: str) -> bool:
    """用 venv 的 pythonw 重新启动界面。"""
    pythonw = os.path.join(root, "venv", "Scripts", "pythonw.exe")
    main_py = os.path.join(root, "main.py")
    if not (os.path.isfile(pythonw) and os.path.isfile(main_py)):
        return False
    kwargs = {"cwd": root, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        subprocess.Popen([pythonw, main_py, "ui"], **kwargs)
        return True
    except Exception:
        return False


def _default_spawner(cmd: list, cwd: str):
    kwargs = {"cwd": cwd, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return subprocess.Popen(cmd, **kwargs)


def spawn_helper(root: str, staging: str, version: str, pid: int,
                 spawner: Optional[Callable] = None) -> list:
    """拉起独立助手进程（等待主进程退出后应用更新）；返回命令行便于测试。"""
    root = os.path.abspath(root)
    cmd = [
        os.path.join(root, "venv", "Scripts", "python.exe"),
        "-X", "utf8", "-m", "engine.updater", "apply",
        "--root", root,
        "--staging", os.path.abspath(staging),
        "--version", str(version),
        "--wait-pid", str(int(pid)),
        "--relaunch",
    ]
    (spawner or _default_spawner)(cmd, root)
    return cmd


def _apply_result_path(root: str) -> str:
    return os.path.join(root, APPLY_RESULT_REL)


def write_apply_result(root: str, payload: dict) -> None:
    """记录更新结果，供程序下次启动时提示。"""
    path = _apply_result_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = dict(payload or {})
    data.setdefault("at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def read_apply_result(root: str) -> dict:
    try:
        with open(_apply_result_path(root), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def clear_apply_result(root: str) -> None:
    _remove_quietly(_apply_result_path(root))


def run_apply(root: str, staging: str, version: str, wait_pid: int = 0,
              relaunch: bool = False, log_path: str = "") -> int:
    """助手进程主流程：等主进程退出 → 备份 → 覆盖 → 依赖 → 记录 → 重启。"""
    root = os.path.abspath(root)
    log_path = log_path or os.path.join(root, UPDATE_TEMP_REL, "apply.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    def _log(msg: str) -> None:
        line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    _log("apply start: version=%s staging=%s pid=%s" % (version, staging, wait_pid))
    manifest_path = os.path.join(root, MANIFEST_REL)
    old_version = str(load_installed_manifest(manifest_path).get("version") or "unknown")
    ok = False
    message = ""
    try:
        if wait_pid:
            _log("waiting for main process %s (exited=%s)"
                 % (wait_pid, wait_for_pid_exit(int(wait_pid))))
        prev = load_installed_manifest(manifest_path)
        new_files = scan_package_files(staging)
        plan = plan_apply(new_files, prev.get("files") or [])
        backup_dir = os.path.join(root, UPDATE_TEMP_REL, "backup", old_version)
        backed = backup_files(root, set(plan["copy"]) | set(plan["delete"]), backup_dir)
        _log("backup %d files -> %s" % (len(backed), backup_dir))

        result = apply_update(root, staging, version, manifest_path=manifest_path, log=_log)
        if result["failed"]:
            raise UpdateError("覆盖失败 %d 个文件: %s"
                              % (len(result["failed"]), result["failed"][:3]))
        deps = ensure_requirements(root, manifest_path=manifest_path,
                                   log_path=os.path.join(root, "logs", "pip_install.log"))
        _log("deps: %s" % (deps,))
        if deps.get("action") == "failed":
            ok = False
            message = "依赖安装失败，请手动运行「一键安装.bat」（日志 logs/pip_install.log）"
        else:
            ok = True
    except Exception as exc:
        ok = False
        message = str(exc)
        _log("apply failed: %s" % (exc,))
        restored = restore_files(root, os.path.join(root, UPDATE_TEMP_REL, "backup", old_version))
        _log("restored %d files from backup" % restored)

    write_apply_result(root, {"ok": ok, "version": version, "old_version": old_version,
                              "message": message, "log": log_path})
    if relaunch:
        _log("relaunch=%s" % relaunch_app(root))
    _log("apply done ok=%s" % ok)
    return 0 if ok else 1


# ═══════════════════════════════════════════════
#  更新说明（updates/说明.txt）
# ═══════════════════════════════════════════════

UPDATES_README_TEXT = """有灵选股 —— 更新说明
========================================

本目录用于「一键更新」：可以放更新包，也可以不放。

方式一：程序内一键更新（推荐，需要能访问互联网）
  1. 打开软件，进入 设置 → 更新
  2. 点「一键更新」
  3. 程序会检查 GitHub 上的最新发布版本，自动下载、校验并替换程序文件
  4. 替换完成后程序会自动重启

方式二：手动放包更新（自动更新不可用时）
  1. 在能上网的电脑上打开发布页下载新版本 zip：
     https://github.com/HuLingxin/YouLingV4.1/releases
  2. 把 zip 原样放到本目录：不要解压、不要改名
  3. 打开软件，进入 设置 → 更新，点「从本地更新包安装」
  4. 程序会挑选版本最高、且比当前版本新的那个包来更新

更新时会保留什么
  - market_data 行情数据、logs 日志、data/settings.ini 设置与令牌、
    venv Python 环境都不会被替换
  - 更新只替换程序本身的代码与脚本

注意
  - 更新过程中请不要关机、不要断电，也不要手动结束程序
  - 若新版本调整了依赖，程序会自动调用 pip 补齐；
    失败可手动运行「一键安装.bat」（日志见 logs/pip_install.log）
  - 程序目录不要放在 OneDrive 等同步盘，避免文件占用冲突
"""


def ensure_updates_readme(root: str) -> str:
    """确保 updates/说明.txt 存在（UTF-8 带 BOM + CRLF），返回其路径。"""
    updates_dir = os.path.join(root, UPDATES_DIR_NAME)
    os.makedirs(updates_dir, exist_ok=True)
    path = os.path.join(updates_dir, UPDATES_README_NAME)
    if not os.path.isfile(path):
        text = UPDATES_README_TEXT.replace("\n", "\r\n")
        with open(path, "wb") as fh:
            fh.write(text.encode("utf-8-sig"))
    return path


# ═══════════════════════════════════════════════
#  命令行入口（助手进程用）
# ═══════════════════════════════════════════════

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="engine.updater",
                                     description="有灵选股 一键更新助手")
    sub = parser.add_subparsers(dest="cmd", required=True)
    apply_cmd = sub.add_parser("apply", help="把 staging 应用到程序目录")
    apply_cmd.add_argument("--root", required=True)
    apply_cmd.add_argument("--staging", required=True)
    apply_cmd.add_argument("--version", required=True)
    apply_cmd.add_argument("--wait-pid", type=int, default=0)
    apply_cmd.add_argument("--relaunch", action="store_true")
    apply_cmd.add_argument("--log", default="")
    args = parser.parse_args(argv)
    if args.cmd == "apply":
        return run_apply(args.root, args.staging, args.version,
                         wait_pid=args.wait_pid, relaunch=args.relaunch,
                         log_path=args.log)
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
