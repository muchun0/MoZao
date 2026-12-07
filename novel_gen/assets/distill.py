# -*- coding: utf-8 -*-
"""R41 从书沉淀资产：风格 / 设定骨架 / 伏笔链 / 术语表（纯 novel_gen，无 webapp 依赖）。

原则（REQ-R41 §六）：
- 资产是**快照**：沉淀后的内容与源书解耦，源书后续改动不影响资产；
- 只读源书既有权威源（config / world / chapter_versions / canon.terms），
  不新建第二状态；失败降级留痕，不阻塞；
- 输出结构由 `novel_gen.assets.pack.validate_asset` 统一校验。
"""
from __future__ import annotations

from novel_gen.pipeline.book_memory import BookMemory
from novel_gen.pipeline.style_anchor import extract_personal_anchor
from novel_gen.assets.pack import SCHEMA_VERSION, now_iso

__all__ = ["distill_asset", "build_style", "build_world", "build_foreshadow", "build_terms"]

_MAX_ITEMS = 200            # 单类条目上限（远低于包上限 500，防单类挤占）
_MAX_REFERENCE = 600        # 风格参考文本上限（与个人锚同口径）


def _source(store, cfg, chapters) -> dict:
    """来源元信息：书 id / 标题 / 章节数（导出再导入保持逐字一致）。"""
    return {
        "project_id": store.project_id,
        "title": cfg.effective_title() if cfg else "",
        "chapter_count": len(chapters),
    }


def _base(store, cfg, asset_type: str, name: str, items: list, chapters) -> dict:
    chapters = list(chapters or [])
    return {
        "schema_version": SCHEMA_VERSION,
        "asset_type": asset_type,
        "name": name,
        "created_at": now_iso(),
        "source_project_id": store.project_id,
        "source_range": f"1-{len(chapters)}" if chapters else "",
        "items": items,
        "sources": [_source(store, cfg, chapters)],
        "refs": [],
    }


def _sample_reference(chapters) -> str:
    """无人工编辑稿时，从正文章节取开头片段作为参考文本（只取样不抄袭情节）。"""
    picked: list[str] = []
    total = 0
    for ch in chapters:
        text = (getattr(ch, "content", "") or "").strip()
        if len(text) < 30:
            continue
        seg = text[:250]
        if total + len(seg) > _MAX_REFERENCE:
            break
        picked.append(seg)
        total += len(seg)
        if len(picked) >= 3:
            break
    return "\n\n".join(picked)


def build_style(store, name: str) -> dict:
    """风格资产：风格角色人设 + 参考文本 + 禁忌词。"""
    cfg = store.load_config()
    chapters = store.list_chapters()
    world = store.load_world()
    role_prompt = (getattr(cfg, "style_role_prompt", "") or "").strip()
    if not role_prompt:
        role_prompt = (getattr(cfg, "style", "") or "").strip()
    if not role_prompt:
        role_prompt = "沿用来源书的叙事节奏、句式与语感。"
    reference = (getattr(cfg, "style_role_reference", "") or "").strip()
    if not reference:
        reference = extract_personal_anchor(chapters)
    if not reference:
        reference = _sample_reference(chapters)
    taboos = []
    for raw in (getattr(world, "style_taboos", None) or []) if world else []:
        text = str(raw).strip()
        if text and text not in taboos:
            taboos.append(text)
    item = {
        "name": name,
        "role_prompt": role_prompt[:_MAX_REFERENCE * 4],
        "reference_text": reference[:_MAX_REFERENCE],
        "taboos": taboos[:50],
    }
    asset = _base(store, cfg, "style", name, [item], chapters)
    asset["refs"] = ["refs/reference.txt"]
    return asset


def build_world(store, name: str) -> dict:
    """设定模板：人物 / 势力 / 地点骨架（只取骨架字段，不搬运剧情）。"""
    cfg = store.load_config()
    chapters = store.list_chapters()
    world = store.load_world()
    items: list[dict] = []
    if world is not None:
        for c in (world.characters or [])[:_MAX_ITEMS]:
            items.append({
                "kind": "character", "name": c.name, "role": c.role, "desc": c.desc,
                "personality": c.personality, "desire": c.desire,
                "speech_style": c.speech_style, "relations": c.relations,
            })
        for f in (getattr(world, "factions", None) or [])[:_MAX_ITEMS]:
            items.append({
                "kind": "faction", "name": f.name, "goal": f.goal,
                "members": f.members, "relation_to_mc": f.relation_to_mc,
            })
        for loc in (getattr(world, "locations", None) or [])[:_MAX_ITEMS]:
            items.append({
                "kind": "location", "name": loc.name, "terrain": loc.terrain,
                "light": loc.light, "danger": loc.danger,
            })
    return _base(store, cfg, "world", name, items, chapters)


def build_foreshadow(store, name: str) -> dict:
    """伏笔模板：埋设—回收链条（跨书只保留链本身，章号由目标书重新规划）。"""
    cfg = store.load_config()
    chapters = store.list_chapters()
    world = store.load_world()
    items: list[dict] = []
    for fs in (getattr(world, "foreshadowing", None) or []) if world else []:
        fs_name = str(getattr(fs, "name", "") or "").strip()
        if not fs_name:
            continue
        items.append({
            "name": fs_name,
            "level": str(getattr(fs, "level", "") or "medium"),
            "content": str(getattr(fs, "content", "") or fs_name),
            "original_excerpt": str(getattr(fs, "original_excerpt", "") or ""),
        })
        if len(items) >= _MAX_ITEMS:
            break
    return _base(store, cfg, "foreshadow", name, items, chapters)


def _canon_term_items(store) -> list[dict]:
    """回落：world.terminology 为空时，从 book_memory.canon.terms 归并术语。"""
    try:
        bm = BookMemory(store, store.load_config())
        terms = ((bm.load().get("canon") or {}).get("terms") or {})
    except Exception:
        return []
    grouped: dict[str, list[str]] = {}
    for alias, meta in terms.items():
        canonical = str((meta or {}).get("canonical") or alias).strip()
        if not canonical:
            continue
        grouped.setdefault(canonical, [])
        if alias != canonical:
            grouped[canonical].append(str(alias))
    return [{"name": k, "aliases": v, "definition": ""} for k, v in grouped.items()]


def build_terms(store, name: str) -> dict:
    """术语表：标准写法 + 别名 + 释义。"""
    cfg = store.load_config()
    chapters = store.list_chapters()
    world = store.load_world()
    items: list[dict] = []
    for t in (getattr(world, "terminology", None) or []) if world else []:
        t_name = str(getattr(t, "name", "") or "").strip()
        if not t_name:
            continue
        items.append({
            "name": t_name,
            "aliases": [str(a).strip() for a in (getattr(t, "aliases", None) or []) if str(a).strip()],
            "definition": str(getattr(t, "definition", "") or ""),
        })
        if len(items) >= _MAX_ITEMS:
            break
    if not items:
        items = _canon_term_items(store)[:_MAX_ITEMS]
    return _base(store, cfg, "terms", name, items, chapters)


_BUILDERS = {
    "style": build_style,
    "world": build_world,
    "foreshadow": build_foreshadow,
    "terms": build_terms,
}


def distill_asset(store, asset_type: str, name: str) -> dict:
    """按类型沉淀一包资产；不支持的给 ValueError（调用方转 400）。"""
    builder = _BUILDERS.get(asset_type)
    if builder is None:
        raise ValueError(f"不支持的资产类型：{asset_type}")
    return builder(store, name)
