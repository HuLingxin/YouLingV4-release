# -*- coding: utf-8 -*-
"""板块目录与成分表 ——【特殊备注：可回滚·概念追踪】。

职责：板块宇宙（官方 854 个板块）+ 成分表 + 三层降级 + 落盘。

三层降级（docs/plan-concept-tracker.md 第 3 节）：

1. **官方 Fuyao**：目录与成分的唯一权威来源；
2. **本地 QMT** ``datadir/Sector``：按板块名匹配，**只补官方没取到成分的板块**。
   实测 QMT 的 T概念 成分比官方窄且停在 2025-09-03（固态电池 7 只 vs 官方 299 只），
   所以它只能补空，永远不覆盖官方值；
3. **随包兜底快照** ``data/concept_boards_fallback.json``：异机（无 QMT、无 Key）也能出图。
   （刻意放在 ``data/`` 根而不是 ``data/concept/``：后者整个目录在 .gitignore 里，
   产物进不了发布包，异机就等于没有任何兜底。）

目录的采用是「全有或全无」：官方四大 tag 只要有任何一个拉失败，就整体不采纳这次
目录，继续用缓存——否则一次半份目录会把几百个板块悄悄删掉。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from data.atomic_io import safe_write_bytes
from engine.turnover_ranking import keep_a_share, normalize_code

from . import config as ccfg
from .fuyao import FuyaoAuthError, FuyaoClient, FuyaoError

# QMT 板块定义目录里与「同花顺板块」对应的子目录（按名匹配，仅用于补空）
QMT_SECTOR_DIRS: Tuple[str, ...] = ("T概念", "D概念", "T行业")
# 官方目录至少要这么多板块才被采纳（防止半份目录把宇宙删空）
MIN_CATALOG_BOARDS = 500


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm_members(members: Iterable) -> Tuple[str, ...]:
    return tuple(sorted({m for m in (str(x or "").strip().upper() for x in (members or ())) if m}))


@dataclass(frozen=True)
class Board:
    """一个板块：官方 thscode（如 885431.TI）+ 展示名 + 所属族 + 成分股。"""

    thscode: str
    name: str
    family: str = ""
    members: Tuple[str, ...] = field(default_factory=tuple)
    members_updated: str = ""

    def to_dict(self) -> dict:
        return {"thscode": self.thscode, "name": self.name, "family": self.family,
                "members": list(self.members), "members_updated": self.members_updated}

    @classmethod
    def from_dict(cls, d) -> Optional["Board"]:
        d = d or {}
        code = str(d.get("thscode") or "").strip().upper()
        if not code:
            return None
        return cls(
            thscode=code,
            name=str(d.get("name") or "").strip(),
            family=str(d.get("family") or "").strip() or ccfg.family_of(code),
            members=_norm_members(d.get("members") or ()),
            members_updated=str(d.get("members_updated") or ""),
        )


class BoardRegistry:
    """板块目录 + 成分表（内存态，落盘走 ``save()``）。"""

    def __init__(self, boards: Iterable[Board] = (), source: str = "", updated: str = ""):
        self._boards: Dict[str, Board] = {}
        for b in boards or ():
            if isinstance(b, Board) and b.thscode:
                self._boards[b.thscode] = b
        self.source = source
        self.updated = updated or ""

    # ── 只读视图 ────────────────────────────────────────────────────────────
    def __len__(self) -> int:
        return len(self._boards)

    def __iter__(self):
        return iter([self._boards[k] for k in sorted(self._boards)])

    def __contains__(self, thscode) -> bool:
        return str(thscode or "").strip().upper() in self._boards

    def get(self, thscode) -> Optional[Board]:
        return self._boards.get(str(thscode or "").strip().upper())

    def boards(self) -> List[Board]:
        return list(self)

    def keys(self) -> List[str]:
        return sorted(self._boards)

    def of_family(self, family: str) -> List[Board]:
        return [b for b in self if b.family == family]

    def count_by_family(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for b in self:
            out[b.family] = out.get(b.family, 0) + 1
        return out

    def by_name(self) -> Dict[str, Board]:
        """名称 -> 板块；重名时取 thscode 较小的（结果稳定，便于按名兜底匹配）。"""
        out: Dict[str, Board] = {}
        for b in self:
            if not b.name:
                continue
            if b.name not in out or b.thscode < out[b.name].thscode:
                out[b.name] = b
        return out

    def missing_members(self) -> List[Board]:
        return [b for b in self if not b.members]

    def with_members(self) -> List[Board]:
        return [b for b in self if b.members]

    # ── 落盘 ────────────────────────────────────────────────────────────────
    def to_payload(self, source: str = "", updated: str = "") -> dict:
        return {"updated": updated or self.updated or now_text(),
                "source": source or self.source,
                "count": len(self),
                "boards": [b.to_dict() for b in self]}

    def save(self, path=None, source: str = "", on_error=None) -> bool:
        """原子落盘；失败返回 False（磁盘满/只读不该让整个刷新流程崩掉）。"""
        path = Path(path or ccfg.BOARDS_FILE)
        payload = self.to_payload(source=source)
        data = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
        return safe_write_bytes(str(path), data, on_error=on_error)

    @classmethod
    def load(cls, path=None) -> Optional["BoardRegistry"]:
        """读缓存；文件不存在/损坏返回 None（调用方继续降级）。"""
        path = Path(path or ccfg.BOARDS_FILE)
        try:
            raw = path.read_text(encoding="utf-8")
        except Exception:
            return None
        try:
            payload = json.loads(raw)
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        reg = cls((Board.from_dict(d) for d in (payload.get("boards") or [])),
                  source=str(payload.get("source") or ""),
                  updated=str(payload.get("updated") or ""))
        return reg if len(reg) else None

    # ── 变更 ────────────────────────────────────────────────────────────────
    def replace_catalog(self, other: "BoardRegistry", source: str = "fuyao") -> dict:
        """以另一份 registry 的**目录**为准替换（成分沿用旧值）。

        返回 ``{"added", "removed", "kept_members"}``（removed 为被删掉的板块名，
        供日志与成分变更记录使用）。
        """
        old = self._boards
        new: Dict[str, Board] = {}
        added: List[str] = []
        kept = 0
        for b in other:
            prev = old.get(b.thscode)
            if prev is None:
                added.append(b.name)
                new[b.thscode] = b
            else:
                if prev.members:
                    kept += 1
                new[b.thscode] = Board(thscode=b.thscode, name=b.name or prev.name,
                                       family=b.family or prev.family,
                                       members=prev.members,
                                       members_updated=prev.members_updated)
        removed = [old[k].name for k in old if k not in new]
        self._boards = new
        self.source = source
        self.updated = other.updated or now_text()
        return {"added": added, "removed": removed, "kept_members": kept}

    def set_members(self, thscode: str, members: Iterable, when: str = "") -> bool:
        """写入某板块的成分；内容有变化返回 True。"""
        b = self.get(thscode)
        if b is None:
            return False
        new = _norm_members(members)
        if new == b.members:
            return False
        self._boards[b.thscode] = Board(thscode=b.thscode, name=b.name, family=b.family,
                                        members=new, members_updated=when or now_text())
        return True


# ── 官方来源 ─────────────────────────────────────────────────────────────────
def fetch_official_boards(client: FuyaoClient,
                          min_boards: int = MIN_CATALOG_BOARDS) -> BoardRegistry:
    """拉官方板块宇宙（.TI 代码表，按族前缀筛；不取成分）。

    宇宙以代码表口径为准（854 个），比 catalog 的四个 tag 多 6 个宽基样本股板块。
    取不全（分页中途失败 / 数量明显偏少）就整体放弃：半份宇宙会把几百个板块删掉。
    不属于五大族前缀的（如 991001.TI 上证指数(旧)）跳过。
    """
    rows: Dict[str, Tuple[str, str]] = {}
    for code, name in client.list_index_tickers():
        if code.endswith(".TI") and ccfg.family_of(code):
            rows.setdefault(code, (code, name))
    if len(rows) < int(min_boards):
        raise FuyaoError("板块目录只拿到 %d 个（少于 %d），判为异常不采纳"
                         % (len(rows), min_boards))
    reg = BoardRegistry(
        (Board(thscode=code, name=name, family=ccfg.family_of(code))
         for code, name in sorted(rows.values())),
        source="fuyao", updated=now_text())
    return reg


def fill_official_members(client: FuyaoClient, registry: BoardRegistry,
                          subset: Optional[Sequence[str]] = None,
                          progress: Optional[Callable] = None,
                          when: str = "",
                          stop: Optional[Callable[[], bool]] = None) -> List[dict]:
    """逐个板块拉官方成分（官方接口只接受单个 thscode，串行）。

    ``progress(done, total, board, error)`` 供后台线程上报心跳。
    返回**成分发生变化**的板块列表；首次填充（原来没有成分）不算变化，不记流水。
    """
    targets = [registry.get(t) for t in (subset if subset is not None else registry.keys())]
    targets = [b for b in targets if b is not None]
    total = len(targets)
    changes: List[dict] = []
    when = when or now_text()
    for i, b in enumerate(targets, 1):
        if stop is not None and stop():
            break
        err = None
        try:
            members = client.constituents(b.thscode)
        except FuyaoError as e:
            members, err = None, e
        if members is not None and registry.set_members(b.thscode, members, when=when):
            old = set(b.members)
            new = set(registry.get(b.thscode).members)
            if old:  # 首次填充不算「变更」
                changes.append({"when": when, "thscode": b.thscode, "name": b.name,
                                "old_n": len(old), "new_n": len(new),
                                "added": sorted(new - old), "removed": sorted(old - new)})
        if progress is not None:
            try:
                progress(i, total, b, err)
            except Exception:
                pass
    return changes


# ── 本地 QMT 兜底 ────────────────────────────────────────────────────────────
def load_qmt_members(dirs: Sequence[str] = QMT_SECTOR_DIRS, xt=None) -> Dict[str, List[str]]:
    """兼容旧调用：QMT 板块源已移除，恒返回空表，由随包快照兜底。"""
    return {}


def fill_local_members(registry: BoardRegistry, mapping: Optional[Dict[str, List[str]]] = None,
                       when: str = "") -> int:
    """用 QMT 板块成分按名补**空缺**板块，返回补齐个数（绝不覆盖已有成分）。"""
    if mapping is None:
        mapping = load_qmt_members()
    if not mapping:
        return 0
    by_name = registry.by_name()
    when = when or now_text()
    filled = 0
    for name, codes in mapping.items():
        b = by_name.get(name)
        if b is None or b.members or not codes:
            continue
        if registry.set_members(b.thscode, codes, when=when):
            filled += 1
    return filled


# ── 编排 ─────────────────────────────────────────────────────────────────────
def ensure_registry(client: Optional[FuyaoClient] = None,
                    logger: Optional[Callable[[str], None]] = None,
                    path=None, fallback_path=None,
                    qmt_mapping: Optional[Dict[str, List[str]]] = None) -> BoardRegistry:
    """拿到一份可用的 registry：官方目录 → 缓存成分 → QMT 补空 → 随包快照。

    只负责「目录 + 已有成分」的拼装；**成分的定期刷新**由 service 层另起后台任务
    （854 个板块串行约 13 分钟，绝不能塞进启动路径）。
    """
    def log(msg: str) -> None:
        if logger is not None:
            try:
                logger(msg)
            except Exception:
                pass

    cache_path = Path(path or ccfg.BOARDS_FILE)
    fallback = Path(fallback_path or ccfg.BOARDS_FALLBACK_FILE)
    reg = BoardRegistry.load(cache_path)
    if reg is not None:
        log("[概念追踪] 读板块缓存：%d 个板块（来源 %s，%s）"
            % (len(reg), reg.source or "未知", reg.updated or "无时间"))

    if client is not None:
        try:
            fetched = fetch_official_boards(client)
        except FuyaoAuthError as e:
            log("[概念追踪] 官方目录鉴权失败，本次跳过：%s" % e)
        except FuyaoError as e:
            log("[概念追踪] 官方目录拉取失败，沿用缓存：%s" % e)
        else:
            if reg is None:
                reg = fetched
                log("[概念追踪] 首次建立板块目录：%d 个板块" % len(reg))
            else:
                diff = reg.replace_catalog(fetched)
                log("[概念追踪] 板块目录已按官方刷新：%d 个（新增 %d、移除 %d、沿用成分 %d）"
                    % (len(reg), len(diff["added"]), len(diff["removed"]),
                       diff["kept_members"]))
                if diff["removed"]:
                    log("[概念追踪] 官方目录里已无这些板块：%s" % "、".join(diff["removed"][:20]))

    if reg is None:
        reg = BoardRegistry.load(fallback)
        if reg is not None:
            log("[概念追踪] 用随包兜底板块快照：%d 个板块" % len(reg))

    if reg is None:
        log("[概念追踪] 没有板块目录可用（无缓存 / 无 Key / 无随包快照）")

    if reg is not None:
        filled = fill_local_members(reg, mapping=qmt_mapping)
        if filled:
            log("[概念追踪] 本地 QMT 板块补空成分：%d 个板块" % filled)
    return reg if reg is not None else BoardRegistry()