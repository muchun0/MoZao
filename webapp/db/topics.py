# -*- coding: utf-8 -*-
"""R35 选题草案数据访问（topic_proposals）。

选题发生在建书之前、没有项目目录可落，因此草案入库；建书成功后只保留
`status=used` + `project_id`，项目配置仍以项目本身为唯一权威源。
本模块是 topic_proposals 唯一写 SQL 的地方，SQL 全部参数化。
"""
from __future__ import annotations

import json
import uuid

from .base import _connect

__all__ = [
    "new_topic_id", "create_proposal", "get_proposal", "list_proposals",
    "update_cards", "mark_used", "count_created_today", "_ensure_topic_project_id",
]


def new_topic_id() -> str:
    """方案草案主键：tp_ + 24 位十六进制（与既有 id 风格一致）。"""
    return "tp_" + uuid.uuid4().hex[:24]


def _ensure_topic_project_id() -> None:
    """幂等迁移：topic_proposals 增加 project_id（落地建书回指，防重复建书）。

    R34 批次 0 预建表时没有该列，这里补列；新建库由 base.py 的 DDL 直接带上。
    """
    try:
        with _connect() as conn:
            row = conn.execute(
                "SHOW COLUMNS FROM topic_proposals LIKE 'project_id'").fetchone()
            if row is None:
                conn.execute(
                    "ALTER TABLE topic_proposals ADD COLUMN project_id VARCHAR(200) "
                    "NOT NULL DEFAULT '' AFTER status")
    except Exception:
        # 表尚未创建 / 连接失败时静默；init_schema 已建表，此处仅兜底
        pass


def _decode_cards(raw) -> list[dict]:
    """cards 列可能是 JSON 字符串或已解码对象，统一返回列表。"""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _row_to_dict(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["cards"] = _decode_cards(d.get("cards"))
    d["user_id"] = int(d.get("user_id") or 0)
    return d


def create_proposal(user_id: int, seed_text: str, genre: str, audience: str,
                    cards: list[dict]) -> str:
    """新建草案并返回 proposal_id（时间列用数据库默认值，避免时区/类型误差）。"""
    pid = new_topic_id()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO topic_proposals "
            "(id,user_id,seed_text,genre,audience,cards,status) "
            "VALUES (%s,%s,%s,%s,%s,%s,'draft')",
            (pid, int(user_id), seed_text or "", genre or "", audience or "",
             json.dumps(cards or [], ensure_ascii=False)))
    return pid


def get_proposal(proposal_id: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM topic_proposals WHERE id=%s", (proposal_id,)).fetchone()
        return _row_to_dict(row)


def list_proposals(user_id: int, status: str = "") -> list[dict]:
    """按 user_id 过滤的草案列表（新→旧）；status 为空表示全部。"""
    sql = "SELECT id,user_id,seed_text,genre,audience,cards,status,project_id,created_at,updated_at " \
          "FROM topic_proposals WHERE user_id=%s"
    args: list = [int(user_id)]
    if status:
        sql += " AND status=%s"
        args.append(status)
    sql += " ORDER BY created_at DESC"
    with _connect() as conn:
        rows = conn.execute(sql, args).fetchall()
        return [_row_to_dict(r) for r in rows]


def update_cards(proposal_id: str, user_id: int, cards: list[dict]) -> bool:
    """更新草案卡片（仅 draft 可写）；返回是否命中。"""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE topic_proposals SET cards=%s, updated_at=NOW() "
            "WHERE id=%s AND user_id=%s AND status='draft'",
            (json.dumps(cards or [], ensure_ascii=False), proposal_id, int(user_id)))
        return cur.rowcount > 0


def mark_used(proposal_id: str, user_id: int, project_id: str) -> bool:
    """原子把 draft 置为 used 并记录 project_id。

    `WHERE status='draft'` 保证并发下只有一个请求能落地；返回 False 表示
    其它请求已先行建书（调用方应回滚自己刚建的项目）。
    """
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE topic_proposals SET status='used', project_id=%s, updated_at=NOW() "
            "WHERE id=%s AND user_id=%s AND status='draft'",
            (project_id or "", proposal_id, int(user_id)))
        return cur.rowcount > 0


def count_created_today(user_id: int) -> int:
    """今日已创建草案数（频率限制用，整数计数不涉及金额）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM topic_proposals "
            "WHERE user_id=%s AND created_at >= CURDATE()", (int(user_id),)).fetchone()
        return int((row or {}).get("c") or 0)
