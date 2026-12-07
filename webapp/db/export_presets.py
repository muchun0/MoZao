# -*- coding: utf-8 -*-
"""R42 用户自定义导出预设数据访问（export_presets）。

内置预设随代码发布（`novel_gen/export/export_presets.json`），本表只存用户自定义预设；
`rules_json` 结构见 `novel_gen/export/presets.py::RULES_FIELDS`。
本模块是 export_presets 唯一写 SQL 的地方，SQL 全部参数化。
"""
from __future__ import annotations

import json
import uuid

from .base import _connect

__all__ = [
    "new_preset_id", "list_presets", "get_preset", "find_preset",
    "create_preset", "update_preset", "delete_preset",
]


def new_preset_id() -> str:
    """预设主键：ep_ + 16 位十六进制（与 ap_ 等既有 id 风格一致）。"""
    return "ep_" + uuid.uuid4().hex[:16]


def _decode_rules(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _row_to_dict(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["rules"] = _decode_rules(d.pop("rules_json", None))
    d["user_id"] = int(d.get("user_id") or 0)
    return d


def list_presets(user_id: int, project_id: str) -> list[dict]:
    """某用户在某项目下的自定义预设（新→旧）。"""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id,user_id,project_id,name,rules_json,created_at,updated_at "
            "FROM export_presets WHERE user_id=%s AND project_id=%s "
            "ORDER BY created_at DESC",
            (int(user_id), project_id or ""),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_preset(ep_id: str, user_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id,user_id,project_id,name,rules_json,created_at,updated_at "
            "FROM export_presets WHERE id=%s AND user_id=%s",
            (ep_id, int(user_id)),
        ).fetchone()
    return _row_to_dict(row)


def find_preset(user_id: int, project_id: str, name: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id,user_id,project_id,name,rules_json,created_at,updated_at "
            "FROM export_presets WHERE user_id=%s AND project_id=%s AND name=%s",
            (int(user_id), project_id or "", name or ""),
        ).fetchone()
    return _row_to_dict(row)


def create_preset(user_id: int, project_id: str, name: str, rules: dict) -> str:
    ep_id = new_preset_id()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO export_presets (id,user_id,project_id,name,rules_json) "
            "VALUES (%s,%s,%s,%s,%s)",
            (ep_id, int(user_id), project_id or "", name,
             json.dumps(rules or {}, ensure_ascii=False)),
        )
    return ep_id


def update_preset(ep_id: str, user_id: int, name: str, rules: dict) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE export_presets SET name=%s, rules_json=%s, updated_at=NOW() "
            "WHERE id=%s AND user_id=%s",
            (name, json.dumps(rules or {}, ensure_ascii=False), ep_id, int(user_id)),
        )
        return cur.rowcount > 0


def delete_preset(ep_id: str, user_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM export_presets WHERE id=%s AND user_id=%s",
            (ep_id, int(user_id)),
        )
        return cur.rowcount > 0
