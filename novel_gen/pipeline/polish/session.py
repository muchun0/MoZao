# -*- coding: utf-8 -*-
"""R36 润色会话与核销台账（原子写 + 单一拒绝清单写入函数）。

职责边界：
- 会话文件 `projects/{id}/polish/{ch}/s{k}.json`：status 是核销唯一权威源；
- 正文改动一律走既有写通道 `store.inline_edit.apply_inline_text`，不另存正文副本；
- `projects/{id}/polish/rejected.json` 由本模块 `record_rejection()` 唯一写入，
  R40 一致性告警通过同一函数追加 `scope="consistency"` 记录。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from ...store.inline_edit import (
    BadAnchorError,
    StaleBaseError,
    apply_inline_text,
    current_version,
    normalize_text,
)
from ..quality.text_tools import norm_sentence

SESSION_RE = re.compile(r"^ps_ch(\d+)_(\d+)$")
_REJECTED_REL = ("polish", "rejected.json")

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class PolishError(Exception):
    """润色业务异常基类；路由层按 status_code 映射 HTTP。"""

    status_code = 400
    code = "POLISH_ERROR"

    def __init__(self, detail: str, *, code: str = "", status_code: int = 0):
        super().__init__(detail)
        self.detail = detail
        self.code = code or self.code
        self.status_code = status_code or self.status_code


class PolishNotFound(PolishError):
    status_code = 404
    code = "POLISH_NOT_FOUND"


class PolishConflict(PolishError):
    status_code = 409
    code = "POLISH_CONFLICT"


# ---------- 路径与原子写 ----------
def polish_dir(store) -> Path:
    return Path(store.dir) / "polish"


def chapter_dir(store, ch: int) -> Path:
    ch = int(ch)
    if ch <= 0:
        raise PolishNotFound("章号非法")
    return polish_dir(store) / str(ch)


def session_path(store, ch: int, k: int) -> Path:
    k = int(k)
    if k <= 0:
        raise PolishNotFound("会话序号非法")
    return chapter_dir(store, ch) / f"s{k}.json"


def rejected_path(store) -> Path:
    return Path(store.dir).joinpath(*_REJECTED_REL)


def atomic_write_json(path: Path, data) -> None:
    """临时文件 + os.replace 原子写；Windows 文件锁重试后直写回退。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 5:
                # 最后兜底：直写目标文件（极小概率损坏窗口，但避免功能不可用）
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return
            time.sleep(0.05 * (attempt + 1))


# ---------- 会话 ID / 锁 / 活跃会话 ----------
def make_session_id(ch: int, k: int) -> str:
    return f"ps_ch{int(ch)}_{int(k)}"


def parse_session_id(session_id: str) -> tuple[int, int]:
    m = SESSION_RE.match(str(session_id or ""))
    if not m:
        raise PolishNotFound(f"润色会话不存在：{session_id}")
    return int(m.group(1)), int(m.group(2))


def chapter_lock(store, ch: int) -> threading.RLock:
    """同章串行锁（进程内）；跨进程的活跃会话由 active.json 约束。"""
    key = f"{Path(store.dir).resolve()}::{int(ch)}"
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _active_path(store, ch: int) -> Path:
    return chapter_dir(store, ch) / "active.json"


def load_active(store, ch: int) -> str:
    p = _active_path(store, ch)
    if not p.exists():
        return ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return str((data or {}).get("session_id") or "")
    except (OSError, json.JSONDecodeError):
        return ""


def set_active(store, ch: int, session_id: str) -> None:
    atomic_write_json(_active_path(store, ch), {"session_id": session_id, "ts": int(time.time())})


def clear_active(store, ch: int) -> None:
    try:
        _active_path(store, ch).unlink(missing_ok=True)
    except OSError:
        pass


def next_session_index(store, ch: int) -> int:
    """当前章下一个可用会话序号（扫描 s*.json）。"""
    folder = chapter_dir(store, ch)
    if not folder.exists():
        return 1
    used = []
    for p in folder.glob("s*.json"):
        m = re.match(r"^s(\d+)\.json$", p.name)
        if m:
            used.append(int(m.group(1)))
    return max(used, default=0) + 1


