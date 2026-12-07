# -*- coding: utf-8 -*-
"""R41 创作资产包：业务编排（鉴权与 HTTP 在 router，SQL 在 db 层）。

硬约束（REQ-R41 第七章）：
- 资产是快照：被调用后与项目解耦，资产再改不影响已应用的书，只做引用提示；
- 写入走既有入口：风格写项目 config，设定/伏笔写 `save_world`，术语写
  `world.terminology` + `canon.terms`；禁止绕过校验直改 JSON；
- 不静默覆盖：同名条目一律列冲突，默认保留原书；
- 导入安全：`.mzpack` 解析与解包统一走 `novel_gen.assets.pack`（路径穿越/
  解压炸弹/符号链接拒绝），失败不写半截资产；
- 资产目录固定在 `DATA_DIR/assets/{user_id}/{ap_id}/`（线上 DATA_DIR=/data 持久卷）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import uuid
from pathlib import Path

from fastapi import HTTPException

from novel_gen.assets import pack
from novel_gen.assets.distill import distill_asset
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import (
    Character, FactionCard, ForeshadowItem, LocationCard, TerminologyItem, World,
)
from novel_gen.utils.paths import get_data_dir

from .archive_service import register_canon_alias
from .db import assets as assets_db
from .logger import get_logger

logger = get_logger("server")

__all__ = [
    "enabled", "require_enabled", "asset_root", "list_assets", "distill_assets",
    "get_asset", "apply_asset", "update_asset", "delete_asset",
    "export_bytes", "import_bytes", "references_of", "apply_asset_to_project",
]

_AP_ID_RE = re.compile(r"^ap_[0-9a-f]{16}$")
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


# ---------------- 开关与存储根 ----------------

def enabled() -> bool:
    return assets_db.asset_pack_enabled()


def require_enabled() -> None:
    """关闭时资产接口一律 404（REQ-R41 可关可退）。"""
    if not enabled():
        raise HTTPException(status_code=404, detail="创作资产包未开启")


def asset_root() -> Path:
    """资产根目录：`DATA_DIR/assets`（线上 DATA_DIR=/data 才在持久卷内）。"""
    return get_data_dir() / "assets"


def _warn_if_data_dir_missing() -> None:
    """启动校验：DATA_DIR 未设置时资产会落在代码目录，重建容器即丢失。

    线上必须设置 `DATA_DIR=/data`；这里在模块导入（服务启动）时给出一次明确日志。
    """
    if (os.environ.get("DATA_DIR") or "").strip():
        return
    logger.warning("DATA_DIR 未设置：创作资产将落在代码目录 %s，重建容器会丢失；"
                   "线上必须设置 DATA_DIR=/data", asset_root())


_warn_if_data_dir_missing()


# ---------------- 本地文件读写 ----------------

def _new_ap_id() -> str:
    return "ap_" + uuid.uuid4().hex[:16]


def _pack_dir(user_id: int, ap_id: str) -> Path:
    if not _AP_ID_RE.match(str(ap_id or "")):
        raise HTTPException(status_code=400, detail="资产 id 非法")
    return asset_root() / str(int(user_id)) / ap_id


def _payload_rel(user_id: int, ap_id: str) -> str:
    return f"assets/{int(user_id)}/{ap_id}/asset.json"


def _asset_file(row: dict) -> Path:
    """按 DB 的 payload_path 定位资产文件，并校验仍在数据根内。"""
    root = get_data_dir().resolve()
    rel = str(row.get("payload_path") or "")
    target = (root / rel).resolve()
    if not rel or not target.is_relative_to(root):
        raise HTTPException(status_code=500, detail="资产路径异常")
    return target


def _read_asset_file(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.exception("资产文件读取失败: %s", path)
        raise HTTPException(status_code=500, detail="资产文件损坏或丢失")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _write_pack_dir(user_id: int, ap_id: str, asset: dict, refs: dict[str, str]) -> None:
    """写资产目录：asset.json + refs/*（refs 名已在 pack.validate_asset 校验）。"""
    directory = _pack_dir(user_id, ap_id)
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in (refs or {}).items():
        _atomic_write_bytes(directory / name, str(text or "").encode("utf-8"))
    ProjectStore._write_json(directory / "asset.json", asset)


def _remove_pack_dir(user_id: int, ap_id: str) -> None:
    try:
        shutil.rmtree(_pack_dir(user_id, ap_id), ignore_errors=True)
    except Exception:
        logger.exception("资产目录删除失败（残留待清理）: uid=%s ap=%s", user_id, ap_id)


# ---------------- 归属与台账 ----------------

def _owned_row(ap_id: str, user: dict) -> dict:
    row = assets_db.get_asset_pack(ap_id)
    if not row:
        raise HTTPException(status_code=404, detail="资产不存在")
    if int(row.get("user_id") or 0) != int(user["id"]):
        raise HTTPException(status_code=403, detail="无权访问他人资产")
    return row


def _project_lock(project_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(project_id, threading.Lock())


def _record_ref(store, row: dict, asset: dict) -> None:
    """引用台账只记不依赖：同 ap_id 幂等更新 applied_at。"""
    refs = store.load_asset_refs()
    now = pack.now_iso()
    item = {"ap_id": row["id"], "name": asset.get("name") or row.get("name"),
            "asset_type": asset.get("asset_type") or row.get("asset_type"),
            "mode": "snapshot", "applied_at": now}
    items = [x for x in (refs.get("items") or []) if x.get("ap_id") != row["id"]]
    items.append(item)
    refs["items"] = items
    store.save_asset_refs(refs)


def references_of(user: dict, ap_id: str) -> list[dict]:
    """扫描当前用户自己的书，返回引用该资产的 {project_id,title} 列表。"""
    from .core_runtime import PROJECTS_DIR
    from . import db

    out: list[dict] = []
    try:
        owners = db.all_projects()
    except Exception:
        logger.exception("读取项目归属失败（引用影响面降级为空）")
        return out
    for pid, uid in owners.items():
        if int(uid or 0) != int(user["id"]):
            continue
        try:
            store = ProjectStore.open(PROJECTS_DIR / pid)
            if any(x.get("ap_id") == ap_id for x in store.load_asset_refs().get("items") or []):
                out.append({"project_id": pid, "title": store.load_config().effective_title()})
        except Exception:
            logger.warning("资产引用扫描失败（跳过项目）: %s", pid, exc_info=True)
    return out


# ---------------- 列表 / 沉淀 ----------------

def _meta(row: dict, asset: dict | None) -> dict:
    return {
        "id": row["id"], "name": row.get("name") or (asset or {}).get("name", ""),
        "asset_type": row.get("asset_type"), "source_project_id": row.get("source_project_id", ""),
        "source_range": row.get("source_range", ""), "schema_version": row.get("schema_version", 1),
        "created_at": str(row.get("created_at") or ""), "updated_at": str(row.get("updated_at") or ""),
        "item_count": pack.item_count(asset or {}), "missing": asset is None,
    }


def list_assets(user: dict, asset_type: str = "") -> dict:
    rows = assets_db.list_asset_packs(int(user["id"]), asset_type=asset_type)
    items: list[dict] = []
    for row in rows:
        try:
            asset = _read_asset_file(_asset_file(row))
        except HTTPException:
            # 文件为准：孤儿记录清理后不再展示（TECH-R41 §六 数据一致性）
            logger.warning("资产文件缺失，清理孤儿记录: %s", row.get("id"))
            assets_db.delete_asset_pack(row["id"])
            continue
        items.append(_meta(row, asset))
    return {"items": items, "total": len(items), "types": list(pack.ASSET_TYPES)}


def _safe_name(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="资产名称不能为空")
    return text[:128]


def _refs_for(asset: dict) -> dict[str, str]:
    """资产声明了参考文本时，同步落 refs 文件（导出/导入保持声明与文件一致）。"""
    if asset.get("asset_type") == "style" and asset.get("items"):
        text = str((asset["items"][0] or {}).get("reference_text") or "")
        return {"refs/reference.txt": text}
    return {}


def distill_assets(user: dict, store: ProjectStore, types: list[str], name: str) -> dict:
    chosen = [t for t in (types or list(pack.ASSET_TYPES)) if t]
    bad = [t for t in chosen if t not in pack.ASSET_TYPES]
    if bad:
        raise HTTPException(status_code=400, detail=f"不支持的资产类型：{','.join(bad)}")
    if not chosen:
        raise HTTPException(status_code=400, detail="请至少选择一类资产")
    base = _safe_name(name or f"{store.load_config().effective_title()}资产")
    created: list[dict] = []
    for asset_type in chosen:
        asset = distill_asset(store, asset_type, base if len(chosen) == 1
                              else f"{base}·{pack.TYPE_LABELS[asset_type]}"[:128])
        ap_id = _new_ap_id()
        _write_pack_dir(int(user["id"]), ap_id, asset, _refs_for(asset))
        try:
            assets_db.create_asset_pack(
                ap_id, int(user["id"]), asset["name"], asset_type,
                _payload_rel(int(user["id"]), ap_id), int(asset["schema_version"]),
                source_project_id=asset.get("source_project_id", ""),
                source_range=asset.get("source_range", ""))
        except Exception:
            _remove_pack_dir(int(user["id"]), ap_id)
            raise
        created.append(_meta({"id": ap_id, **asset}, asset))
    logger.info("资产沉淀: uid=%s project=%s types=%s count=%d",
                user["id"], store.project_id, ",".join(chosen), len(created))
    return {"items": created, "total": len(created)}


def get_asset(user: dict, ap_id: str) -> dict:
    row = _owned_row(ap_id, user)
    path = _asset_file(row)
    if not path.exists():
        assets_db.delete_asset_pack(ap_id)
        raise HTTPException(status_code=404, detail="资产文件已丢失")
    asset = _read_asset_file(path)
    return {**_meta(row, asset), "asset": asset, "references": references_of(user, ap_id)}


# ---------------- 应用到书（snapshot） ----------------

def _load_world(store) -> World:
    return store.load_world() or World()


def _merge_taboos(world: World, taboos: list[str]) -> None:
    current = list(getattr(world, "style_taboos", None) or [])
    for raw in taboos or []:
        text = str(raw).strip()
        if text and text not in current:
            current.append(text)
    if current:
        world.style_taboos = current


def _apply_style(store, asset: dict, overwrite: bool) -> dict:
    items = asset.get("items") or []
    if not items or not isinstance(items[0], dict):
        return {"created": 0, "conflicts": [], "changed": False}
    item = items[0]
    cfg = store.load_config()
    world = _load_world(store)
    before = list(getattr(world, "style_taboos", None) or [])
    _merge_taboos(world, item.get("taboos") or [])
    changed = (world.style_taboos or []) != before
    conflicts = []
    style_written = False
    has_style = bool((getattr(cfg, "style_role_prompt", "") or "").strip()
                     or int(getattr(cfg, "style_role_id", 0) or 0))
    if has_style and not overwrite:
        conflicts.append({"kind": "style", "name": item.get("name") or asset["name"],
                          "reason": "项目已选风格，保留原设置（可显式覆盖）"})
    else:
        cfg.style_role_id = 0  # 资产不是 DB 风格角色，走快照字段注入
        cfg.style_role_prompt = str(item.get("role_prompt") or "").strip()
        cfg.style_role_reference = str(item.get("reference_text") or "").strip()
        store.save_config(cfg)
        style_written = True
    if changed:
        store.save_world(world, commit=True, source="user")
    return {"created": 1 if style_written else 0, "conflicts": conflicts, "changed": style_written}


_WORLD_SPECS = {
    "character": ("characters", Character),
    "faction": ("factions", FactionCard),
    "location": ("locations", LocationCard),
}


def _apply_world(store, asset: dict, overwrite: bool) -> dict:
    world = _load_world(store)
    created, conflicts = 0, []
    for raw in asset.get("items") or []:
        if not isinstance(raw, dict):
            continue
        spec = _WORLD_SPECS.get(str(raw.get("kind") or ""))
        name = str(raw.get("name") or "").strip()
        if not spec or not name:
            continue
        attr, cls = spec
        rows = list(getattr(world, attr, None) or [])
        if any(str(getattr(x, "name", "") or "").strip() == name for x in rows):
            conflicts.append({"kind": raw["kind"], "name": name, "reason": "同名条目已存在，保留原书"})
            continue
        rows.append(cls.from_dict(raw))
        setattr(world, attr, rows)
        created += 1
    if created:
        store.save_world(world, commit=True, source="user")
    return {"created": created, "conflicts": conflicts, "changed": bool(created)}


def _apply_foreshadow(store, asset: dict, overwrite: bool) -> dict:
    world = _load_world(store)
    rows = list(getattr(world, "foreshadowing", None) or [])
    existing = {str(getattr(x, "name", "") or "").strip() for x in rows}
    created, conflicts = 0, []
    for raw in asset.get("items") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        if name in existing:
            conflicts.append({"kind": "foreshadow", "name": name, "reason": "同名伏笔已存在，跳过"})
            continue
        level = str(raw.get("level") or "medium")
        rows.append(ForeshadowItem(
            name=name, buried_ch=0, reveal_ch=None,
            level=level if level in ("small", "medium", "large") else "medium",
            content=str(raw.get("content") or name),
            original_excerpt=str(raw.get("original_excerpt") or "")))
        existing.add(name)
        created += 1
    if created:
        world.foreshadowing = rows
        store.save_world(world, commit=True, source="user")
    return {"created": created, "conflicts": conflicts, "changed": bool(created)}


def _apply_terms(store, asset: dict, overwrite: bool) -> dict:
    world = _load_world(store)
    rows = list(getattr(world, "terminology", None) or [])
    existing = {str(getattr(x, "name", "") or "").strip() for x in rows}
    created, conflicts, aliases = 0, [], []
    for raw in asset.get("items") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        if name in existing:
            conflicts.append({"kind": "term", "name": name, "reason": "同名术语已存在，保留原书"})
            continue
        rows.append(TerminologyItem.from_dict(raw))
        existing.add(name)
        aliases.extend((name, a) for a in (raw.get("aliases") or []))
        created += 1
    if created:
        world.terminology = rows
        store.save_world(world, commit=True, source="user")
        for canonical, alias in aliases:
            register_canon_alias(store, alias, canonical, category="asset")
    return {"created": created, "conflicts": conflicts, "changed": bool(created)}


_APPLIERS = {
    "style": _apply_style,
    "world": _apply_world,
    "foreshadow": _apply_foreshadow,
    "terms": _apply_terms,
}


def apply_asset_to_project(store: ProjectStore, asset: dict, overwrite: bool = False) -> dict:
    """把资产快照写入项目（纯逻辑，不碰 DB；供测试与 service 复用）。"""
    asset = pack.validate_asset(asset)
    applier = _APPLIERS[asset["asset_type"]]
    result = applier(store, asset, overwrite)
    return {"asset_type": asset["asset_type"], **result}


def apply_asset(user: dict, ap_id: str, store: ProjectStore, overwrite: bool = False) -> dict:
    """应用到项目：同项目串行、台账幂等、不静默覆盖。"""
    row = _owned_row(ap_id, user)
    path = _asset_file(row)
    if not path.exists():
        raise HTTPException(status_code=404, detail="资产文件已丢失")
    asset = _read_asset_file(path)
    with _project_lock(store.project_id):
        result = apply_asset_to_project(store, asset, overwrite=overwrite)
        _record_ref(store, row, asset)
    logger.info("资产应用: uid=%s ap=%s project=%s type=%s created=%d conflicts=%d",
                user["id"], ap_id, store.project_id, asset.get("asset_type"),
                result.get("created", 0), len(result.get("conflicts") or []))
    return {"ok": True, "asset_id": ap_id, "project_id": store.project_id, **result}


# ---------------- 编辑 / 删除 ----------------

def update_asset(user: dict, ap_id: str, payload: dict) -> dict:
    row = _owned_row(ap_id, user)
    path = _asset_file(row)
    if not path.exists():
        raise HTTPException(status_code=404, detail="资产文件已丢失")
    asset = _read_asset_file(path)
    if payload.get("name") is not None:
        asset["name"] = _safe_name(payload.get("name"))
    if payload.get("items") is not None:
        if not isinstance(payload.get("items"), list):
            raise HTTPException(status_code=400, detail="items 必须是数组")
        asset["items"] = payload["items"]
    try:
        asset = pack.validate_asset(asset)
    except pack.PackError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ProjectStore._write_json(path, asset)
    assets_db.update_asset_pack(ap_id, name=asset["name"])
    logger.info("资产更新: uid=%s ap=%s items=%d", user["id"], ap_id, pack.item_count(asset))
    return {"ok": True, **_meta(row, asset)}


def delete_asset(user: dict, ap_id: str, force: bool = False) -> dict:
    row = _owned_row(ap_id, user)
    refs = references_of(user, ap_id)
    if refs and not force:
        raise HTTPException(status_code=409, detail={
            "message": "资产已被书目引用，确认删除会影响引用提示（不影响已应用内容）",
            "references": refs,
        })
    _remove_pack_dir(int(user["id"]), ap_id)
    assets_db.delete_asset_pack(ap_id)
    logger.info("资产删除: uid=%s ap=%s force=%s refs=%d", user["id"], ap_id, force, len(refs))
    return {"ok": True, "references": refs}


# ---------------- 导出 / 导入 ----------------

def export_bytes(user: dict, ap_id: str) -> tuple[str, bytes]:
    """导出 `.mzpack`：仅本人资产；文件名清洗为 ASCII 安全名。"""
    row = _owned_row(ap_id, user)
    path = _asset_file(row)
    if not path.exists():
        raise HTTPException(status_code=404, detail="资产文件已丢失")
    asset = _read_asset_file(path)
    directory = path.parent
    refs: list[tuple[str, str]] = []
    for name in asset.get("refs") or []:
        ref_file = directory / name
        if ref_file.is_file():
            refs.append((name, ref_file.read_text(encoding="utf-8")))
    if not refs:
        refs = list(_refs_for(asset).items())
    try:
        data = pack.build_pack_bytes(asset, refs)
    except pack.PackError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    filename = f"{asset.get('asset_type') or 'asset'}-{ap_id}.mzpack"
    return filename, data


def _delete_for_overwrite(user: dict, conflict: dict) -> None:
    """显式覆盖导入：先移除同名同类型旧资产（需调用方已确认 overwrite）。"""
    _remove_pack_dir(int(user["id"]), conflict["id"])
    assets_db.delete_asset_pack(conflict["id"])
    logger.warning("导入覆盖资产: uid=%s old=%s", user["id"], conflict["id"])


def import_bytes(user: dict, data: bytes, name: str = "", overwrite: bool = False) -> dict:
    """导入 `.mzpack`：先校验再写；同名同类型冲突默认拒绝，`overwrite=true` 才替换。"""
    try:
        parsed = pack.read_pack_bytes(data)
    except pack.PackError as exc:
        logger.warning("资产包导入被拒: uid=%s reason=%s", user["id"], exc)
        raise HTTPException(status_code=400, detail=str(exc))
    asset = dict(parsed["asset"])
    if name:
        asset["name"] = _safe_name(name)
    conflict = assets_db.find_asset_pack(int(user["id"]), asset["name"], asset["asset_type"])
    if conflict and not overwrite:
        raise HTTPException(status_code=409, detail={
            "message": "已存在同名同类型资产，请改名或确认覆盖",
            "conflicts": [{"id": conflict["id"], "name": conflict["name"],
                           "asset_type": conflict["asset_type"]}],
        })
    if conflict:
        _delete_for_overwrite(user, conflict)
    ap_id = _new_ap_id()
    _write_pack_dir(int(user["id"]), ap_id, asset, parsed["refs"])
    try:
        assets_db.create_asset_pack(
            ap_id, int(user["id"]), asset["name"], asset["asset_type"],
            _payload_rel(int(user["id"]), ap_id), int(asset["schema_version"]),
            source_project_id=asset.get("source_project_id", ""),
            source_range=asset.get("source_range", ""))
    except Exception:
        _remove_pack_dir(int(user["id"]), ap_id)
        raise
    logger.info("资产导入: uid=%s ap=%s type=%s items=%d refs=%d",
                user["id"], ap_id, asset["asset_type"], pack.item_count(asset), len(parsed["refs"]))
    return {"ok": True, "id": ap_id, "asset_type": asset["asset_type"],
            "name": asset["name"], "item_count": pack.item_count(asset),
            "sources": asset.get("sources") or [],
            "overwritten": conflict["id"] if conflict else ""}
