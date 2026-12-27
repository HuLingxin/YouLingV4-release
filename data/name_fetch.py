# -*- coding: utf-8 -*-
"""在线证券名称拉取工具（ST/摘冒以「当日行情服务器证券列表」的名称为准）。

pytdx/mootdx 协议里 get_security_list 单页 ≤1000 条，需按 get_security_count
分页拉全；代码统一规范化为 6 位。
"""
import re

# A 股代码前缀：沪主板 / 科创板 / 深主板 / 创业板
A_SHARE_PREFIXES = ("60", "68", "00", "30")
# 各前缀组最低条数：低于此值视为「整块市场/板块没拉到」（真实市场远大于此）
MIN_PER_PREFIX_GROUP = 100
# 全角 ASCII（U+FF01..FF5E）→ 半角；表意空格 → 普通空格（随后统一去掉）
_FULLWIDTH_MAP = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}
_FULLWIDTH_MAP[0x3000] = 0x20


def to_text(v) -> str:
    """容错转 str（兼容 bytes / None）。"""
    if v is None:
        return ""
    if isinstance(v, bytes):
        for enc in ("gbk", "utf-8", "latin-1"):
            try:
                return v.decode(enc).strip()
            except Exception:
                continue
        return ""
    return str(v).strip()


def normalize_code(v) -> str:
    """把可能带市场后缀/数字类型的代码规范化为 6 位字符串；非法返回 ""．"""
    t = to_text(v)
    if "." in t:
        t = t.split(".", 1)[0]
    if t.isdigit() and len(t) <= 6:
        return t.zfill(6)
    return ""


def clean_stock_name(name) -> str:
    """名称规范化：全角字母折半角 + 去掉所有空白字符。

    通达信老数据把 3 字名按 4 字位宽用空格填充（"三 力 士"、"万 科Ａ"），
    带空格的名称会让「名称搜索」和「拼音首字母搜索」同时失效
    （lazy_pinyin('三 力 士') → 's l s'，输入 sls 匹配不到）。
    全角 Ａ（如"万 科Ａ"）同理：lazy_pinyin 取首字母得到全角 ａ，
    输入 wka / 万科A 都匹配不上，统一折成半角。
    """
    t = to_text(name)
    if not t:
        return ""
    return re.sub(r"\s+", "", t.translate(_FULLWIDTH_MAP))


def name_map_coverage(name_map: dict) -> dict:
    """按 A 股前缀分组统计名称条数，返回 {前缀: 条数}。"""
    out = {p: 0 for p in A_SHARE_PREFIXES}
    for code in (name_map or {}):
        cd = str(code)
        for p in A_SHARE_PREFIXES:
            if cd.startswith(p):
                out[p] += 1
                break
    return out


def name_map_complete(name_map: dict, min_per_group: int = MIN_PER_PREFIX_GROUP) -> bool:
    """名称表是否覆盖沪深四类 A 股前缀（缺任一块即视为不完整）。

    只判断「有没有整块市场缺失」（沪市/创业板曾整片为空），
    阈值取得很低，不因市场自然增减而误判。
    """
    cov = name_map_coverage(name_map)
    return all(cov[p] >= min_per_group for p in A_SHARE_PREFIXES)


def fetch_full_security_list(api, page_size: int = 1000, max_empty_pages: int = 3,
                             prefixes=A_SHARE_PREFIXES) -> dict:
    """按 pytdx TdxHq_API 协议分页拉全沪深 A 股列表，返回 {code: name}。

    空页不再直接放弃整个市场：实测行情服务器 沪市(market=1) 的 offset 0
    页恒为空（count 正常返回），深市在 6000/7000 也有连续空页，
    创业板 300xxx 要到 offset 16000 之后才出现。老实现「遇空页就 break」
    会整片丢掉沪市和创业板；这里改为空页跳过后继续翻，
    连续空页超过 max_empty_pages 才停。
    只保留 A 股前缀，避免债券/基金/指数混进名称表。
    prefixes 默认 A 股四大前缀；股票池调用传入选股范围前缀（如 ("60","68")）即可复用
    同一套分页逻辑，不必另写一份。
    """
    out = {}
    for market in (1, 0):  # 1=沪 0=深
        try:
            count = int(api.get_security_count(market) or 0)
        except Exception:
            count = 0
        start = 0
        empty_pages = 0
        while count > 0 and start < count:
            try:
                page = api.get_security_list(market, start)
            except Exception:
                break
            if not page:
                empty_pages += 1
                if empty_pages > max_empty_pages:
                    break
                start += page_size  # 空页也要推进，避免原地死循环
                continue
            empty_pages = 0
            for rec in page:
                if not isinstance(rec, dict):
                    continue
                cd = normalize_code(rec.get("code"))
                if cd and cd.startswith(prefixes):
                    out[cd] = clean_stock_name(rec.get("name"))
            start += len(page)
    return out


def records_to_name_map(df, code_col: str = "code", name_col: str = "name") -> dict:
    """把 mootdx/DataFrame 证券列表转成 {code: name}（兼容 code 为数字/带后缀）。"""
    out = {}
    if df is None or getattr(df, "empty", True):
        return out
    for _, rec in df.iterrows():
        cd = normalize_code(rec.get(code_col))
        if cd:
            out[cd] = clean_stock_name(rec.get(name_col))
    return out


def fresh_stock_name_map(provider) -> dict:
    """联网数据源取名称映射：本地已最新直接用本地；否则尝试在线刷新（写回本地）。

    provider 需具备 _local（可为 None）、refresh_stock_names()/fetch_online_name_map()。

    注意：本函数会触网，只允许在非 GUI 线程（扫描/下载/后台刷新）调用。
    """
    local = getattr(provider, "_local", None)
    if local is not None and hasattr(local, "name_source_stale"):
        try:
            if not local.name_source_stale():
                nm = local.get_stock_name_map()
                if len(nm) >= 500:
                    return nm
        except Exception:
            pass
    refresh = getattr(provider, "refresh_stock_names", None)
    if refresh is not None:
        try:
            r = refresh()
            if r.get("ok") and r.get("count") and getattr(provider, "_name_map", None):
                return provider._name_map
        except Exception:
            pass
    if local is not None:
        return local.get_stock_name_map()
    return {}


def cached_stock_name_map(provider) -> dict:
    """仅读本地的代码→名称映射，绝不触网（供 UI/主线程等只读方使用）。

    - 本地缓存（TDX csv/TNF）够全 → 直接返回；
    - 本地不足 → 退回内存里上次联网拉到的结果；
    - 两者都没有 → 返回本地能拿到的部分（可能为空），由后台刷新入口补齐。

    联网刷新只允许走 refresh_stock_names()（引擎扫描/下载/后台任务调用），
    避免任何界面读取路径把主线程拖进网络请求。
    """
    local = getattr(provider, "_local", None)
    if local is not None and hasattr(local, "get_stock_name_map"):
        try:
            nm = local.get_stock_name_map()
            if len(nm) >= 500:
                return nm
        except Exception:
            pass
    mem = getattr(provider, "_name_map", None) or {}
    if len(mem) >= 500:
        return mem
    if local is not None and hasattr(local, "get_stock_name_map"):
        try:
            return local.get_stock_name_map()
        except Exception:
            return {}
    return {}
