# -*- coding: utf-8 -*-
"""PushPlus 官方图片服务上传（七牛表单上传），供推送消息嵌入 K 线图。

流程（pushplus 开放接口，需会员并开启开放接口、配置 secretKey 与安全 IP）：
  1. POST /api/common/openApi/getAccessKey  {token, secretKey}   → accessKey（约 2 小时）
  2. GET  /api/open/userImage/uploadToken    header: access-key  → uploadToken/uploadUrl
  3. POST uploadUrl  multipart: token + file                     → {url, errno}

约定：任何一步失败都返回 None/空串（调用方退回纯文字推送），不抛异常。
"""
import json
import logging
import time
import urllib.request
import uuid

from domain import net_egress

log = logging.getLogger("youling.push.image")

ACCESS_KEY_API = "https://www.pushplus.plus/api/common/openApi/getAccessKey"
UPLOAD_TOKEN_API = "https://www.pushplus.plus/api/open/userImage/uploadToken"


class PushPlusImageHost:
    """pushplus 官方图片服务：上传 PNG 返回可嵌入消息的 https 地址。"""

    def __init__(self, token: str = "", secret_key: str = "", timeout: float = 15.0):
        self._token = str(token or "").strip()
        self._secret = str(secret_key or "").strip()
        self._timeout = timeout
        self._access_key = ""
        self._access_expire = 0.0
        self._upload_token = ""
        self._upload_url = ""
        self._upload_expire = 0.0

    def available(self) -> bool:
        return bool(self._token and self._secret)

    # ── 开放接口 ──────────────────────────────────────────────────
    def _read_json(self, req, kind=net_egress.KIND_READ, timeout=None):
        """发一次请求并把响应解析成 dict（解析失败返回 {}）。

        kind 交给统一网络出口（domain/net_egress.py）决定换路规则：
        写类请求串行、每条路最多发一次；读类请求可并行取先成功者。
        这么改的原因：urllib 默认 opener 会读系统代理，Clash 退出后残留的
        127.0.0.1:7890 会让配图上传直接"连接被拒"，需自动绕过。

        timeout：本次调用的时限（秒），None=用实例默认值。推送配图整批有总预算，
        单张不能独占 15 秒，故允许调用方按剩余预算收紧（见 upload_with_timeout）。
        """
        with net_egress.open_request(req, timeout=self._timeout if timeout is None else timeout,
                                     kind=kind) as resp:
            raw = resp.read()
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def access_key(self, timeout=None) -> str:
        """取（带缓存的）AccessKey；失败返回空串。timeout 见 _read_json。"""
        now = time.time()
        if self._access_key and now < self._access_expire:
            return self._access_key
        if not self.available():
            return ""
        body = json.dumps({"token": self._token, "secretKey": self._secret}).encode("utf-8")
        req = urllib.request.Request(
            ACCESS_KEY_API, data=body, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            result = self._read_json(req, kind=net_egress.KIND_WRITE,   # POST：写类，串行不重发
                                     timeout=timeout)
        except Exception as e:
            log.warning("pushplus getAccessKey 失败: %s", e)
            return ""
        data = result.get("data") or {}
        key = str(data.get("accessKey", "") or "")
        if result.get("code") != 200 or not key:
            log.warning("pushplus getAccessKey 返回异常: %s", result)
            return ""
        self._access_key = key
        ttl = float(data.get("expiresIn", 7200) or 7200)
        self._access_expire = now + max(60.0, ttl - 300.0)  # 提前 5 分钟过期
        return key

    def _get_upload_token(self, timeout=None) -> tuple:
        """取七牛上传凭证（带缓存）→ (uploadToken, uploadUrl)；失败返回 ("", "")。"""
        now = time.time()
        if self._upload_token and self._upload_url and now < self._upload_expire:
            return self._upload_token, self._upload_url
        key = self.access_key(timeout)
        if not key:
            return "", ""
        req = urllib.request.Request(
            UPLOAD_TOKEN_API, method="GET", headers={"access-key": key})
        try:
            result = self._read_json(req, timeout=timeout)
        except Exception as e:
            log.warning("pushplus uploadToken 失败: %s", e)
            return "", ""
        data = result.get("data") or {}
        token = str(data.get("uploadToken", "") or "")
        url = str(data.get("uploadUrl", "") or "")
        if result.get("code") != 200 or not token or not url:
            if result.get("code") == 403:
                log.warning("pushplus 开放接口被拒(403)：检查是否开启开放接口/安全IP")
            else:
                log.warning("pushplus uploadToken 返回异常: %s", result)
            return "", ""
        self._upload_token, self._upload_url = token, url
        ttl = float(data.get("expiresIn", 600) or 600)
        self._upload_expire = now + max(30.0, ttl - 30.0)
        return token, url

    # ── 上传 ──────────────────────────────────────────────────────
    def upload(self, data: bytes, filename: str = "") -> str:
        """上传图片二进制，成功返回 https 地址；失败返回空串。"""
        return self.upload_with_timeout(data, filename)

    def upload_with_timeout(self, data: bytes, filename: str = "",
                            timeout: float = None) -> str:
        """同 upload()，但可指定本次调用的时限（秒）；None=用实例默认值。

        为什么需要：推送配图整批有总预算（engine/push_engine.py），单张图不能独占
        默认 15 秒超时；调用方按剩余预算收紧，整批推送时效才可控。
        """
        if not data or not self.available():
            return ""
        token, url = self._get_upload_token(timeout)
        if not token or not url:
            return ""
        filename = filename or (uuid.uuid4().hex + ".png")
        body, ctype = build_multipart_body(
            {"token": token}, "file", filename, "image/png", data)
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": ctype})
        try:
            result = self._read_json(req, kind=net_egress.KIND_WRITE,   # POST 上传：写类，串行不重发
                                     timeout=timeout)
        except Exception as e:
            log.warning("pushplus 图片上传失败: %s", e)
            return ""
        if int(result.get("errno", -1)) != 0:
            log.warning("pushplus 图片上传返回异常: %s", result)
            return ""
        return str(result.get("url", "") or "")


def build_multipart_body(fields: dict, file_field: str, filename: str,
                         content_type: str, data: bytes) -> tuple:
    """构造 multipart/form-data 表单体 → (body, content_type)。"""
    boundary = "----YouLingPush" + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, name, value)).encode("utf-8"))
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                  "Content-Type: %s\r\n\r\n"
                  % (boundary, file_field, filename, content_type)).encode("utf-8"))
    parts.append(data)
    parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(parts), "multipart/form-data; boundary=%s" % boundary