# ---------- 会话读写 ----------
def load_session(store, session_id: str) -> dict:
    ch, k = parse_session_id(session_id)
    p = session_path(store, ch, k)
    if not p.exists():
        raise PolishNotFound(f"润色会话不存在：{session_id}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolishError("润色会话文件损坏", code="SESSION_CORRUPT", status_code=500) from exc
    if not isinstance(data, dict):
        raise PolishError("润色会话文件损坏", code="SESSION_CORRUPT", status_code=500)
    return data


def save_session(store, session: dict) -> None:
    ch, k = parse_session_id(session["session_id"])
    session["updated_at"] = _now()
    atomic_write_json(session_path(store, ch, k), session)


def _norm_key(text: str) -> str:
    """退回清单的规范化片段：先按句子归一化；纯标点片段保留去空白原文。"""
    raw = str(text or "")
    return norm_sentence(raw) or re.sub(r"\s+", "", raw)


def list_sessions(store, ch: int) -> list[dict]:
    folder = chapter_dir(store, ch)
    if not folder.exists():
        return []
    out = []
    for p in sorted(folder.glob("s*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    out.sort(key=lambda s: _session_sort_key(str(s.get("session_id"))))
    return out


def _session_sort_key(session_id: str) -> tuple[int, int]:
    m = SESSION_RE.match(session_id or "")
    return (int(m.group(1)), int(m.group(2))) if m else (10**9, 10**9)


def assign_iids(items: list[dict], start: int = 1) -> list[dict]:
    for idx, item in enumerate(items, start=start):
        item.setdefault("iid", f"it_{idx:03d}")
        item.setdefault("status", "pending")
    return items


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------- 草稿派生（不落盘正文副本） ----------
def build_draft(base_content: str, items: list[dict]) -> str:
    """按已接受条目从左到右拼接草稿；区间外逐字不变，重叠条目跳过。"""
    accepted = [
        it for it in (items or [])
        if it.get("status") == "accepted" and it.get("actionable", True)
        and it.get("suggested") is not None
    ]
    accepted.sort(key=lambda it: (int(it["span"][0]), int(it["span"][1])))
    out: list[str] = []
    cursor = 0
    for it in accepted:
        start, end = int(it["span"][0]), int(it["span"][1])
        if start < cursor or start < 0 or end > len(base_content) or end < start:
            continue
        # 防御：原文必须与基准一致，否则视为过期条目跳过
        if base_content[start:end] != (it.get("original") or ""):
            continue
        out.append(base_content[cursor:start])
        out.append(str(it.get("suggested") or ""))
        cursor = end
    out.append(base_content[cursor:])
    return "".join(out)


def draft_of(store, session: dict) -> str:
    """读取当前正文并按已接受条目派生草稿（正文变化时抛 409 由调用方处理）。"""
    ch = int(session["chapter"])
    chapter = store.load_chapter(ch)
    if chapter is None:
        raise PolishNotFound(f"章节 {ch} 未生成")
    base = normalize_text(chapter.content)
    return build_draft(base, session.get("items") or [])


# ---------- 核销状态流转 ----------
def accept_item(store, session: dict, iid: str) -> dict:
    """接受一条建议：只改会话草稿状态，不写正文版本；重复接受幂等。"""
    item = _find_item(session, iid)
    if item.get("status") != "accepted":
        item["status"] = "accepted"
        session["draft_rev"] = int(session.get("draft_rev") or 0) + 1
        save_session(store, session)
    return session


def reject_item(store, session: dict, iid: str, reason: str = "") -> dict:
    """退回一条建议：幂等；退回摘要写入唯一拒绝清单，后续同章不再重复提出。"""
    item = _find_item(session, iid)
    if item.get("status") != "rejected":
        item["status"] = "rejected"
        save_session(store, session)
        record_rejection(
            store,
            chapter_no=int(session["chapter"]),
            original=item.get("original") or "",
            kind=item.get("kind") or "expression",
            scope="polish",
            reason=(reason or item.get("reason") or "")[:2000],
        )
    return session


def apply_session(store, session: dict) -> dict:
    """把已接受条目一次性写成**一个**版本（source=polish），幂等。

    Returns:
        更新后的 session（含 applied_version）。
    Raises:
        StaleBaseError：正文已被他人改过（版本/哈希不符），调用方返回 409。
    """
    ch = int(session["chapter"])
    if session.get("status") == "applied" and session.get("applied_version") is not None:
        return session
    chapter = store.load_chapter(ch)
    if chapter is None:
        raise PolishNotFound(f"章节 {ch} 未生成")
    base = normalize_text(chapter.content)
    draft = build_draft(base, session.get("items") or [])
    if draft == base:
        # 无待应用改动：不新增版本，返回当前版本（apply 幂等），并结束会话占用
        session["applied_version"] = (
            int(session["applied_version"]) if session.get("applied_version") is not None
            else current_version(store, ch))
        session["status"] = "applied"
        save_session(store, session)
        clear_active(store, ch)
        return session

    res = apply_inline_text(
        store, ch, 0, len(base), draft,
        base_version=int(session["base_version"]),
        base_hash=str(session["base_hash"]),
        source="polish",
        label=f"polish:apply:{session['session_id']}",
    )
    session["applied_version"] = int(res["version"])
    session["status"] = "applied"
    save_session(store, session)
    clear_active(store, ch)
    return session


def _find_item(session: dict, iid: str) -> dict:
    for item in session.get("items") or []:
        if item.get("iid") == iid:
            return item
    raise PolishNotFound(f"建议条目不存在：{iid}")


# ---------- 拒绝清单（唯一写入函数，R36 + R40 共用） ----------
def load_rejected(store) -> list[dict]:
    p = rejected_path(store)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    items = (data or {}).get("items")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def record_rejection(store, *, chapter_no: int, original: str, kind: str,
                     scope: str = "polish", reason: str = "") -> dict:
    """把一条退回记录追加进 `polish/rejected.json`（幂等去重、原子写）。

    这是拒绝清单的**唯一写入口**：R36 润色退回与 R40 一致性误报共用，
    禁止其它模块自行读写该文件。
    """
    norm = _norm_key(original)
    if not norm:
        return {}
    ch = int(chapter_no)
    entry = {
        "ch": ch,
        "norm": norm,
        "kind": str(kind or ""),
        "scope": str(scope or "polish"),
        "original": (original or "")[:500],
        "reason": (reason or "")[:2000],
        "ts": int(time.time()),
    }
    items = load_rejected(store)
    for old in items:
        if (int(old.get("ch") or 0) == ch and old.get("norm") == norm
                and old.get("kind") == entry["kind"] and old.get("scope") == entry["scope"]):
            return old  # 幂等：同一改法只记一次
    items.append(entry)
    atomic_write_json(rejected_path(store), {"version": 1, "updated_at": _now(), "items": items})
    return entry


def is_rejected(store, chapter_no: int, original: str, kind: str,
                scope: str | None = "polish") -> bool:
    """判断某条改法是否已被退回（同章 + 规范化片段 + 类型 + 可选 scope）。"""
    norm = _norm_key(original)
    if not norm:
        return False
    ch = int(chapter_no)
    for old in load_rejected(store):
        if int(old.get("ch") or 0) != ch:
            continue
        if scope is not None and old.get("scope") != scope:
            continue
        if old.get("kind") == kind and old.get("norm") == norm:
            return True
    return False


__all__ = [
    "PolishError", "PolishNotFound", "PolishConflict",
    "polish_dir", "chapter_dir", "session_path", "rejected_path",
    "atomic_write_json", "make_session_id", "parse_session_id",
    "chapter_lock", "load_active", "set_active", "clear_active",
    "next_session_index", "load_session", "save_session", "list_sessions",
    "assign_iids", "build_draft", "draft_of",
    "accept_item", "reject_item", "apply_session",
    "load_rejected", "record_rejection", "is_rejected",
    "BadAnchorError", "StaleBaseError",
]
