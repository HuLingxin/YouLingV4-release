# -*- coding: utf-8 -*-
"""PushPlus 推送引擎 —— 移植自 V3.2。"""
import json, logging, time
import urllib.request

from domain import net_egress
from engine.kline_chart_data import prepare_push_bars

log = logging.getLogger("youling.push")

def _ths_url(code): return f"http://stockpage.10jqka.com.cn/{code}/"
def _mk(code):
    if code.startswith("30"): return "创"
    if code.startswith("68"): return "科"
    if code.startswith("6"): return "沪"
    return "深"

def _pct_fmt(p):
    """HTML 颜色涨跌幅，用于推送内容。"""
    if p > 0: return '<font color="#f85149">+{:.2f}%</font>'.format(p)
    if p < 0: return '<font color="#3fb950">{:.2f}%</font>'.format(p)
    return '&nbsp;&nbsp;{:.2f}%'.format(p)

def format_results_markdown(results, title="", push_time="", fg_line=""):
    """按策略分组格式化推送内容。"""
    # 贪恐状态块本身是多行（当日 + 前3日逐日一行）；markdown 会把单个换行折成空格，
    # 这里给每行末尾补两个空格 = markdown 硬换行，保证「一个数字一行」。
    fg_block = str(fg_line).replace("\n", "  \n") if fg_line else ""
    if not results:
        lines = []
        if fg_block:
            lines.append(fg_block)
            lines.append("")
        lines.append("> 今日未选出符合条件的股票")
        return "\n".join(lines)

    # 按策略分组（保留空策略）
    groups = {}
    for r in results:
        sname = r.get("strategy", "")
        groups.setdefault(sname, []).append(r)

    lines = []
    if fg_block:
        lines.append(fg_block)
        lines.append("")
    for sname, items in groups.items():
        lines.append("{}:".format(sname))
        if len(items) == 1 and items[0].get("empty"):
            reason = items[0].get("reason", "空")
            lines.append(reason)
            lines.append("")
            continue
        for idx, r in enumerate(items, 1):
            cd = r.get("code", "")
            nm = r.get("name", "")
            pct = r.get("pct_chg", 0) or 0
            pct_s = _pct_fmt(pct)
            if cd:
                lines.append("{}. [{} {}]({}), {}".format(idx, nm, cd, _ths_url(cd), pct_s))
            else:
                lines.append("{}. {}, {}, {}".format(idx, nm, cd, pct_s))
        lines.append("")
    # 推送日期+时间
    from datetime import datetime as _dt
    ts = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    lines.append(ts)
    return "\n".join(lines)
def format_results_html(results, title="", push_time="", fg_line="", image_urls=None):
    """HTML 模板推送内容（结构与 markdown 版一致），命中股票下追加近 N 日 K 线图。"""
    image_urls = image_urls or {}
    if not results:
        parts = []
        if fg_line:
            parts += [str(fg_line).replace("\n", "<br/>"), ""]
        parts.append("今日未选出符合条件的股票")
        return "<br/>".join(parts)

    groups = {}
    for r in results:
        groups.setdefault(r.get("strategy", ""), []).append(r)

    parts = []
    if fg_line:
        parts += [str(fg_line).replace("\n", "<br/>"), ""]
    for sname, items in groups.items():
        parts.append("<b>{}</b>".format(sname))
        if len(items) == 1 and items[0].get("empty"):
            parts.append(str(items[0].get("reason", "空")))
            parts.append("")
            continue
        for idx, r in enumerate(items, 1):
            cd = str(r.get("code", "") or "")
            nm = str(r.get("name", "") or "")
            pct_s = _pct_fmt(r.get("pct_chg", 0) or 0)
            if cd:
                parts.append('{}. <a href="{}">{} {}</a>, {}'.format(
                    idx, _ths_url(cd), nm, cd, pct_s))
                url = image_urls.get(cd)
                if url:
                    parts.append('<img src="{}" style="max-width:100%;"/>'.format(url))
            else:
                parts.append("{}. {}, {}, {}".format(idx, nm, cd, pct_s))
        parts.append("")
    from datetime import datetime as _dt
    parts.append(_dt.now().strftime("%Y-%m-%d %H:%M:%S"))
    return "<br/>".join(parts)


