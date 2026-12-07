# -*- coding: utf-8 -*-
"""R37 设定档案与素材库：业务编排（无 SQL，鉴权与 HTTP 在 router）。

硬约束（REQ-R37 第七章）：
- 档案是 `world.json` / `book_memory.canon` / `chapter_state.json` / 事件流的只读投影，
  索引仅作缓存，可重建且幂等；它不参与生成。
- 所有写入都回落既有入口：`ProjectStore.save_world`（人物/地点/势力/物品/伏笔）、
  `world.terminology` + `canon.terms`（术语与别名）、`materials/*.json`（素材来源）。
- 上传白名单 .txt/.md/.docx、单文件 ≤2MB、文件名清洗、固定落盘目录，拒绝路径穿越。
- 编辑用 `expected_version` 乐观锁，冲突返回 409。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from novel_gen.pipeline import archive_index
from novel_gen.pipeline.book_memory import BookMemory
from novel_gen.pipeline.consistency_report import search_mentions
from novel_gen.safety import basic_content_check_structured
from novel_gen.store.schemas import (
    Character, EnemyCard, FactionCard, ForeshadowItem, ItemCard,
    LocationCard, TerminologyItem, World,
)
from novel_gen.store.project import ProjectStore
from webapp.logger import get_logger
from webapp.outline_parser import ALLOWED_EXTENSIONS, extract_text

logger = get_logger("server")

#: 素材单文件上限（REQ-R37：沿用大纲导入上限；本功能显式收紧到 2MB）
MATERIAL_MAX_SIZE = 2 * 1024 * 1024
#: 单次导入文件数上限（TECH-R37 §六）
MATERIAL_MAX_FILES = 10
#: 长段引用判定阈值（引号内连续字符数）
LONG_QUOTE_CHARS = 80

_QUOTE_RE = re.compile(r"[“\"「『]([^”\"」』]{%d,})[”\"」』]" % LONG_QUOTE_CHARS)

#: 可编辑类型 → (world 字段名, 结构类)。mechanism / timeline 为只读投影。
_KIND_SPECS: dict[str, tuple[str, type]] = {
    "character": ("characters", Character),
    "location": ("locations", LocationCard),
    "faction": ("factions", FactionCard),
    "item": ("items", ItemCard),
    "enemy": ("enemies", EnemyCard),
    "term": ("terminology", TerminologyItem),
    "foreshadow": ("foreshadowing", ForeshadowItem),
}

#: 导入导出时随条目携带的业务字段（来源/风险另列，便于回链）
_EXPORT_FIELDS = ("id", "kind", "group", "name", "aliases", "first_ch", "last_ch",
                  "source", "risk")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def enabled(store) -> bool:
    try:
        return bool(getattr(store.load_config(), "author_archive", False))
    except Exception:
        logger.exception("读取 author_archive 开关失败（按关闭处理）")
        return False


def require_enabled(store) -> None:
    """开关关闭时所有档案/素材接口一律 404（REQ-R37 可关可退）。"""
    if not enabled(store):
        raise HTTPException(status_code=404, detail="设定档案未开启")


# ---------------- 索引读取 ----------------

def get_index(store) -> dict:
    return archive_index.load_or_rebuild(store)


def _version_of(index: dict) -> str:
    return str(index.get("content_hash") or "")


def _require_version(index: dict, expected) -> None:
    """乐观锁：客户端携带的版本与当前索引不一致 → 409（并发编辑一成一败）。"""
    if expected in (None, ""):
        return
    if str(expected) != _version_of(index):
        raise HTTPException(status_code=409, detail="档案已被其他编辑更新，请刷新后重试")


def _find_by_id(index: dict, eid: str) -> dict:
    for e in index.get("entities") or []:
        if e.get("id") == eid:
            return e
    raise HTTPException(status_code=404, detail=f"档案条目不存在：{eid}")


def _levenshtein_le1(a: str, b: str) -> bool:
    """两个字符串编辑距离 ≤1（FR-3 模糊检索：错一字也能命中）。"""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    short, long = (a, b) if la < lb else (b, a)
    i = 0
    while i < len(short) and short[i] == long[i]:
        i += 1
    return short[i:] == long[i + 1:]


def _match_query(entity: dict, query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    names = [str(entity.get("name") or "")] + list(entity.get("aliases") or [])
    for n in names:
        n = str(n).lower()
        if q in n or _levenshtein_le1(q, n):
            return True
    return False


def list_archive(store, kind: str = "", query: str = "") -> dict:
    """FR-1/FR-3：按类型分组 + 名称/别名检索（结果定位到条目）。"""
    require_enabled(store)
    index = get_index(store)
    items = [e for e in index.get("entities") or []
             if (not kind or e.get("kind") == kind) and _match_query(e, query)]
    groups: dict[str, list] = {}
    for e in items:
        groups.setdefault(e.get("group") or "其他", []).append(e)
    ordered = []
    for g in archive_index.GROUP_ORDER:
        if g in groups:
            ordered.append({"group": g, "items": groups.pop(g)})
    for g, rows in groups.items():
        ordered.append({"group": g, "items": rows})
    return {"version": _version_of(index), "groups": ordered, "total": len(items),
            "kinds": archive_index.KIND_GROUPS}


def get_entity(store, eid: str) -> dict:
    """FR-1：条目详情 + 提及章节（任取一个实体能看到它在哪些章被提到）。"""
    require_enabled(store)
    index = get_index(store)
    entity = _find_by_id(index, eid)
    mentions = {"chapters": [], "total_chapters": 0}
    if entity.get("kind") not in ("timeline", "mechanism"):
        try:
            mentions = search_mentions(store, entity["name"], entity.get("aliases") or [])
        except Exception:
            logger.exception("实体提及定位失败（降级为空）: %s", entity.get("name"))
    return {**entity, "mentions": mentions, "version": _version_of(index)}


# ---------------- world 写入（唯一入口：save_world） ----------------

def _load_world(store) -> World:
    world = store.load_world()
    return world if world is not None else World(world_view="", characters=[])


def _world_list(world, kind: str) -> list:
    attr, _cls = _KIND_SPECS[kind]
    rows = getattr(world, attr, None)
    if rows is None:
        rows = []
        setattr(world, attr, rows)
    return rows


def _item_name(item) -> str:
    return str(getattr(item, "name", "") or "").strip()


def _item_fields(item) -> dict:
    if hasattr(item, "to_dict"):
        try:
            return dict(item.to_dict())
        except Exception:
            pass
    return {}


def register_canon_alias(store, alias: str, canonical: str, category: str = "merge") -> None:
    """把别名→标准写法登记进 canon.terms（既有设定账本，唯一入口）。"""
    alias = str(alias or "").strip()
    canonical = str(canonical or "").strip() or alias
    if not alias or alias == canonical:
        return
    try:
        bm = BookMemory(store, store.load_config())
        data = bm.load()
        canon = data.setdefault("canon", {})
        terms = canon.setdefault("terms", {})
        prev = terms.get(alias) if isinstance(terms.get(alias), dict) else {}
        terms[alias] = {"canonical": canonical, "category": category,
                        "first_ch": int(prev.get("first_ch", 0) or 0)}
        bm.save()
    except Exception:
        logger.exception("canon.terms 别名登记失败（降级，不影响世界写入）: %s→%s", alias, canonical)


def _save_world(store, world: World) -> None:
    store.save_world(world, commit=True, source="user")


def _rebuild(store) -> dict:
    return archive_index.rebuild(store)


def _find_entity(store, kind: str, name: str) -> dict:
    index = get_index(store)
    for e in index.get("entities") or []:
        if e.get("kind") == kind and e.get("name") == name:
            return {**e, "version": _version_of(index)}
    return {}


def create_entity(store, payload: dict) -> dict:
    """FR-2：新增档案条目（写 world / canon，不新建状态文件）。"""
    require_enabled(store)
    kind = str(payload.get("kind") or "").strip()
    if kind not in _KIND_SPECS:
        raise HTTPException(status_code=400, detail=f"不支持新增的类型：{kind or '(空)'}")
    data = dict(payload.get("fields") or {})
    name = str(data.get("name") or payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="条目名称不能为空")
    data["name"] = name
    index = get_index(store)
    _require_version(index, payload.get("expected_version"))
    world = _load_world(store)
    rows = _world_list(world, kind)
    if any(_item_name(x) == name for x in rows):
        raise HTTPException(status_code=409, detail=f"同名条目已存在：{name}")
    _cls = _KIND_SPECS[kind][1]
    rows.append(_cls.from_dict(data))
    _save_world(store, world)
    if kind == "term":
        for alias in data.get("aliases") or []:
            register_canon_alias(store, alias, name)
    _rebuild(store)
    return _find_entity(store, kind, name)


def update_entity(store, eid: str, payload: dict) -> dict:
    """FR-2：编辑档案条目（合并字段，保留未传字段；带乐观锁）。"""
    require_enabled(store)
    index = get_index(store)
    entity = _find_by_id(index, eid)
    kind = entity.get("kind")
    if kind not in _KIND_SPECS:
        raise HTTPException(status_code=400, detail="该类型为只读投影，不支持编辑")
    _require_version(index, payload.get("expected_version"))
    world = _load_world(store)
    rows = _world_list(world, kind)
    match = next((x for x in rows if _item_name(x) == entity["name"]), None)
    if match is None and kind != "term":
        raise HTTPException(status_code=404, detail="权威源中找不到该条目，请重建索引后重试")
    merged = _item_fields(match) if match is not None else {"name": entity["name"]}
    merged.update({k: v for k, v in (payload.get("fields") or {}).items() if k != "name"})
    new_name = str((payload.get("fields") or {}).get("name") or payload.get("name")
                   or entity["name"]).strip() or entity["name"]
    merged["name"] = new_name
    _cls = _KIND_SPECS[kind][1]
    if match is None:
        rows.append(_cls.from_dict(merged))  # canon 独有术语：补一张世界术语卡
    else:
        rows[rows.index(match)] = _cls.from_dict(merged)
    _save_world(store, world)
    if kind == "term":
        for alias in merged.get("aliases") or []:
            register_canon_alias(store, alias, new_name)
    _rebuild(store)
    return _find_entity(store, kind, new_name)


def delete_entity(store, eid: str, expected_version=None) -> dict:
    """FR-2：删除档案条目（term 同时清理 canon.terms 里的同名/别名登记）。"""
    require_enabled(store)
    index = get_index(store)
    entity = _find_by_id(index, eid)
    kind = entity.get("kind")
    if kind not in _KIND_SPECS:
        raise HTTPException(status_code=400, detail="该类型为只读投影，不支持删除")
    _require_version(index, expected_version)
    world = _load_world(store)
    rows = _world_list(world, kind)
    keep = [x for x in rows if _item_name(x) != entity["name"]]
    if len(keep) == len(rows) and kind != "term":
        raise HTTPException(status_code=404, detail="权威源中找不到该条目")
    if len(keep) != len(rows):
        setattr(world, _KIND_SPECS[kind][0], keep)
        _save_world(store, world)
    if kind == "term":
        _purge_canon_terms(store, [entity["name"]] + list(entity.get("aliases") or []))
    _rebuild(store)
    return {"ok": True, "deleted": entity["name"]}


def _purge_canon_terms(store, names: list[str]) -> None:
    try:
        bm = BookMemory(store, store.load_config())
        data = bm.load()
        terms = (data.get("canon") or {}).get("terms") or {}
        changed = False
        for n in names:
            if n in terms:
                terms.pop(n, None)
                changed = True
        if changed:
            bm.save()
    except Exception:
        logger.exception("canon.terms 清理失败（降级）")


def merge_entities(store, from_ids: list[str], into_id: str, expected_version=None) -> dict:
    """FR-2：合并同义条目（别名登记进 canon.terms，投影层隐藏来源条目）。"""
    require_enabled(store)
    index = get_index(store)
    _require_version(index, expected_version)
    target = _find_by_id(index, into_id)
    if target.get("kind") not in _KIND_SPECS:
        raise HTTPException(status_code=400, detail="只读投影条目不可作为合并目标")
    sources = []
    for x in from_ids or []:
        if x and x != into_id:
            sources.append(_find_by_id(index, x))
    if not sources:
        raise HTTPException(status_code=400, detail="请选择至少一个待合并条目")
    world = _load_world(store)
    if target.get("kind") == "term":
        rows = _world_list(world, "term")
        match = next((x for x in rows if _item_name(x) == target["name"]), None)
        if match is not None:
            aliases = list(getattr(match, "aliases", []) or [])
            for src in sources:
                if src["name"] not in aliases:
                    aliases.append(src["name"])
            rows[rows.index(match)] = TerminologyItem(
                name=match.name, aliases=aliases, definition=getattr(match, "definition", ""))
            _save_world(store, world)
    for src in sources:
        register_canon_alias(store, src["name"], target["name"])
    _rebuild(store)
    return {"ok": True, "into": target["name"], "merged": [s["name"] for s in sources]}


# ---------------- 素材导入与风险排查 ----------------

def _clean_filename(filename: str) -> str:
    """只保留基名并清洗非法字符；任何路径分隔符/.. 一律拒绝（防路径穿越）。"""
    raw = str(filename or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise HTTPException(status_code=400, detail="文件名非法")
    name = Path(raw).name
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail="文件名非法")
    return re.sub(r'[^\w\u4e00-\u9fa5.\-]', "_", name)[:120] or "material.txt"


def scan_risks(text: str) -> list[dict]:
    """FR-5 轻量风险前置排查：敏感内容 + 疑似长段引用（只提示不改写）。"""
    risks: list[dict] = []
    for hit in basic_content_check_structured(text or ""):
        idx = (text or "").find(hit["phrase"])
        risks.append({
            "type": "sensitive", "category": hit.get("rule_category", ""),
            "offset": max(0, idx),
            "snippet": (text or "")[max(0, idx): max(0, idx) + 40],
            "suggestion": f"命中敏感内容「{hit.get('rule_desc') or hit.get('rule_category')}」，"
                          "建议改写或删除该表述",
        })
    for m in _QUOTE_RE.finditer(text or ""):
        risks.append({
            "type": "long_quote", "offset": m.start(),
            "snippet": m.group(0)[:60] + ("…" if len(m.group(0)) > 60 else ""),
            "suggestion": "疑似长段引用，注意版权风险；建议改写为转述或标注出处",
        })
    return risks


def _material_path(store, mid: str) -> Path:
    if not re.fullmatch(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{6}", str(mid or "")):
        raise HTTPException(status_code=400, detail="素材 id 非法")
    return archive_index.materials_dir(store) / f"{mid}.json"


def _write_material(path: Path, data: dict) -> None:
    """素材文件原子写（临时文件 + os.replace，避免半截 JSON）。"""
    ProjectStore._write_json(path, data)


def _new_mid() -> str:
    return time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]


def _candidates_from_text(text: str) -> list[dict]:
    """启发式候选（宁缺勿编）：大量以「姓名：描述」/「姓名 描述」开头的行视为人物候选。"""
    out: list[dict] = []
    seen = set()
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or len(line) < 4:
            continue
        m = re.match(r"^([\u4e00-\u9fa5A-Za-z·]{2,12})\s*[：:]\s*(.+)$", line)
        if not m:
            continue
        name = m.group(1).strip()
        if name in seen or name in ("人物", "角色", "主角", "配角"):
            continue
        seen.add(name)
        out.append({"kind": "character", "name": name,
                    "fields": {"name": name, "desc": m.group(2).strip()[:200]}})
    return out[:50]


def import_materials(store, files: list[tuple[str, bytes]], text: str = "",
                     source_type: str = "manual", source_ref: str = "",
                     source_note: str = "", source_url: str = "",
                     license_note: str = "") -> dict:
    """FR-4：导入素材（文件或粘贴文本），登记来源并做风险排查。

    `files` = [(filename, bytes)]；单文件 ≤2MB、白名单 .txt/.md/.docx、单次 ≤10 个。
    导入失败不写半截条目；字段不全时保留原文并标 unstructured。

    R43：`source_registry` 开启时来源类型为必填枚举（原创/公开资料/授权/拆书参考），
    并额外落 `source_url` / `license_note`；关闭时保持 R37 原有行为。
    """
    require_enabled(store)
    if len(files) > MATERIAL_MAX_FILES:
        raise HTTPException(status_code=400, detail=f"单次最多导入 {MATERIAL_MAX_FILES} 个文件")
    registry_on = bool(getattr(store.load_config(), "source_registry", False))
    source_type, source_url, license_note = _validate_source_fields(
        registry_on, source_type, source_url, license_note)
    created: list[dict] = []
    mdir = archive_index.materials_dir(store)
    mdir.mkdir(parents=True, exist_ok=True)
    payloads: list[dict] = []
    for filename, data in files:
        clean = _clean_filename(filename)
        ext = Path(clean).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=400,
                                detail=f"不支持的文件格式 {ext or '(无扩展名)'}，"
                                       "仅支持 .txt / .md / .docx")
        if len(data or b"") > MATERIAL_MAX_SIZE:
            raise HTTPException(status_code=413, detail="文件超过 2MB 限制，请精简后上传")
        try:
            content = extract_text(clean, data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        payloads.append({"title": Path(clean).stem or clean, "content": content,
                         "source": {"type": "file", "ref": clean, "note": source_note}})
    if (text or "").strip():
        payloads.append({"title": (text.strip().splitlines() or ["粘贴文本"])[0][:30],
                         "content": text.strip(),
                         "source": {"type": source_type or "manual",
                                    "ref": source_ref, "note": source_note}})
    if not payloads:
        raise HTTPException(status_code=400, detail="没有可导入的内容")
    for item in payloads:
        mid = _new_mid()
        material = {
            "mid": mid, "title": item["title"], "content": item["content"],
            "source": item["source"], "imported_at": _now(),
            "risk": scan_risks(item["content"]),
            "risk_ack": {}, "used_chs": [], "unstructured": False,
            "candidates": _candidates_from_text(item["content"]), "adopted": [],
        }
        if registry_on:
            material.update({
                "source_type": source_type, "source_note": source_note,
                "source_url": source_url, "license_note": license_note,
            })
        _write_material(mdir / f"{mid}.json", material)
        created.append({k: material[k] for k in
                        ("mid", "title", "source", "risk", "candidates", "unstructured")})
    return {"items": created, "count": len(created)}


#: R43 来源类型枚举（与 privacy_service.SOURCE_TYPES / 前端选项保持一致）
_SOURCE_TYPES = ("original", "public", "licensed", "teardown")


def _validate_source_fields(registry_on: bool, source_type: str, source_url: str,
                            license_note: str) -> tuple[str, str, str]:
    """校验 R43 来源字段；开关关闭时原样返回（R37 行为不变）。"""
    st = str(source_type or "").strip()
    url = str(source_url or "").strip()
    note = str(license_note or "").strip()
    if not registry_on:
        return st, url, note
    if st not in _SOURCE_TYPES:
        raise HTTPException(status_code=400,
                            detail="请选择来源类型：原创 / 公开资料 / 授权 / 拆书参考")
    if url and not re.match(r"^https?://", url, re.IGNORECASE):
        raise HTTPException(status_code=400, detail="来源链接必须以 http:// 或 https:// 开头")
    if len(url) > 500 or len(note) > 500:
        raise HTTPException(status_code=400, detail="来源链接/授权说明过长（≤500 字）")
    return st, url, note


def update_material_source(store, mid: str, payload: dict) -> dict:
    """R43：补齐/修改素材来源字段（导入漏填时可在列表中补，不产生第二份文件）。"""
    require_enabled(store)
    if not bool(getattr(store.load_config(), "source_registry", False)):
        raise HTTPException(status_code=404, detail="素材来源登记未开启")
    material = get_material(store, mid)
    st, url, note = _validate_source_fields(
        True, payload.get("source_type"), payload.get("source_url"),
        payload.get("license_note"))
    material.update({
        "source_type": st,
        "source_note": str(payload.get("source_note") or "").strip()[:500],
        "source_url": url,
        "license_note": note,
    })
    _write_material(_material_path(store, mid), material)
    return {"ok": True, "mid": mid, "source_type": st,
            "source_type_label": {"original": "原创", "public": "公开资料",
                                  "licensed": "授权", "teardown": "拆书参考"}[st]}


def list_materials(store) -> dict:
    require_enabled(store)
    registry_on = bool(getattr(store.load_config(), "source_registry", False))
    rows = []
    mdir = archive_index.materials_dir(store)
    paths = sorted(mdir.glob("*.json")) if mdir.exists() else []
    for p in paths:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("素材文件解析失败（跳过）: %s", p.name)
            continue
        if isinstance(d, dict):
            row = {k: d.get(k) for k in
                   ("mid", "title", "source", "risk", "imported_at",
                    "candidates", "adopted", "unstructured", "risk_ack")}
            if registry_on:
                st = str(d.get("source_type") or "")
                row.update({
                    "source_type": st if st in _SOURCE_TYPES else "",
                    "source_note": str(d.get("source_note") or ""),
                    "source_url": str(d.get("source_url") or ""),
                    "license_note": str(d.get("license_note") or ""),
                    "source_missing": st not in _SOURCE_TYPES,
                })
            rows.append(row)
    return {"items": rows, "total": len(rows), "source_registry": registry_on}


def get_material(store, mid: str) -> dict:
    require_enabled(store)
    p = _material_path(store, mid)
    if not p.exists():
        raise HTTPException(status_code=404, detail="素材不存在")
    return json.loads(p.read_text(encoding="utf-8"))


def adopt_material(store, mid: str, items: list[dict] | None = None,
                   expected_version=None) -> dict:
    """FR-4：采纳素材为档案条目（默认采纳启发式候选；回落既有 world 写入）。"""
    require_enabled(store)
    material = get_material(store, mid)
    chosen = items if items else (material.get("candidates") or [])
    if not chosen:
        raise HTTPException(status_code=400, detail="该素材没有可采纳的结构化条目，请手工新增")
    index = get_index(store)
    _require_version(index, expected_version)
    world = _load_world(store)
    adopted = []
    for raw in chosen:
        kind = str(raw.get("kind") or "character")
        if kind not in _KIND_SPECS:
            continue
        fields = dict(raw.get("fields") or {})
        name = str(fields.get("name") or raw.get("name") or "").strip()
        if not name:
            continue
        fields["name"] = name
        rows = _world_list(world, kind)
        if any(_item_name(x) == name for x in rows):
            adopted.append({"kind": kind, "name": name, "existing": True})
            continue
        rows.append(_KIND_SPECS[kind][1].from_dict(fields))
        adopted.append({"kind": kind, "name": name, "existing": False})
    _save_world(store, world)
    material["adopted"] = list(material.get("adopted") or []) + adopted
    material["used_chs"] = list(material.get("used_chs") or [])
    _write_material(_material_path(store, mid), material)
    _rebuild(store)
    return {"ok": True, "adopted": adopted}


# ---------------- 导出 / 导入 ----------------

def export_archive(store, fmt: str = "json") -> tuple[str, str]:
    """FR-6：导出 Markdown（人读）与 JSON（可再导入），含来源字段。"""
    require_enabled(store)
    index = get_index(store)
    entities = [e for e in index.get("entities") or [] if e.get("kind") != "timeline"]
    fmt = (fmt or "json").lower()
    if fmt == "md":
        lines = ["# 设定档案导出", "", f"> 导出时间：{_now()}", ""]
        groups: dict[str, list] = {}
        for e in entities:
            groups.setdefault(e.get("group") or "其他", []).append(e)
        for g in archive_index.GROUP_ORDER:
            rows = groups.get(g)
            if not rows:
                continue
            lines.append(f"## {g}")
            for e in rows:
                alias = "、".join(e.get("aliases") or [])
                src = (e.get("source") or {}).get("ref") or (e.get("source") or {}).get("type") or ""
                lines.append(f"- **{e['name']}**"
                             + (f"（别名：{alias}）" if alias else "")
                             + (f"｜来源：{src}" if src else "｜来源：未标来源"))
            lines.append("")
        return "text/markdown; charset=utf-8", "\n".join(lines)
    payload = {"format": "mozao-author-archive", "version": 1, "exported_at": _now(),
               "entities": [{**{k: e.get(k) for k in _EXPORT_FIELDS if k != "group"},
                             "fields": e.get("fields") or {}} for e in entities]}
    return "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False, indent=2)


def import_archive(store, payload: dict) -> dict:
    """FR-6：导入 JSON 恢复（按名称 upsert 到既有世界，幂等）。"""
    require_enabled(store)
    if not isinstance(payload, dict) or payload.get("format") != "mozao-author-archive":
        raise HTTPException(status_code=400, detail="不是墨造设定档案导出文件")
    rows = payload.get("entities") or []
    if not isinstance(rows, list):
        raise HTTPException(status_code=400, detail="导出文件 entities 字段非法")
    world = _load_world(store)
    imported = skipped = 0
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "")
        name = str(raw.get("name") or "").strip()
        if kind not in _KIND_SPECS or not name:
            skipped += 1
            continue
        fields = dict(raw.get("fields") or {})
        fields.setdefault("name", name)
        rows_w = _world_list(world, kind)
        match = next((x for x in rows_w if _item_name(x) == name), None)
        card = _KIND_SPECS[kind][1].from_dict(fields)
        if match is not None:
            rows_w[rows_w.index(match)] = card
        else:
            rows_w.append(card)
        imported += 1
    _save_world(store, world)
    _rebuild(store)
    return {"ok": True, "imported": imported, "skipped": skipped}


def rebuild(store) -> dict:
    """显式重建入口（供前端「重建索引」与冒烟使用）。"""
    require_enabled(store)
    payload = archive_index.rebuild(store)
    return {"ok": True, "version": _version_of(payload), "total": len(payload.get("entities") or [])}
