# -*- coding: utf-8 -*-
"""R42 发布导出增强与复盘：业务服务（检查 / 预设 / 打包 / CSV 复盘）。

分层：`webapp/routers/projects_export.py`（鉴权 + HTTP）→ 本模块 → `novel_gen/export/*`。
约束（REQ-R42 / TECH-R42 v0.3）：
- 导出、检查、复盘均只读，不写章节/账本、不扣费；
- 四格式仍走既有门面，预设只作用于打包成稿副本；
- CSV 仅 UTF-8/GBK、≤2MB、≤5000 行，解析失败不写半截数据；
- zip 由服务端模板命名，读取复用 R41 安全实现。
"""
from __future__ import annotations

import csv
import hashlib
import io
from datetime import datetime, timezone

from fastapi import HTTPException

from novel_gen.export import bundle as bundle_lib
from novel_gen.export import presets as preset_lib
from novel_gen.safety import basic_content_check_structured

from .db import export_presets as ep_db
from .logger import get_logger

logger = get_logger("export_service")

__all__ = [
    "preset_enabled", "review_enabled", "require_preset", "require_review",
    "run_check", "list_presets", "save_preset", "resolve_preset",
    "export_bundle", "import_reading_stats", "get_reading_stats",
]

_MAX_CSV_BYTES = 2 * 1024 * 1024
_MAX_CSV_ROWS = 5000
_EXPORTS_KEEP = 20


# ---------------- 开关 ----------------

def preset_enabled(store) -> bool:
    try:
        return bool(getattr(store.load_config(), "export_preset", False))
    except Exception:
        logger.exception("读取 export_preset 开关失败（按关闭处理）")
        return False


def review_enabled(store) -> bool:
    try:
        return bool(getattr(store.load_config(), "export_review", False))
    except Exception:
        logger.exception("读取 export_review 开关失败（按关闭处理）")
        return False


def require_preset(store) -> None:
    if not preset_enabled(store):
        raise HTTPException(status_code=404, detail="导出预设未开启")


def require_review(store) -> None:
    if not review_enabled(store):
        raise HTTPException(status_code=404, detail="导出复盘未开启")


# ---------------- 导出前检查（FR-2） ----------------

def _issue(kind: str, ch_no: int, title: str, detail: str, severity: str = "medium", **extra) -> dict:
    item = {"type": kind, "chapter_no": int(ch_no), "title": title,
            "detail": detail, "severity": severity}
    item.update(extra)
    return item


def _ignored_key(ignored) -> set[tuple[int, str]]:
    keys: set[tuple[int, str]] = set()
    for it in ignored or []:
        if not isinstance(it, dict):
            continue
        try:
            no = int(it.get("chapter_no") or 0)
        except (TypeError, ValueError):
            continue
        keys.add((no, str(it.get("type") or "")))
    return keys


def run_check(store, ignored=None) -> dict:
    """导出前检查：敏感词/空章/字数异常/标题重复/缺失章节；按 chapter+type 支持忽略。"""
    cfg = store.load_config()
    chapters = store.list_chapters()
    outline = store.load_outline()
    target = int(getattr(cfg, "chapter_words", 0) or 0)

    issues: list[dict] = []
    seen_titles: dict[str, int] = {}
    for ch in chapters:
        content = str(getattr(ch, "content", "") or "")
        title = str(getattr(ch, "title", "") or "").strip()
        body = content.strip()

        if not body:
            issues.append(_issue("empty", ch.no, title, "本章正文为空", "high"))

        for hit in basic_content_check_structured(content):
            issues.append(_issue(
                "compliance", ch.no, title,
                f"命中敏感词「{hit['phrase']}」（{hit['rule_desc']}）", "high",
                rule_category=hit.get("rule_category", ""), phrase=hit.get("phrase", ""),
            ))

        if body and target > 0:
            n = len(content)
            if n < target * 0.5:
                issues.append(_issue("wordcount", ch.no, title,
                                     f"本章 {n} 字，明显少于目标 {target} 字", "low"))
            elif n > target * 2.0:
                issues.append(_issue("wordcount", ch.no, title,
                                     f"本章 {n} 字，明显多于目标 {target} 字", "low"))

        key = title
        if key:
            if key in seen_titles:
                issues.append(_issue("duplicate_title", ch.no, title,
                                     f"标题与第 {seen_titles[key]} 章重复", "medium"))
            else:
                seen_titles[key] = ch.no

    present = {int(getattr(c, "no", 0)) for c in chapters}
    expected = list(range(1, len(outline.chapters) + 1)) if (outline and outline.chapters) \
        else list(range(1, max(present, default=0) + 1))
    for no in expected:
        if no not in present:
            issues.append(_issue("missing", no, "", f"缺少第 {no} 章（尚未生成）", "high"))

    ignored_keys = _ignored_key(ignored)
    kept = [i for i in issues if (i["chapter_no"], i["type"]) not in ignored_keys]
    by_type: dict[str, int] = {}
    for i in issues:
        by_type[i["type"]] = by_type.get(i["type"], 0) + 1
    return {
        "issues": kept,
        "all_count": len(issues),
        "ignored_count": len(issues) - len(kept),
        "checked_chapters": len(chapters),
        "by_type": by_type,
    }