def send_push(token, title, content, template="markdown", max_retries=3):
    if not token: return False
    payload = {"token": token, "title": title, "content": content, "template": template}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(
                "https://www.pushplus.plus/send", data=data,
                headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
            # 统一网络出口（domain/net_egress.py）：写类请求串行换路、每条路最多发一次，
            # 绝不并行重发（pushplus /send 非幂等，重发会让用户收到两条推送）；
            # 同时自动绕过 Clash 退出后残留的系统代理（WinError 10061 的根因）。
            with net_egress.open_request(req, timeout=10, kind=net_egress.KIND_WRITE) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if result.get("code", -1) == 200:
                    return True
                if "频繁推送" in str(result.get("data", "")):
                    break
        except Exception as e:
            log.warning("PushPlus attempt %d/%d: %s", attempt, max_retries, e)
            # 出口整体连不上（断网 / Clash 残留代理 / 候选路线全拒连）时不退避重试：
            # 统一出口已在一次调用内把候选路线串行试完（domain/net_egress.py），
            # 再退避 3s/6s 只是白等，直接放弃本渠道并如实上报失败。
            if net_egress.is_connection_failure(e):
                log.warning("PushPlus: 网络出口不可用，跳过退避重试")
                break
        if attempt < max_retries:
            time.sleep(3 * (2 ** (attempt - 1)))
    return False

class PushEngine:
    """推送引擎。支持 pushplus 多渠道推送，可选附带近 N 日 K 线图。

    配图依赖三个外部注入（缺一即退回纯文字，推送本身不受影响）：
      - set_chart_context(provider, adjust)：日线数据源与复权口径
      - set_chart_renderer(fn)：出图函数 fn(spec) -> PNG bytes（须线程安全）
      - set_image_host(host)：图片上传服务 host.upload(bytes) -> https url
    """

    CHART_BARS = 20
    # 配图整批总预算与单张上传上限（秒）：超出就走纯文字。
    # 为什么需要：出图+上传原本是串行、单张沿用图片服务的 15 秒默认超时，
    # 最坏 12 只 × 15 秒 = 3 分钟，推送时效被附加信息拖走。
    CHART_BUDGET_S = 20.0
    CHART_UPLOAD_TIMEOUT_S = 6.0

    def __init__(self, tokens=None):
        self.tokens = list(tokens) if tokens else []
        self._provider = None
        self._adjust = "none"
        self._image_host = None
        self._chart_renderer = None
        self._chart_cache = {}
        self.image_enabled = True
        self.last_timing = {}     # 上次 send() 各阶段耗时（调度器落 logs/push.log）

    def load(self, raw):
        """从 QSettings JSON 字符串加载 tokens。"""
        self.tokens = []
        if raw:
            try:
                items = json.loads(raw)
                self.tokens = [t.get("token","") for t in items if t.get("token")]
            except Exception:
                pass

    def set_chart_context(self, provider, adjust="none"):
        """注入日线数据源与复权口径（与选股一致）；换源或换口径时清空图片缓存。"""
        if provider is not self._provider or (adjust or "none") != self._adjust:
            self._chart_cache.clear()
        self._provider = provider
        self._adjust = adjust or "none"

    def set_image_host(self, host):
        """注入图片上传服务；None 表示关闭配图。"""
        self._image_host = host
        self._chart_cache.clear()

    def set_chart_renderer(self, renderer):
        """注入出图函数 renderer(spec) -> PNG bytes|None。"""
        self._chart_renderer = renderer

    def charts_ready(self) -> bool:
        """配图链路是否可用（未配置时静默退回纯文字）。"""
        if not (self.image_enabled and self._image_host
                and self._chart_renderer and self._provider):
            return False
        check = getattr(self._image_host, "available", None)
        try:
            return bool(check()) if callable(check) else True
        except Exception:
            return False

    def _chart_urls(self, results) -> dict:
        """为命中股票出图并上传，返回 {code: https 图片地址}；任一环节失败跳过该股。"""
        codes, names = [], {}
        for r in results or []:
            code = str(r.get("code", "") or "").strip()
            if not code or r.get("empty"):
                continue
            if code not in names:
                names[code] = str(r.get("name", "") or "")
                codes.append(code)
        if not codes:
            return {}
        try:
            bars_map = prepare_push_bars(self._provider, codes, self._adjust,
                                         display_bars=self.CHART_BARS)
        except Exception as e:
            log.warning("推送K线数据准备失败: %s", e)
            return {}
        if len(self._chart_cache) > 400:
            self._chart_cache.clear()
        urls = {}
        deadline = time.monotonic() + float(self.CHART_BUDGET_S)
        skipped = 0
        for idx, code in enumerate(codes):
            bars = bars_map.get(code)
            if not bars:
                continue
            key = (code, bars[-1]["date"])
            if key in self._chart_cache:
                urls[code] = self._chart_cache[key]
                continue
            remain = deadline - time.monotonic()
            if remain <= 0.05:          # 预算已经用光（单次上传的超预算由上面的 timeout 兜住）
                # 配图只是附加信息：整批超预算就整体退回纯文字推送，不做半张图的推送，
                # 也不让推送时效被出图/上传拖走（用户已确认「超预算走纯文字」）。
                skipped = len(codes) - idx
                break
            try:
                png = self._chart_renderer({"code": code, "name": names.get(code, ""),
                                            "bars": bars,
                                            "display_bars": self.CHART_BARS})
            except Exception as e:
                log.warning("推送K线出图失败 %s: %s", code, e)
                png = None
            if not png:
                continue
            try:
                timeout = min(float(self.CHART_UPLOAD_TIMEOUT_S), max(1.0, remain))
                upload_fn = getattr(self._image_host, "upload_with_timeout", None)
                if callable(upload_fn):   # 支持按剩余预算收紧单张时限
                    url = upload_fn(png, filename="{}.png".format(code),
                                    timeout=timeout) or ""
                else:
                    url = self._image_host.upload(png, filename="{}.png".format(code)) or ""
            except Exception as e:
                log.warning("推送K线图上传失败 %s: %s", code, e)
                url = ""
            if url:
                self._chart_cache[key] = url
                urls[code] = url
        if skipped:
            log.warning("推送配图超出总预算 %.0f 秒（还剩 %d 只未出图），本次改纯文字推送",
                        self.CHART_BUDGET_S, skipped)
            return {}
        return urls

    def send(self, title, results, push_time="", fg_line=""):
        """发送推送，返回成功渠道数。配图失败/超预算自动退回纯文字。

        同时把本次各阶段耗时记到 self.last_timing，供调度器写 logs/push.log。
        """
        if not self.tokens:
            return 0
        started = time.monotonic()
        image_urls = self._chart_urls(results) if self.charts_ready() else {}
        charts_done = time.monotonic()
        if image_urls:
            content = format_results_html(results, title, push_time, fg_line, image_urls)
            template = "html"
        else:
            content = format_results_markdown(results, title, push_time, fg_line)
            template = "markdown"
        ok = 0
        for t in self.tokens:
            if send_push(t, title, content, template=template):
                ok += 1
        self.last_timing = {
            "charts_s": charts_done - started,
            "send_s": time.monotonic() - charts_done,
            "images": len(image_urls),
            "channels": len(self.tokens),
            "ok": ok,
        }
        return ok

    def has_tokens(self) -> bool:
        return len(self.tokens) > 0
