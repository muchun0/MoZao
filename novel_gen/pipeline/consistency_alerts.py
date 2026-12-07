# -*- coding: utf-8 -*-
"""R40 一致性告警只读投影（不新增判定算法）。

定位：
- 判定一律复用既有模块：`book_facts.BookFacts`（内部走 `state.conflict_rules`）、
  `plan_graph.diff`、`consistency_report`（章节质检/全书校验）、`reader_ledger` 伏笔、
  `state.graph.validate`；
- 本模块只做「按章过滤 + 严重度分级 + 双端定位 + 去重」，不落任何告警快照；
- 误报标记落 `projects/{id}/alert_ignored.json`，拒绝清单复用 R36
  `polish/session.record_rejection(scope="consistency")`，不另建第二个写入口。

aid 约定：`{ch}-{aid_hash}`，其中 `aid_hash = sha1(kind + ch + 规范化证据片段)`，
去空白与标点，保证同一问题复检稳定（REQ-R40 第八章）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import replace
from pathlib import Path

from . import consistency_report as report
from .book_facts import BookFacts
from .chapter_staleness import build_chapter_staleness
from .memory import Memory
from .polish.session import atomic_write_json
from .state import plan_graph
from .state.graph import CanonGraph

logger = logging.getLogger(__name__)

#: 告警类型（TECH-R40 §2.2；只做映射，不新增判定）
ALERT_KINDS = ("death_state", "item_owner", "timeline",
               "mechanism_direction", "foreshadow_due", "setting_conflict")

KIND_LABELS = {
    "death_state": "人物生死",
    "item_owner": "物品归属",
    "timeline": "时间线",
    "mechanism_direction": "机制数字",
    "foreshadow_due": "伏笔到期",
    "setting_conflict": "设定冲突",
}

#: 默认只出 fatal/major，minor 折叠（REQ-R40 噪音控制）
LEVEL_RANK = {"fatal": 0, "major": 1, "minor": 2}
SEVERITY_TO_LEVEL = {"high": "fatal", "medium": "major", "low": "minor", "info": "minor"}
DEFAULT_VISIBLE_LEVELS = {"fatal", "major"}

MAX_ALERTS = 50
MAX_EVIDENCE = 3
MAX_COUNTER_SCAN = 40          # 对照章最多回扫的章数（避免大书拖慢单章告警）
QUOTE_TEXT_LIMIT = 160

IGNORED_FILE = "alert_ignored.json"
_IGNORE_LOCK = threading.RLock()
_PUNCT_RE = re.compile(r"[\s\u3000-\u303f\uff00-\uffef!-/:-@\[-`{-~]+")
_TWO_SIDE_RE = re.compile(
    r"前一处[：:]\s*(.*?)[；;，。\n』”\"]+后一处[：:]\s*(.*)$", re.S)

RULE_TO_KIND = {
    "death_state": "death_state",
    "item_owner": "item_owner",
    "mechanism_delta": "mechanism_direction",
    "address_drift": "setting_conflict",
    "time_reverse": "timeline",
}

_KIND_KEYWORDS = (
    ("death_state", ("已死", "死亡", "身亡", "身死", "殒命", "复活", "死而", "出场")),
    ("item_owner", ("物品", "归属", "持有", "所有", "拿着", "收进", "易主", "丢失")),
    ("timeline", ("时间线", "时序", "时间倒", "先后", "第.*天", "时间应")),
    ("mechanism_direction", ("机制", "数值", "数字", "只能增", "只能减", "方向")),
    ("foreshadow_due", ("伏笔", "回收", "到期", "承诺")),
)

ADVICE = {
    "death_state": "核对两处原文：要么改掉本章的出场，要么确认死亡记录是否记错；确认后可在下方把这类写法加入拒绝清单。",
    "item_owner": "核对物品在哪一章换了手；如果确实易主，在本章补一句转移过程，别让归属凭空变化。",
    "timeline": "把两处时间统一到同一条时间线上；必要时本章补一句时间过渡。",
    "mechanism_direction": "核对面板数字的方向与差值，确认是写错还是账本记错，再统一一处。",
    "foreshadow_due": "这章或接下来一两章找机会回收；如果这条线不打算用了，就在正文里明确放弃或转作别的用途。",
    "setting_conflict": "打开两处原文对照，把说法统一成你现在的设定；如果设定本身改了，记得顺手更新世界观。",
}


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_evidence(text) -> str:
    """证据规范化：去空白与中英文标点、转小写（hash 稳定性的唯一口径）。"""
    return _PUNCT_RE.sub("", str(text or "")).lower()


def aid_hash(kind: str, chapter_no: int, quotes) -> str:
    """稳定告警 id：kind + 章号 + 规范化证据片段（去空白与标点）。"""
    parts = sorted({normalize_evidence(q) for q in (quotes or []) if normalize_evidence(q)})
    raw = f"{kind}\x1f{int(chapter_no)}\x1f" + "\x1f".join(parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def make_aid(kind: str, chapter_no: int, quotes) -> tuple[str, str]:
    """返回（aid, aid_hash）；aid 带章号前缀，便于证据接口无需再扫全书。"""
    h = aid_hash(kind, chapter_no, quotes)
    return f"{int(chapter_no)}-{h}", h


def level_for(severity: str) -> str:
    return SEVERITY_TO_LEVEL.get(str(severity or "").lower(), "minor")


def classify_rule(rule: str) -> str:
    return RULE_TO_KIND.get(str(rule or ""), "setting_conflict")


def classify_conflict(item: dict) -> str:
    """章节质检/全书校验记录 → kind；仅按类型关键词归类，不改判定结论。"""
    blob = f"{item.get('type', '')} {item.get('detail', '')} {item.get('category_label', '')}"
    for kind, words in _KIND_KEYWORDS:
        if any(re.search(w, blob) for w in words):
            return kind
    return "setting_conflict"


# ---------------- 双端证据定位 ----------------

class _TextCache:
    """按需读取章节正文并缓存；一次告警请求内复用，避免重复读盘。"""

    def __init__(self, store):
        self.store = store
        self._cache: dict[int, str] = {}

    def get(self, chapter_no: int) -> str:
        chapter_no = _int(chapter_no)
        if chapter_no <= 0:
            return ""
        if chapter_no not in self._cache:
            try:
                chapter = self.store.load_chapter(chapter_no)
                self._cache[chapter_no] = str(getattr(chapter, "content", "") or "")
            except Exception:
                logger.warning("读取第 %s 章正文失败（证据定位降级）", chapter_no, exc_info=True)
                self._cache[chapter_no] = ""
        return self._cache[chapter_no]

    def find(self, chapter_no: int, quote: str) -> dict | None:
        """在指定章定位原文片段；先精确匹配，再截短关键片段兜底。"""
        text = self.get(chapter_no)
        quote = str(quote or "").strip()
        if not text or not quote:
            return None
        pos = text.find(quote)
        if pos < 0 and len(quote) > 12:
            pos = text.find(quote[:12])
        if pos < 0:
            return None
        hit = quote if text.startswith(quote, pos) else text[pos:pos + min(len(quote), QUOTE_TEXT_LIMIT)]
        return {"ch": int(chapter_no), "offset": pos, "quote": _clip(hit), "source": "chapter"}


def _clip(text: str) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= QUOTE_TEXT_LIMIT else text[: QUOTE_TEXT_LIMIT - 1] + "…"


def _locate(cache: _TextCache, quote: str, current_ch: int, prefer_ch: int = 0) -> dict | None:
    """定位一段证据：优先指定对照章，其次回扫已写章节（有界）。"""
    quote = str(quote or "").strip()
    if not quote:
        return None
    # 对照证据优先指定章，再回本章；二者都没有才回扫（保证双端定位不串章）
    if prefer_ch and _int(prefer_ch) != current_ch:
        hit = cache.find(prefer_ch, quote)
        if hit:
            return hit
    hit = cache.find(current_ch, quote)
    if hit:
        return hit
    try:
        nos = report.chapter_numbers(cache.store)
    except Exception:
        logger.warning("章节列表读取失败（对照证据定位降级）", exc_info=True)
        return None
    for no in reversed(nos[-MAX_COUNTER_SCAN:]):
        if no == current_ch:
            continue
        hit = cache.find(no, quote)
        if hit:
            return hit
    return None


def _build_evidence(cache: _TextCache, chapter_no: int, refs: list[dict]) -> tuple[dict | None, list[dict]]:
    """refs: [{quote, prefer_ch}]；返回（本章 span, 双端 evidence 列表）。"""
    span = None
    evidence: list[dict] = []
    seen: set[str] = set()
    for ref in refs:
        quote = str((ref or {}).get("quote") or "").strip()
        if not quote:
            continue
        hit = _locate(cache, quote, chapter_no, _int((ref or {}).get("prefer_ch")))
        if hit is None:
            # 设定原文等非章节证据：保留可读原文，标明来源，不伪造章号
            key = f"setting:{normalize_evidence(quote)}"
            if key not in seen and len(evidence) < MAX_EVIDENCE:
                seen.add(key)
                evidence.append({"ch": 0, "offset": None, "quote": _clip(quote),
                                 "source": str((ref or {}).get("source") or "setting")})
            continue
        if hit["ch"] == chapter_no and span is None:
            span = hit
        key = f"{hit['ch']}:{hit['offset']}"
        if key not in seen and len(evidence) < MAX_EVIDENCE:
            seen.add(key)
            evidence.append(hit)
    return span, evidence


# ---------------- 各来源 → 告警 ----------------

def _rule_alerts(store, cfg, chapter_no: int, cache: _TextCache, unavailable: list) -> list[dict]:
    """确定性冲突规则（死亡/物品/机制/称谓/时间）：复用 BookFacts，不另写判定。"""
    try:
        cfg2 = replace(cfg, conflict_guard=True) if hasattr(cfg, "__dataclass_fields__") else cfg
        rows = BookFacts(store, cfg2).violation_list(at_ch=chapter_no)
    except Exception:
        logger.exception("确定性冲突规则读取失败（按 kind 降级）: ch=%s", chapter_no)
        unavailable.append({"kind": "conflict_rules", "reason": "确定性冲突规则读取失败"})
        return []
    out: list[dict] = []
    for v in rows:
        if _int(v.get("ch")) != chapter_no:
            continue
        rule = str(v.get("rule") or "")
        kind = classify_rule(rule)
        expected = str(v.get("expected") or "")
        actual = str(v.get("actual") or "")
        evidence_ch = _int(v.get("evidence_ch"))
        focus = _rule_focus(rule, expected, actual)
        refs = [{"quote": _strip_actual_prefix(actual), "prefer_ch": chapter_no},
                {"quote": focus, "prefer_ch": evidence_ch}]
        span, evidence = _build_evidence(cache, chapter_no, refs)
        quotes = [r["quote"] for r in refs if r.get("quote")]
        aid, h = make_aid(kind, chapter_no, quotes)
        out.append(_alert(aid, h, kind, chapter_no, level_for(v.get("severity")),
                          f"{expected}；{actual}", ADVICE[kind], span, evidence,
                          source="conflict_rules", focus=focus))
    return out


def _strip_actual_prefix(text: str) -> str:
    return re.sub(r"^第\s*\d+\s*章(事件)?[：:]\s*", "", str(text or "")).strip()


def _rule_focus(rule: str, expected: str, actual: str) -> str:
    """从规则结论里取可定位的主体（人名/物品/机制键/天数）。"""
    if rule == "death_state":
        m = re.match(r"^(.+?)已于", expected)
        return m.group(1).strip() if m else ""
    if rule == "item_owner":
        m = re.search(r"「(.+?)」", expected)
        return m.group(1).strip() if m else ""
    if rule == "mechanism_delta":
        m = re.match(r"^(.+?)\s*只能", expected)
        return m.group(1).strip() if m else ""
    if rule == "address_drift":
        m = re.search(r"「(.+?)」", actual)
        return m.group(1).strip() if m else ""
    if rule == "time_reverse":
        m = re.search(r"第\s*\d+\s*天", actual)
        return m.group(0) if m else ""
    return ""


def _plan_alerts(store, cfg, chapter_no: int, cache: _TextCache,
                 graph: dict | None, unavailable: list) -> list[dict]:
    """Plan 期望 vs 本章实际：只取阻断项与到期未收伏笔，映射成告警。"""
    try:
        plan = plan_graph.load(store)
        if not plan:
            return []
        observed = plan_graph.observe(store, chapter_no)
        fs = store.load_foreshadow_commitment() or {}
        diff = plan_graph.diff(plan, chapter_no, observed, canon=graph, foreshadowing=fs)
    except Exception:
        logger.exception("Plan 差异读取失败（按 kind 降级）: ch=%s", chapter_no)
        unavailable.append({"kind": "plan_graph", "reason": "Plan 约束对比读取失败"})
        return []
    out: list[dict] = []
    for row in diff.get("violation") or []:
        kind = "death_state" if row.get("kind") == "forbidden_present" else "setting_conflict"
        focus = str(row.get("label") or row.get("text") or "")
        refs = [{"quote": focus, "prefer_ch": chapter_no},
                {"quote": str(row.get("text") or ""), "prefer_ch": chapter_no}]
        span, evidence = _build_evidence(cache, chapter_no, refs)
        quotes = [focus, str(row.get("text") or "")]
        aid, h = make_aid(kind, chapter_no, quotes)
        out.append(_alert(aid, h, kind, chapter_no, "fatal",
                          str(row.get("detail") or row.get("text") or "本章写法与 Plan 禁止项冲突"),
                          ADVICE[kind], span, evidence, source="plan_graph", focus=focus))
    for row in diff.get("missing") or []:
        if row.get("kind") != "must_resolve":
            continue
        focus = str(row.get("label") or "")
        refs = [{"quote": focus, "prefer_ch": 0}]
        span, evidence = _build_evidence(cache, chapter_no, refs)
        aid, h = make_aid("foreshadow_due", chapter_no, [focus, str(row.get("text") or "")])
        out.append(_alert(aid, h, "foreshadow_due", chapter_no, "major",
                          str(row.get("text") or f"第{chapter_no}章应回收伏笔「{focus}」但未回收"),
                          ADVICE["foreshadow_due"], span, evidence,
                          source="plan_graph", focus=focus))
    return out


def _report_alerts(store, chapter_no: int, cache: _TextCache, unavailable: list) -> list[dict]:
    """章节质检/全书校验记录（既有 /consistency/conflicts 同源）。"""
    try:
        items, _ = report.build_conflicts_with_counts(store)
    except Exception:
        logger.exception("体检冲突读取失败（按 kind 降级）: ch=%s", chapter_no)
        unavailable.append({"kind": "conflicts", "reason": "章节质检/全书校验记录读取失败"})
        return []
    out: list[dict] = []
    for it in items:
        if _int(it.get("chapter")) != chapter_no:
            continue
        kind = classify_conflict(it)
        detail = str(it.get("detail") or "")
        pair = _TWO_SIDE_RE.search(detail)
        refs = [{"quote": str(it.get("actual") or detail), "prefer_ch": chapter_no}]
        if pair:
            refs.insert(0, {"quote": pair.group(2).strip(), "prefer_ch": chapter_no})
            refs.insert(0, {"quote": pair.group(1).strip(), "prefer_ch": 0})
        if it.get("expected"):
            refs.append({"quote": str(it.get("expected")), "source": "setting"})
        span, evidence = _build_evidence(cache, chapter_no, refs)
        quotes = [r["quote"] for r in refs if r.get("quote")]
        aid, h = make_aid(kind, chapter_no, quotes)
        out.append(_alert(aid, h, kind, chapter_no, level_for(it.get("severity")),
                          detail or str(it.get("expected") or "有一处前后对不上"),
                          str(it.get("suggestion") or ADVICE[kind]), span, evidence,
                          source="consistency_report", focus=str(it.get("type") or "")))
    return out


def _foreshadow_alerts(store, cfg, chapter_no: int, cache: _TextCache,
                       unavailable: list) -> list[dict]:
    """伏笔到期：复用 reader_ledger 承诺状态机（overdue / due_soon）。"""
    try:
        items = report.build_foreshadow(store, cfg, chapter_no)
    except Exception:
        logger.exception("伏笔到期读取失败（按 kind 降级）: ch=%s", chapter_no)
        unavailable.append({"kind": "foreshadow", "reason": "伏笔承诺账本读取失败"})
        return []
    out: list[dict] = []
    for it in items:
        state = str(it.get("state") or "")
        if state not in ("overdue", "due_soon"):
            continue
        name = str(it.get("name") or "")
        if not name:
            continue
        buried = _int(it.get("buried_ch"))
        excerpt = str(it.get("excerpt") or "")
        refs = [{"quote": name, "prefer_ch": chapter_no},
                {"quote": excerpt, "prefer_ch": buried},
                {"quote": name, "prefer_ch": buried}]
        span, evidence = _build_evidence(cache, chapter_no, refs)
        aid, h = make_aid("foreshadow_due", chapter_no, [name, excerpt])
        out.append(_alert(aid, h, "foreshadow_due", chapter_no, "major",
                          f"伏笔「{name}」已到期（计划第{_int(it.get('reveal_ch'))}章回收），本章还没回收",
                          ADVICE["foreshadow_due"], span, evidence,
                          source="reader_ledger", focus=name))
    return out


def _graph_alerts(store, cfg, chapter_no: int, cache: _TextCache,
                  graph: dict | None, unavailable: list) -> list[dict]:
    """Canon 图结构体检（只取能定位到章的证据边问题）。"""
    # 图结构体检只在 state_graph_v2 开启时有意义；关闭时不额外制造噪音
    if not graph or not bool(getattr(cfg, "state_graph_v2", False)):
        return []
    try:
        result = CanonGraph(store, cfg).validate(graph=graph, at_ch=chapter_no)
        issues = result.get("issues") if isinstance(result, dict) else []
    except Exception:
        logger.exception("Canon 图体检失败（按 kind 降级）: ch=%s", chapter_no)
        unavailable.append({"kind": "graph", "reason": "Canon 图结构体检失败"})
        return []
    edges = {e.get("id"): e for e in graph.get("edges") or [] if e.get("id")}
    out: list[dict] = []
    for issue in issues:
        edge = edges.get(issue.get("edge") or "")
        ev = (edge or {}).get("evidence") or {}
        if _int(ev.get("ch")) != chapter_no:
            continue
        quote = str(ev.get("snippet") or "")
        refs = [{"quote": quote, "prefer_ch": chapter_no}]
        span, evidence = _build_evidence(cache, chapter_no, refs)
        aid, h = make_aid("setting_conflict", chapter_no, [str(issue.get("code")), quote])
        out.append(_alert(aid, h, "setting_conflict", chapter_no,
                          "fatal" if issue.get("severity") == "error" else "minor",
                          f"事实图结构问题：{issue.get('code')}",
                          ADVICE["setting_conflict"], span, evidence,
                          source="graph_validate", focus=str(issue.get("code") or "")))
    return out


def _alert(aid, aid_hash_, kind, chapter_no, level, message, suggestion,
           span, evidence, *, source="", focus="") -> dict:
    return {
        "aid": aid, "aid_hash": aid_hash_, "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind), "level": level,
        "ch": int(chapter_no), "message": _clip(message),
        "suggestion": _clip(suggestion), "span": span,
        "evidence": evidence, "source": source, "focus": focus,
    }


def _dedupe(alerts: list[dict]) -> list[dict]:
    """同 kind + 章 + 主体只留一条，避免多个来源对同一问题重复提示。"""
    out: list[dict] = []
    seen: set[tuple] = set()
    for a in alerts:
        key = (a["kind"], a["ch"], normalize_evidence(a.get("focus") or a.get("message")))
        if key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out


def build_alerts(store, chapter_no: int, cfg=None, *, include_minor: bool = False,
                 include_ignored: bool = False, limit: int = MAX_ALERTS) -> dict:
    """本章相关告警（只读投影）；任一来源失败按 kind 降级并留痕。"""
    chapter_no = _int(chapter_no)
    cfg = cfg or store.load_config()
    cache = _TextCache(store)
    unavailable: list[dict] = []
    graph = None
    # 只为 Plan 对比或图体检按需构图，普通告警不付这份读账本开销
    need_graph = bool(getattr(cfg, "state_graph_v2", False))
    if not need_graph:
        try:
            need_graph = bool(plan_graph.load(store))
        except Exception:
            logger.warning("Plan 图读取失败（跳过图构建）: ch=%s", chapter_no, exc_info=True)
    if need_graph:
        try:
            graph = CanonGraph(store, cfg).build(at_ch=chapter_no)
        except Exception:
            logger.exception("Canon 图构建失败（Plan/图体检降级）: ch=%s", chapter_no)

    alerts: list[dict] = []
    sources = (
        ("conflict_rules", lambda: _rule_alerts(store, cfg, chapter_no, cache, unavailable)),
        ("plan_graph", lambda: _plan_alerts(store, cfg, chapter_no, cache, graph, unavailable)),
        ("conflicts", lambda: _report_alerts(store, chapter_no, cache, unavailable)),
        ("foreshadow", lambda: _foreshadow_alerts(store, cfg, chapter_no, cache, unavailable)),
        ("graph", lambda: _graph_alerts(store, cfg, chapter_no, cache, graph, unavailable)),
    )
    for name, fn in sources:
        try:
            alerts.extend(fn())
        except Exception:
            logger.exception("告警来源执行失败（跳过 %s，不整页失败）: ch=%s", name, chapter_no)
            unavailable.append({"kind": name, "reason": f"{name} 读取异常"})

    alerts = _dedupe(alerts)
    ignored = {it.get("aid") for it in load_ignored(store) if it.get("aid")}
    if not include_ignored:
        alerts = [a for a in alerts if a["aid"] not in ignored]
    if not include_minor:
        alerts = [a for a in alerts if a["level"] in DEFAULT_VISIBLE_LEVELS]
    alerts.sort(key=lambda a: (LEVEL_RANK.get(a["level"], 9), a["kind"], a["aid"]))
    total = len(alerts)
    shown = alerts[: max(1, min(_int(limit) or MAX_ALERTS, MAX_ALERTS))]
    levels = {lv: sum(1 for a in shown if a["level"] == lv) for lv in LEVEL_RANK}
    ignored_count = sum(1 for it in load_ignored(store) if _int(it.get("ch")) == chapter_no)
    denominator = total + ignored_count
    return {
        "ch": chapter_no, "items": shown, "total": total,
        "truncated": total > len(shown), "levels": levels,
        "ignored_count": ignored_count,
        "false_positive_rate": round(ignored_count / denominator, 4) if denominator else 0.0,
        "unavailable": unavailable,
    }


# ---------------- 误报标记（落盘） ----------------

def ignored_path(store) -> Path:
    return Path(store.dir) / IGNORED_FILE


def load_ignored(store) -> list[dict]:
    p = ignored_path(store)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("误报标记文件损坏（按空清单降级）: project=%s", getattr(store, "project_id", ""))
        return []
    items = data.get("items") if isinstance(data, dict) else data
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def record_ignored(store, *, aid: str, aid_hash_: str, kind: str, chapter_no: int,
                   reason: str = "") -> dict:
    """记录误报（按 aid 幂等、原子写）；不学习、不改判定。"""
    aid = str(aid or "").strip()
    if not aid:
        raise ValueError("aid 不能为空")
    entry = {"aid": aid, "aid_hash": str(aid_hash_ or ""), "kind": str(kind or ""),
             "ch": _int(chapter_no), "reason": str(reason or "")[:500],
             "at": int(time.time())}
    with _IGNORE_LOCK:
        items = load_ignored(store)
        for old in items:
            if old.get("aid") == aid:
                return old
        items.append(entry)
        atomic_write_json(ignored_path(store), {"version": 1, "items": items})
    return entry


# ---------------- 记忆装配预览（只读） ----------------

def _chapter_goal(store, chapter_no: int) -> str:
    try:
        outline = store.load_outline()
        if outline and 1 <= chapter_no <= len(outline.chapters or []):
            card = outline.chapters[chapter_no - 1]
            return str(getattr(card, "goal", "") or getattr(card, "core_event", "") or "")
    except Exception:
        logger.warning("读取本章大纲卡失败（记忆预览目标降级为空）: ch=%s", chapter_no)
    return ""


def _split_blocks(context: str) -> list[dict]:
    blocks = []
    for i, raw in enumerate(str(context or "").split("\n\n")):
        text = raw.strip()
        if not text:
            continue
        title = text.splitlines()[0][:60]
        blocks.append({
            "index": i, "title": title, "text": text, "chars": len(text),
            "section": "strong" if ("强约束" in title or "核心锁定" in title) else "normal",
        })
    return blocks


def build_memory_preview(store, chapter_no: int, cfg=None, entity: str = "") -> dict:
    """只读记忆装配预览：直接调用生成期 `Memory.build_context`，不做二次解释。"""
    chapter_no = _int(chapter_no)
    cfg = cfg or store.load_config()
    world = store.load_world()
    if world is None:
        return {"available": False, "ch": chapter_no, "blocks": [], "entity": entity,
                "reason": "还没有世界观设定，下一章暂时装配不到设定内容"}
    try:
        window = int(getattr(cfg, "memory_window", 5) or 5)
        ctx = Memory(store, memory_window=window).build_context(
            world, chapter_no, _chapter_goal(store, chapter_no),
            skip_state_blocks=bool(getattr(cfg, "book_facts", False)))
    except Exception:
        logger.exception("记忆装配预览失败（按不可用降级）: ch=%s", chapter_no)
        return {"available": False, "ch": chapter_no, "blocks": [], "entity": entity,
                "reason": "记忆装配读取失败，本次预览不可用"}
    blocks = _split_blocks(ctx)
    key = str(entity or "").strip()
    matched = [b["index"] for b in blocks if key and key in b["text"]]
    last = _int(store.last_chapter_no())
    return {
        "available": True, "ch": chapter_no, "entity": key,
        "blocks": blocks, "block_count": len(blocks),
        "total_chars": len(ctx or ""),
        "entity_blocks": matched,
        "entity_injected": bool(matched) if key else None,
        "status": "next" if chapter_no > last else "historical",
        "reason": ("" if (not key or matched) else
                   "当前记忆装配未命中该设定：可能它还没出现在大纲/前文，或修改尚未保存"),
    }


# ---------------- 影响面（与 stale 同源） ----------------

def build_impact(store, entity: str, *, change: str = "", from_ch: int = 0,
                 cfg=None) -> dict:
    """改设定的影响面：stale 判定为权威，graph/plan 只提供原因。"""
    cfg = cfg or store.load_config()
    entity = str(entity or "").strip()
    from_ch = max(0, _int(from_ch))
    if not entity:
        raise ValueError("entity 不能为空")
    try:
        stale = build_chapter_staleness(store)
    except Exception:
        logger.exception("章节陈旧判定失败（影响面降级为空）: entity=%s", entity)
        stale = {"chapters": [], "summary": {}, "data_gaps": ["章节陈旧判定失败"]}
    summary = stale.get("summary") or {}
    stale_chapters = [int(c) for c in (summary.get("stale_chapters") or [])]

    reasons: dict[int, list[str]] = {}
    graph_rows: list = []
    try:
        gi = CanonGraph(store, cfg).impact(entity, ch=from_ch)
        graph_rows = list(gi.get("chapters") or [])
        for ch in graph_rows:
            reasons.setdefault(int(ch), []).append("事实图：该设定/物品在这一章之后仍有依赖")
    except Exception:
        logger.exception("Canon 影响面读取失败（降级为仅 stale）: entity=%s", entity)
    plan_rows: list = []
    try:
        plan = plan_graph.load(store)
        pi = plan_graph.impact(plan, entity, ch=from_ch) if plan else {}
        plan_rows = list(pi.get("chapters") or [])
        for ch in plan_rows:
            reasons.setdefault(int(ch), []).append("Plan 约束：这一章有与该设定相关的约束")
    except Exception:
        logger.exception("Plan 影响面读取失败（降级为仅 stale）: entity=%s", entity)

    written = set(report.chapter_numbers(store))
    impact_chapters = sorted({c for c in (graph_rows + plan_rows)
                              if c in written and (not from_ch or c >= from_ch)})
    # 单一影响面口径：stale 有结论时以 stale 为准；否则退回既有 impact 结果
    affected_chapters = stale_chapters or impact_chapters
    affected = [{
        "ch": ch,
        "stale": ch in stale_chapters,
        "reasons": reasons.get(ch) or (["上游设定变更：该章基于旧设定生成"] if ch in stale_chapters else []),
    } for ch in affected_chapters]
    regenerate_from = summary.get("regenerate_from") or (min(affected_chapters) if affected_chapters else None)
    return {
        "entity": entity, "change": str(change or ""), "from_ch": from_ch,
        "affected": affected, "affected_chapters": affected_chapters,
        "stale": {
            "regenerate_from": summary.get("regenerate_from"),
            "stale_chapters": stale_chapters,
            "causes": summary.get("causes") or [],
            "ranges": summary.get("ranges") or [],
        },
        "regenerate_from": regenerate_from,
        "impact_detail": {"graph_chapters": sorted(set(graph_rows)),
                          "plan_chapters": sorted(set(plan_rows))},
        "data_gaps": list(stale.get("data_gaps") or []),
    }


# ---------------- 拒绝清单（唯一写入口在 R36） ----------------

def record_consistency_rejection(store, *, chapter_no: int, original: str,
                                 kind: str = "", reason: str = "") -> dict:
    """记录批注拒绝：委托 R36 `record_rejection`，scope 固定为 consistency。"""
    from .polish.session import record_rejection
    return record_rejection(store, chapter_no=_int(chapter_no), original=str(original or ""),
                            kind=str(kind or "consistency"), scope="consistency",
                            reason=str(reason or ""))


__all__ = [
    "ALERT_KINDS", "KIND_LABELS", "aid_hash", "make_aid", "normalize_evidence",
    "build_alerts", "load_ignored", "record_ignored", "ignored_path",
    "build_memory_preview", "build_impact", "record_consistency_rejection",
    "classify_rule", "classify_conflict",
]