# ---------------- 预设（FR-1） ----------------

def _builtin_list() -> list[dict]:
    items = preset_lib.list_builtin()
    return [dict(p, builtin=True) for p in items]


def _fallback_preset() -> dict:
    """内置文件缺失时的兜底预设（保证旧项目零配置可用）。"""
    return {"id": "default", "name": "通用", "builtin": True,
            **preset_lib.normalize_rules({})}


def default_preset() -> dict:
    pid = preset_lib.default_preset_id()
    for p in _builtin_list():
        if p["id"] == pid:
            return p
    items = _builtin_list()
    return items[0] if items else _fallback_preset()


def list_presets(user: dict, store) -> dict:
    require_preset(store)
    customs = []
    try:
        rows = ep_db.list_presets(int(user["id"]), store.project_id)
    except Exception:
        logger.exception("读取自定义导出预设失败（降级为仅内置）")
        rows = []
    for r in rows:
        try:
            rules = preset_lib.normalize_rules(r.get("rules") or {})
        except preset_lib.PresetError:
            continue
        customs.append({"id": r["id"], "name": r["name"], "builtin": False, **rules})
    return {"presets": _builtin_list() + customs,
            "default": default_preset()["id"]}


def save_preset(user: dict, store, payload: dict) -> dict:
    require_preset(store)
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="预设名称不能为空")
    if len(name) > 80:
        raise HTTPException(status_code=400, detail="预设名称超过 80 字")
    raw_rules = payload.get("rules")
    if raw_rules is None:
        raw_rules = {k: payload.get(k) for k in preset_lib.RULES_FIELDS if k in payload}
    try:
        rules = preset_lib.normalize_rules(raw_rules or {})
    except preset_lib.PresetError as exc:
        raise HTTPException(status_code=400, detail=f"预设规则非法：{exc}") from exc

    uid = int(user["id"])
    existing = ep_db.find_preset(uid, store.project_id, name)
    if existing:
        ep_db.update_preset(existing["id"], uid, name, rules)
        ep_id = existing["id"]
    else:
        ep_id = ep_db.create_preset(uid, store.project_id, name, rules)
    return {"id": ep_id, "name": name, "builtin": False, **rules}


def resolve_preset(preset_id: str, user: dict, store) -> dict:
    """优先级：项目自定义 > 内置指定 > 内置默认。"""
    pid = str(preset_id or "").strip()
    if pid:
        row = ep_db.get_preset(pid, int(user["id"]))
        if row and (row.get("project_id") or "") in ("", store.project_id):
            try:
                rules = preset_lib.normalize_rules(row.get("rules") or {})
            except preset_lib.PresetError as exc:
                raise HTTPException(status_code=400, detail=f"预设规则非法：{exc}") from exc
            return {"id": row["id"], "name": row["name"], "builtin": False, **rules}
        for p in _builtin_list():
            if p["id"] == pid:
                return p
    return default_preset()


# ---------------- 打包导出（FR-3） ----------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _book_version(store, chapters) -> str:
    """只读快照版本：章节号 + 正文的短哈希（用于标注「基于版本 X」）。"""
    h = hashlib.sha1()
    for ch in chapters:
        h.update(str(int(getattr(ch, "no", 0))).encode())
        h.update(str(getattr(ch, "content", "") or "").encode("utf-8"))
    return h.hexdigest()[:12]


def _cover_path(store):
    from novel_gen.store.project import _safe_name
    from novel_gen.utils.paths import get_output_dir
    name = f"{_safe_name(store.load_config().effective_title())}.png"
    for p in (get_output_dir() / name, store.dir / name):
        if p.exists():
            return p
    return None


def _append_export_record(store, record: dict) -> None:
    path = store.dir / "exports.json"
    existing = store._read_json(path, [])
    history = existing if isinstance(existing, list) else []
    history.append(record)
    store._write_json(path, history[-_EXPORTS_KEEP:])


