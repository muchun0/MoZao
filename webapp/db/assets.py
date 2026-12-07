# -*- coding: utf-8 -*-
"""R41 创作资产包数据层：`asset_packs` 参数化 CRUD + 全局开关读取。

SQL 只允许出现在 db 层（AGENTS.md 硬红线 5）；所有参数化，禁止字符串拼接。
资产文件本体在数据根 `assets/{user_id}/{ap_id}/`，本表只存元信息与相对路径。
"""
from __future__ import annotations

from .base import _connect, logger
from .config import coerce_config_type, get_config

__all__ = [
    "create_asset_pack", "list_asset_packs", "get_asset_pack",
    "find_asset_pack", "update_asset_pack", "delete_asset_pack",
    "asset_pack_enabled",
]

#: 资产包可更新字段白名单（防调用方写到 user_id/asset_type）
_UPDATABLE = ("name", "payload_path", "schema_version", "source_project_id", "source_range")


def create_asset_pack(ap_id: str, user_id: int, name: str, asset_type: str,
                      payload_path: str, schema_version: int = 1,
                      source_project_id: str = "", source_range: str = "") -> str:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO asset_packs "
            "(id, user_id, name, asset_type, source_project_id, source_range, payload_path, schema_version) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (ap_id, user_id, name, asset_type, source_project_id, source_range,
             payload_path, int(schema_version)),
        )
    return ap_id


def list_asset_packs(user_id: int, asset_type: str = "") -> list[dict]:
    sql = ("SELECT id, user_id, name, asset_type, source_project_id, source_range, "
           "payload_path, schema_version, created_at, updated_at FROM asset_packs WHERE user_id=%s")
    params: list = [user_id]
    if asset_type:
        sql += " AND asset_type=%s"
        params.append(asset_type)
    sql += " ORDER BY updated_at DESC, id DESC"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_asset_pack(ap_id: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, user_id, name, asset_type, source_project_id, source_range, "
            "payload_path, schema_version, created_at, updated_at FROM asset_packs WHERE id=%s",
            (ap_id,)).fetchone()
    return dict(row) if row else None


def find_asset_pack(user_id: int, name: str, asset_type: str) -> dict | None:
    """同名同类型资产（导入冲突检测用）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, user_id, name, asset_type FROM asset_packs "
            "WHERE user_id=%s AND name=%s AND asset_type=%s ORDER BY id ASC LIMIT 1",
            (user_id, name, asset_type)).fetchone()
    return dict(row) if row else None


def update_asset_pack(ap_id: str, **fields) -> bool:
    sets: list[str] = []
    vals: list = []
    for key, value in fields.items():
        if key in _UPDATABLE:
            sets.append(f"{key}=%s")
            vals.append(value)
    if not sets:
        return False
    vals.append(ap_id)
    with _connect() as conn:
        cur = conn.execute(f"UPDATE asset_packs SET {','.join(sets)} WHERE id=%s", vals)
        return cur.rowcount > 0


def delete_asset_pack(ap_id: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM asset_packs WHERE id=%s", (ap_id,))


def asset_pack_enabled() -> bool:
    """资产包全局开关（sys_config 为运行时唯一权威，默认关闭）。

    资产库是用户级能力、没有项目可承载开关快照，故以全局 sys_config 为准；
    读取失败按关闭处理并留痕（安全侧默认不可用）。
    """
    try:
        row = get_config("asset_pack")
        if not row:
            return False
        return bool(coerce_config_type(row["config_type"], row["config_value"]))
    except Exception:
        logger.exception("读取 asset_pack 开关失败（按关闭处理）")
        return False
