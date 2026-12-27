# -*- coding: utf-8 -*-
"""原子写盘工具：同目录临时文件 + os.replace，避免读取方读到半截文件。"""
import os


def atomic_write_bytes(path: str, data: bytes) -> None:
    """整文件原子写入（同目录 tmp → os.replace）。

    写 tmp 或替换失败时清理 tmp 并抛错，原文件保持不变。
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise

def safe_write_bytes(path: str, data: bytes, on_error=None) -> bool:
    """原子写盘，失败时回调 on_error(path, exc) 并返回 False（不抛错）。

    供下载器/写盘循环使用：磁盘满/目录只读等 OSError 由调用方计数并给出
    清晰日志，而不是当作普通下载失败静默处理。
    """
    try:
        atomic_write_bytes(path, data)
        return True
    except OSError as e:
        if on_error is not None:
            on_error(path, e)
        return False