def export_bundle(user: dict, store, payload: dict) -> dict:
    """生成发布包并写入导出记录；返回 {filename, data, record}。"""
    require_preset(store)
    chapters = store.list_chapters()
    if not chapters:
        raise HTTPException(status_code=400, detail="还没有已保存的章节正文，无法生成发布包")

    formats = payload.get("formats")
    if isinstance(formats, str):
        formats = [formats]
    if not isinstance(formats, list) or not formats:
        formats = list(bundle_lib.SUPPORTED_FORMATS)
    norm_formats = []
    for f in formats:
        f = str(f or "").lower()
        if f in bundle_lib.SUPPORTED_FORMATS and f not in norm_formats:
            norm_formats.append(f)
    if not norm_formats:
        raise HTTPException(status_code=400, detail="未选择有效的导出格式")

    preset = resolve_preset(payload.get("preset_id"), user, store)
    ignored = payload.get("ignored") if isinstance(payload.get("ignored"), list) else []
    check = run_check(store, ignored)

    cfg = store.load_config()
    outline = store.load_outline()
    intro = (outline.intro if outline and outline.intro else "") or cfg.premise
    book_version = _book_version(store, chapters)
    # R43：可选来源清单（source_registry 关闭时忽略该参数，保持既有导出行为）
    sources_md = ""
    if payload.get("include_sources"):
        try:
            from . import privacy_service
            if privacy_service.source_enabled(store):
                sources_md = privacy_service.sources_markdown(store)
        except Exception:
            logger.exception("来源清单生成失败（导出继续，不附清单）: project=%s",
                             store.project_id)
    try:
        built = bundle_lib.build_bundle(
            store, preset, norm_formats,
            cover_path=_cover_path(store), intro=intro, genre=cfg.genre,
            version=book_version, sources_markdown=sources_md,
        )
    except bundle_lib.PackError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # 打包失败明确报错，禁止返回残缺包
        logger.exception("发布包打包失败: project=%s", store.project_id)
        raise HTTPException(status_code=500, detail="打包失败，请重试") from exc

    record = {
        "at": _now_iso(),
        "formats": norm_formats,
        "preset": preset["name"],
        "preset_id": preset["id"],
        "book_version": book_version,
        "check_summary": {
            "total": check["all_count"],
            "by_type": check["by_type"],
            "ignored": [
                {"chapter_no": int(i.get("chapter_no") or 0),
                 "type": str(i.get("type") or ""),
                 "reason": str(i.get("reason") or "")[:200]}
                for i in ignored if isinstance(i, dict)
            ],
            "remaining": len(check["issues"]),
        },
        "missing_cover": built.get("missing_cover", False),
        "entries": len(built["entries"]),
        "sources": bool(sources_md),
    }
    _append_export_record(store, record)
    return {"filename": built["filename"], "data": built["data"], "record": record}


# ---------------- 阅读数据回填与复盘（FR-4） ----------------

_HEADER_ALIASES = {
    "ch": ("章号", "章节", "章", "chapter", "ch", "no", "序号"),
    "reads": ("阅读量", "阅读", "reads", "read", "点击量", "点击"),
    "retention": ("留存率", "留存", "retention", "留存比例"),
    "comments": ("评论数", "评论", "comments", "comment"),
}


def _decode_csv(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail="CSV 编码不支持：仅接受 UTF-8 或 GBK")


