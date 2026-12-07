# -*- coding: utf-8 -*-
"""R37 设定档案索引投影（只读缓存，可重建）。

定位（硬约束，见 REQ-R37 第七章）：
- 本模块只把既有权威源（`world.json`、`book_memory.json` 的 `canon`、`chapter_state.json`、
  事件流、`materials/*.json`）投影成作者可浏览的档案缓存；
- **不参与生成**，生成只读账本；缓存可随时重建，重建幂等；
- 不写入任何权威源（写入口在 `webapp/archive_service.py`，落到既有 upsert）；
- 无 Web 依赖，纯 Python，供 webapp 与测试复用。

投影产物：`projects/{id}/archive_index.json`
`{version, source_sig, entities:[{id, kind, group, name, aliases, first_ch, last_ch,
  source:{type,ref}, risk:[]}]}`
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from pathlib import Path

from .consistency_report import collect_entities

logger = logging.getLogger(__name__)

INDEX_FILE = "archive_index.json"

#: 类型 → 作者可读分组（FR-1 的八个分组；enemy 归入「人物/生物」）
KIND_GROUPS: dict[str, str] = {
    "character": "人物",
    "enemy": "人物/生物",
    "location": "地点",
    "faction": "势力",
    "item": "物品",
    "term": "术语",
    "mechanism": "规则（机制）",
    "foreshadow": "伏笔",
    "timeline": "时间线",
}

#: 分组展示顺序（前端按此排序，不在前端重排）
GROUP_ORDER: tuple[str, ...] = (
    "人物", "人物/生物", "地点", "势力", "物品", "术语",
    "规则（机制）", "伏笔", "时间线",
)

#: 可编辑类型 → world 字段名（与 webapp/archive_service 的写入口保持一致）
_WORLD_ATTRS: dict[str, str] = {
    "character": "characters", "location": "locations", "faction": "factions",
    "item": "items", "enemy": "enemies", "term": "terminology",
    "foreshadow": "foreshadowing",
}

#: 时间线投影上限：避免超大事件流把索引撑爆（取最近 N 条；超出部分由事件接口分页）
TIMELINE_PROJECT_LIMIT = 300

#: 索引重建进程级互斥（单实例部署；同一时刻只允许一个重建任务）
_REBUILD_LOCK = threading.RLock()


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def entity_id(kind: str, name: str) -> str:
    """稳定的实体 id：kind + name 的 sha1 前 16 位（URL 安全、与顺序无关）。"""
    raw = f"{kind}\x1f{name}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def materials_dir(store) -> Path:
    """素材落盘目录（固定 projects/{id}/materials/，禁路径穿越）。"""
    return Path(store.dir) / "materials"


def _load_material_provenance(store) -> dict[str, dict]:
    """读取全部素材文件，汇总「被采纳实体名 → 来源/风险」。

    来源只存在 materials/*.json 里（不新开状态文件），实体投影时按名回链。
    """
    out: dict[str, dict] = {}
    mdir = materials_dir(store)
    if not mdir.exists():
        return out
    for p in sorted(mdir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("素材文件解析失败（跳过）: %s", p.name)
            continue
        if not isinstance(data, dict):
            continue
        source = data.get("source") or {}
        risk = data.get("risk") or []
        for ad in data.get("adopted") or []:
            if not isinstance(ad, dict):
                continue
            name = str(ad.get("name") or "").strip()
            if name:
                out[name] = {"source": source, "risk": risk}
    return out


def _collect_foreshadow(world) -> list[dict]:
    out = []
    for it in (getattr(world, "foreshadowing", None) or []):
        name = str(getattr(it, "name", "") or getattr(it, "content", "") or "").strip()
        if not name:
            continue
        buried = _int(getattr(it, "buried_ch", 0))
        reveal = getattr(it, "reveal_ch", None)
        out.append({"name": name[:80], "first_ch": buried or None,
                    "last_ch": _int(reveal) or buried or None})
    return out


def _collect_mechanism(world, canon: dict) -> list[dict]:
    out = []
    for r in (getattr(world, "mechanism_ruleset", None) or []):
        statement = str(getattr(r, "statement", "") or "").strip()
        if statement:
            out.append({"name": statement[:80], "first_ch": _int(getattr(r, "first_ch", 0)) or None,
                        "last_ch": _int(getattr(r, "first_ch", 0)) or None})
    baseline = getattr(world, "mechanism_baseline", None)
    if baseline is not None:
        try:
            if hasattr(baseline, "to_dict"):
                baseline = baseline.to_dict()
        except Exception:
            baseline = None
        if isinstance(baseline, dict) and any(str(v).strip() for v in baseline.values()):
            out.append({"name": "机制基线", "first_ch": None, "last_ch": None})
    clock = getattr(world, "clock", None)
    if clock is not None:
        try:
            if hasattr(clock, "to_dict"):
                clock = clock.to_dict()
        except Exception:
            clock = None
        if isinstance(clock, dict) and any(str(v).strip() for v in clock.values()):
            out.append({"name": "时钟规则", "first_ch": None, "last_ch": None})
    for d in (canon.get("disciplines") or []):
        rule = str((d or {}).get("rule") or "") if isinstance(d, dict) else str(d or "")
        if rule.strip():
            out.append({"name": rule.strip()[:80], "first_ch": None, "last_ch": None})
    return out


def _collect_timeline(store) -> list[dict]:
    try:
        from .state.events import EventStream
        events = EventStream(store).all()
    except Exception:
        logger.exception("事件流读取失败（时间线投影降级为空）")
        return []
    rows = []
    for ev in events[-TIMELINE_PROJECT_LIMIT:]:
        desc = str(ev.get("desc") or "").strip()
        if not desc:
            continue
        ch = _int(ev.get("ch"))
        rows.append({"name": desc[:60], "first_ch": ch or None, "last_ch": ch or None,
                     "ref": str(ev.get("id") or "")})
    return rows


def _scan_bounds(store, alias_map: dict) -> dict:
    """单次逐章扫描，返回 {name: (first_ch, last_ch)}。

    只在正文里做子串命中（与 `/consistency/entities` 同口径），一次只载入一章。
    """
    bounds: dict[str, tuple[int, int]] = {}
    try:
        iterator = store.iter_chapter_texts()
    except Exception:
        logger.exception("章节流读取失败（首末章回退为空）")
        return bounds
    for no, _title, content in iterator:
        if not content:
            continue
        for name, aliases in alias_map.items():
            if any(a and a in content for a in aliases):
                lo, hi = bounds.get(name, (no, no))
                bounds[name] = (min(lo, no), max(hi, no))
    return bounds


def _source_sig(store, world) -> str:
    """轻量来源指纹：世界/账本/记忆/素材/章节规模，用于判断缓存是否过期。"""
    h = hashlib.sha1()
    for name in ("world.json", "chapter_state.json", "book_memory.json", "memory.json"):
        p = Path(store.dir) / name
        try:
            if p.exists():
                h.update(name.encode("utf-8"))
                h.update(p.read_bytes())
        except OSError:
            continue
    mdir = materials_dir(store)
    if mdir.exists():
        h.update(b"materials:")
        for p in sorted(mdir.glob("*.json")):
            h.update(p.name.encode("utf-8"))
    try:
        nos = [int(p.stem) for p in Path(store.chapters_dir).glob("*.json") if p.stem.isdigit()]
        h.update(f"chapters:{max(nos, default=0)}:{len(nos)}".encode("utf-8"))
    except Exception:
        pass
    return h.hexdigest()[:16]


def build_index(store) -> dict:
    """构建档案投影（纯读、幂等）。任何子步骤失败都降级为空列表并留痕。"""
    world = None
    try:
        world = store.load_world()
    except Exception:
        logger.exception("world 读取失败（档案投影降级为空世界）")
    canon: dict = {}
    try:
        mem = store.load_book_memory() or {}
        canon = (mem.get("canon") or {}) if isinstance(mem, dict) else {}
    except Exception:
        logger.exception("book_memory 读取失败（canon 投影降级为空）")

    base = collect_entities(world) if world is not None else []
    entities: dict[tuple[str, str], dict] = {}
    for e in base:
        name = str(e.get("name") or "").strip()
        if not name:
            continue
        kind = str(e.get("kind") or "character")
        entities[(kind, name)] = {
            "id": entity_id(kind, name), "kind": kind,
            "group": KIND_GROUPS.get(kind, kind), "name": name,
            "aliases": list(e.get("aliases") or []),
            "first_ch": None, "last_ch": None,
            "source": {"type": "world", "ref": ""}, "risk": [],
            "_readonly": False,
        }

    # canon.terms：补术语实体；canonical 不同的术语登记为「别名 → 标准写法」关系，
    # 后续统一并到目标实体（跨类型也适用，合并同义条目走的就是这份既有账本）。
    alias_to_canonical: dict[str, str] = {}
    for term, meta in (canon.get("terms") or {}).items():
        term = str(term or "").strip()
        if not term:
            continue
        meta = meta if isinstance(meta, dict) else {}
        canonical = str(meta.get("canonical") or "").strip() or term
        first_ch = _int(meta.get("first_ch")) or None
        if canonical != term:
            alias_to_canonical[term] = canonical
        target = entities.get(("term", canonical))
        if target is None:
            target = entities.get(("term", term))
        if target is None:
            target = {
                "id": entity_id("term", term), "kind": "term", "group": "术语",
                "name": term, "aliases": [], "first_ch": None, "last_ch": None,
                "source": {"type": "canon", "ref": ""}, "risk": [], "_readonly": False,
            }
            entities[("term", term)] = target
        if canonical != term and term not in target["aliases"]:
            target["aliases"].append(term)
        if first_ch and not target.get("first_ch"):
            target["first_ch"] = first_ch

    for kind, rows in (("foreshadow", _collect_foreshadow(world)),
                       ("mechanism", _collect_mechanism(world, canon))):
        for row in rows:
            name = row["name"]
            key = (kind, name)
            if key in entities:
                continue
            eid = entity_id(kind, name)
            entities[key] = {"id": eid, "kind": kind, "group": KIND_GROUPS.get(kind, kind),
                             "name": name, "aliases": [], "first_ch": row.get("first_ch"),
                             "last_ch": row.get("last_ch"),
                             "source": {"type": kind, "ref": ""}, "risk": [],
                             "_readonly": kind == "timeline"}

    for row in _collect_timeline(store):
        name = row["name"]
        key = ("timeline", name)
        if key in entities:
            continue
        entities[key] = {"id": entity_id("timeline", f"{name}:{row.get('ref','')}"),
                         "kind": "timeline", "group": "时间线", "name": name,
                         "aliases": [], "first_ch": row.get("first_ch"),
                         "last_ch": row.get("last_ch"),
                         "source": {"type": "event", "ref": row.get("ref", "")},
                         "risk": [], "_readonly": True}

    # 同义合并：canon.terms 里登记的「别名 → 标准写法」在投影层隐藏别名条目，
    # 并把它并入目标实体的 aliases（不删除任何权威数据，重建结果稳定）。
    if alias_to_canonical:
        by_name: dict[str, list[dict]] = {}
        for e in entities.values():
            by_name.setdefault(e["name"], []).append(e)
        for alias, canonical in alias_to_canonical.items():
            targets = by_name.get(canonical) or []
            if not targets:
                continue
            target = targets[0]
            for src in by_name.get(alias) or []:
                if src is target:
                    continue
                if alias not in target["aliases"]:
                    target["aliases"].append(alias)
                entities.pop((src["kind"], src["name"]), None)

    # 首末章：一次正文扫描（与体检提及索引同口径）
    alias_map = {e["name"]: [e["name"]] + list(e["aliases"]) for e in entities.values()
                 if e["kind"] not in ("foreshadow", "mechanism", "timeline")}
    bounds = _scan_bounds(store, alias_map)

    provenance = _load_material_provenance(store)
    for name, info in provenance.items():
        for e in entities.values():
            if e["name"] == name:
                e["source"] = {"type": (info.get("source") or {}).get("type", "manual"),
                               "ref": (info.get("source") or {}).get("ref", "")}
                e["risk"] = list(info.get("risk") or [])

    # 附上可编辑条目的业务字段（前端编辑抽屉与 JSON 导出共用；只读投影，不落盘权威源）
    field_map: dict[tuple[str, str], dict] = {}
    if world is not None:
        for kind, attr in _WORLD_ATTRS.items():
            for item in (getattr(world, attr, None) or []):
                nm = str(getattr(item, "name", "") or "").strip()
                if not nm:
                    continue
                try:
                    field_map[(kind, nm)] = item.to_dict()
                except Exception:
                    field_map[(kind, nm)] = {}
    for e in entities.values():
        e["fields"] = field_map.get((e["kind"], e["name"]), {})

    out = []
    for e in entities.values():
        if e["name"] in bounds:
            lo, hi = bounds[e["name"]]
            e["first_ch"] = e["first_ch"] or lo
            e["last_ch"] = max(filter(None, [e["last_ch"], hi])) or hi
        out.append({k: v for k, v in e.items() if not k.startswith("_")})

    # 稳定排序：分组顺序 → 名称，保证两次重建逐字节一致
    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    out.sort(key=lambda x: (order.get(x["group"], 99), x["name"]))

    payload = {"version": 1, "source_sig": _source_sig(store, world), "entities": out}
    raw = json.dumps({"version": payload["version"], "entities": out},
                     ensure_ascii=False, sort_keys=True)
    payload["content_hash"] = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return payload


def write_index(store, payload: dict) -> None:
    """原子写索引文件（临时文件 + os.replace，复用 store 的原子写实现）。"""
    from novel_gen.store.project import ProjectStore
    path = Path(store.dir) / INDEX_FILE
    ProjectStore._write_json(path, payload)


def rebuild(store) -> dict:
    """重建索引并落盘（幂等）；重建失败抛给调用方显式处理。"""
    with _REBUILD_LOCK:
        payload = build_index(store)
        write_index(store, payload)
        return payload


def load_cached(store) -> dict | None:
    p = Path(store.dir) / INDEX_FILE
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("entities"), list) else None
    except (OSError, json.JSONDecodeError):
        return None


def load_or_rebuild(store) -> dict:
    """读缓存；缓存缺失或来源变化时重建。重建失败降级为现算返回（不阻塞）。"""
    cached = load_cached(store)
    try:
        sig = _source_sig(store, None)
    except Exception:
        sig = ""
    if cached is not None and cached.get("source_sig") == sig:
        return cached
    try:
        return rebuild(store)
    except Exception:
        logger.exception("档案索引重建失败（降级为现算返回）")
        return build_index(store)


def rebuild_after_chapter(store) -> None:
    """章末提交后的固定钩子：仅开关开启时重建，失败只留痕不阻塞生成。"""
    try:
        cfg = store.load_config()
        if not bool(getattr(cfg, "author_archive", False)):
            return
        rebuild(store)
    except Exception:
        logger.exception("章末档案索引重建失败（降级，不阻塞生成）: project=%s",
                         getattr(store, "project_id", ""))