def _map_header(header: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(header):
        key = str(cell or "").strip().lower()
        if not key:
            continue
        for field, aliases in _HEADER_ALIASES.items():
            if field in mapping:
                continue
            if any(alias.lower() == key or alias.lower() in key for alias in aliases):
                mapping[field] = idx
                break
    return mapping


def _to_int(value, default: int = 0) -> int:
    try:
        return int(float(str(value).strip().replace(",", "")))
    except (TypeError, ValueError):
        return default


def _to_ratio(value):
    """留存率归一：'85%'→0.85，'0.85'→0.85，非法→None。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    pct = raw.endswith("%")
    try:
        n = float(raw.rstrip("%").strip())
    except ValueError:
        return None
    if pct or n > 1:
        n /= 100.0
    if n < 0 or n > 1:
        return None
    return round(n, 4)


def _normalize_rows(records: list[dict]) -> list[dict]:
    """按章号去重（后者覆盖）并升序。"""
    by_ch: dict[int, dict] = {}
    for r in records:
        by_ch[int(r["ch"])] = r
    return [by_ch[k] for k in sorted(by_ch)]


def import_reading_stats(user: dict, store, *, filename: str = "", raw: bytes | None = None,
                         manual_rows: list[dict] | None = None) -> dict:
    """CSV 导入或手动录入阅读数据；校验后原子写 reading_stats.json。"""
    require_review(store)
    skipped: list[dict] = []
    records: list[dict] = []

    if raw is not None:
        if not str(filename or "").lower().endswith(".csv"):
            raise HTTPException(status_code=400, detail="仅支持 .csv 文件")
        if len(raw) > _MAX_CSV_BYTES:
            raise HTTPException(status_code=413, detail="CSV 超过 2 MB 上限")
        text = _decode_csv(raw)
        reader = list(csv.reader(io.StringIO(text)))
        reader = [r for r in reader if any(str(c).strip() for c in r)]
        if not reader:
            raise HTTPException(status_code=400, detail="CSV 为空")
        header = reader[0]
        mapping = _map_header(header)
        has_header = "ch" in mapping
        data_rows = reader[1:] if has_header else reader
        if len(data_rows) > _MAX_CSV_ROWS:
            raise HTTPException(status_code=413, detail=f"CSV 数据行超过 {_MAX_CSV_ROWS} 行上限")
        for i, row in enumerate(data_rows, start=2 if has_header else 1):
            if not row:
                continue
            if has_header:
                ch_raw = row[mapping["ch"]] if mapping["ch"] < len(row) else ""
                reads_raw = row[mapping["reads"]] if mapping.get("reads", 99) < len(row) else 0
                ret_raw = row[mapping["retention"]] if mapping.get("retention", 99) < len(row) else ""
                cmt_raw = row[mapping["comments"]] if mapping.get("comments", 99) < len(row) else 0
            else:
                ch_raw = row[0] if len(row) > 0 else ""
                reads_raw = row[1] if len(row) > 1 else 0
                ret_raw = row[2] if len(row) > 2 else ""
                cmt_raw = row[3] if len(row) > 3 else 0
            try:
                ch = int(str(ch_raw).strip())
                if ch <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                skipped.append({"line": i, "reason": f"章号非法：{ch_raw!r}"})
                continue
            records.append({"ch": ch, "reads": max(0, _to_int(reads_raw)),
                            "retention": _to_ratio(ret_raw),
                            "comments": max(0, _to_int(cmt_raw))})
    elif manual_rows:
        for i, row in enumerate(manual_rows, start=1):
            try:
                ch = int(row.get("ch") or row.get("chapter_no") or 0)
                if ch <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                skipped.append({"line": i, "reason": "章号非法"})
                continue
            records.append({"ch": ch, "reads": max(0, _to_int(row.get("reads"))),
                            "retention": _to_ratio(row.get("retention")),
                            "comments": max(0, _to_int(row.get("comments")))})
    else:
        raise HTTPException(status_code=400, detail="缺少 CSV 文件或手动录入数据")

    rows = _normalize_rows(records)
    data = {"imported_at": _now_iso(), "source": filename or "manual", "rows": rows}
    store._write_json(store.dir / "reading_stats.json", data)
    return {"imported": len(rows), "skipped_count": len(skipped),
            "skipped": skipped[:20], "rows": rows}


def get_reading_stats(store) -> dict:
    """复盘曲线数据：定位到章；无数据给引导，样本 < 3 章不出曲线只出表。"""
    require_review(store)
    data = store._read_json(store.dir / "reading_stats.json", {})
    rows = data.get("rows") if isinstance(data, dict) else []
    rows = rows if isinstance(rows, list) else []
    if not rows:
        return {"has_data": False, "rows": [], "churn": [], "curve_ready": False,
                "guidance": "导入平台后台数据（章号、阅读量、留存率、评论数）后即可查看章节表现曲线。"}

    title_map = {int(getattr(c, "no", 0)): str(getattr(c, "title", "") or "")
                 for c in store.list_chapters()}
    out_rows = []
    for r in rows:
        try:
            ch = int(r.get("ch") or 0)
        except (TypeError, ValueError):
            continue
        out_rows.append({**r, "ch": ch, "title": title_map.get(ch, "")})

    churn: list[dict] = []
    for prev, cur in zip(out_rows, out_rows[1:]):
        pr, cr = prev.get("retention"), cur.get("retention")
        if pr is None or cr is None:
            continue
        churn.append({"from_ch": prev["ch"], "to_ch": cur["ch"],
                      "to_title": cur.get("title", ""),
                      "drop": round(float(pr) - float(cr), 4)})
    churn.sort(key=lambda x: x["drop"], reverse=True)
    return {"has_data": True, "rows": out_rows, "curve_ready": len(out_rows) >= 3,
            "churn": churn[:5], "imported_at": data.get("imported_at", ""),
            "guidance": "" if len(out_rows) >= 3 else "样本不足 3 章，先显示数据表，暂不出曲线。"}
