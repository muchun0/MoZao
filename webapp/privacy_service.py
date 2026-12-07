# -*- coding: utf-8 -*-
"""R43 隐私脱敏与来源合规：业务服务。

分层：`routers/privacy.py`（鉴权 + HTTP）→ 本模块 → `novel_gen/llm/redact.py`。
核心约束：
- 项目隐私配置 ``projects/{id}/privacy.json`` 是唯一权威源，原子写；
- 档位切换写项目审计（``ledger_audit.jsonl``，不含正文）；
- 预览只做本地脱敏，原文不进日志/落盘；
- 素材来源字段随 R37 ``materials/{mid}.json``，不新开状态文件。
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from novel_gen.llm.redact import RedactPolicy, RedactionSession, normalize_level
from novel_gen.pipeline import archive_index

from .logger import get_logger

logger = get_logger("privacy_service")

__all__ = [
    "REDACT_LEVELS", "SOURCE_TYPES", "privacy_enabled", "source_enabled",
    "require_privacy", "require_redaction", "require_source",
    "load_privacy", "save_privacy", "apply_to_llm_config",
    "redact_preview", "privacy_terms", "collect_sources", "sources_markdown",
]

REDACT_LEVELS: tuple[str, ...] = ("off", "contact", "full")

#: 来源类型（必填，前端一键「原创」降低填写负担）
SOURCE_TYPES: dict[str, str] = {
    "original": "原创",
    "public": "公开资料",
    "licensed": "授权",
    "teardown": "拆书参考",
}

_TERMS_FILE = Path(__file__).resolve().parent / "content" / "terms" / "privacy-notice.md"
_TERM_LIMIT = 200
_TERM_MAX_LEN = 64
_WRITE_LOCK = threading.Lock()
_VERSION_RE = re.compile(r"版本[：:]\s*([^\s（(]+)")


# ---------------- 开关 ----------------

def _cfg(store):
    return store.load_config()


def privacy_enabled(store) -> bool:
    try:
        return bool(getattr(_cfg(store), "prompt_redaction", False))
    except Exception:
        logger.exception("读取 prompt_redaction 开关失败（按关闭处理）")
        return False


def source_enabled(store) -> bool:
    try:
        return bool(getattr(_cfg(store), "source_registry", False))
    except Exception:
        logger.exception("读取 source_registry 开关失败（按关闭处理）")
        return False


def require_privacy(store) -> None:
    """条款/声明入口：两个开关任一开启即可访问。"""
    if not (privacy_enabled(store) or source_enabled(store)):
        raise HTTPException(status_code=404, detail="隐私与来源能力未开启")


def require_redaction(store) -> None:
    if not privacy_enabled(store):
        raise HTTPException(status_code=404, detail="提示词脱敏未开启")


def require_source(store) -> None:
    if not source_enabled(store):
        raise HTTPException(status_code=404, detail="素材来源登记未开启")


# ---------------- 项目隐私配置 ----------------

def privacy_path(store) -> Path:
    return Path(store.dir) / "privacy.json"


def _clean_terms(values) -> list[str]:
    out: list[str] = []
    for item in values or []:
        text = str(item or "").strip()
        if not text or len(text) > _TERM_MAX_LEN or text in out:
            continue
        out.append(text)
        if len(out) >= _TERM_LIMIT:
            break
    return out


def load_privacy(store, enabled: bool | None = None) -> dict:
    """读取项目隐私配置；文件缺失时按开关给安全默认值（不写盘）。

    ``enabled`` 可传入调用方已应用全局覆盖后的开关值；缺省读项目 config。
    """
    if enabled is None:
        enabled = privacy_enabled(store)
    default_level = "contact" if enabled else "off"
    data = store._read_json(privacy_path(store), {})
    if not isinstance(data, dict):
        data = {}
    level = normalize_level(data.get("redact_level", default_level))
    return {
        "redact_level": level,
        "name_whitelist": _clean_terms(data.get("name_whitelist")),
        "custom_terms": _clean_terms(data.get("custom_terms")),
        "updated_at": str(data.get("updated_at") or ""),
        "enabled": bool(enabled),
    }


def save_privacy(store, user: dict, payload: dict) -> dict:
    """保存档位与词表：参数校验 → 原子写 → 审计（只记档位，不含正文）。"""
    require_redaction(store)
    payload = payload or {}
    level = normalize_level(payload.get("redact_level", "off"))
    data = {
        "redact_level": level,
        "name_whitelist": _clean_terms(payload.get("name_whitelist")),
        "custom_terms": _clean_terms(payload.get("custom_terms")),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with _WRITE_LOCK:
        store._write_json(privacy_path(store), data)
    _audit(store, user, level)
    logger.info("项目隐私档位更新: project=%s uid=%s level=%s",
                store.project_id, (user or {}).get("id"), level)
    return {**data, "enabled": True}


def _audit(store, user: dict, level: str) -> None:
    """档位变更留痕（复用项目审计 JSONL；严禁写入正文/词表原文）。"""
    try:
        from novel_gen.pipeline.handover import append_audit
        append_audit(store, {
            "kind": "privacy_update",
            "uid": int((user or {}).get("id") or 0),
            "redact_level": level,
            "source": "privacy_api",
        })
    except Exception:
        logger.exception("隐私档位审计写入失败（不阻断保存）: project=%s", store.project_id)


def apply_to_llm_config(store, cfg) -> None:
    """把项目隐私配置注入 LLMConfig 运行期字段（开关关闭时清零）。

    使用 ``cfg.prompt_redaction``（已含后台全局覆盖）而非重新读项目 config，
    避免管理员全局开启后生成链路仍按关闭处理。
    """
    if not bool(getattr(cfg, "prompt_redaction", False)):
        cfg.llm.redact_level = ""
        cfg.llm.redact_whitelist = []
        cfg.llm.redact_terms = []
        return
    privacy = load_privacy(store, enabled=True)
    cfg.llm.redact_level = privacy["redact_level"]
    cfg.llm.redact_whitelist = list(privacy["name_whitelist"])
    cfg.llm.redact_terms = list(privacy["custom_terms"])


# ---------------- 本地预览 ----------------

def redact_preview(store, text: str, level: str = "", whitelist=None,
                   terms=None) -> dict:
    """本地预览：不存在任何落盘/日志；返回脱敏文本、回填文本与命中项。"""
    require_redaction(store)
    if len(str(text or "")) > 20000:
        raise HTTPException(status_code=413, detail="预览文本过长（≤20000 字）")
    saved = load_privacy(store)
    policy = RedactPolicy.build(
        level or saved["redact_level"],
        saved["name_whitelist"] if whitelist is None else whitelist,
        saved["custom_terms"] if terms is None else terms,
    )
    session = RedactionSession(policy)
    redacted = session.finalize(session.redact(text))
    return {
        "redacted": redacted,
        "restored": session.restore(redacted),
        "hits": session.hits,
        "level": policy.level,
        "local_only": True,
    }


# ---------------- 数据用途声明 ----------------

def privacy_terms() -> dict:
    """读取声明文案（带版本号）；缺失时明确 500，不返回空文案。"""
    try:
        content = _TERMS_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        logger.exception("隐私声明文案缺失: path=%s", _TERMS_FILE)
        raise HTTPException(status_code=500, detail="隐私声明文案缺失") from exc
    match = _VERSION_RE.search(content)
    return {"version": match.group(1) if match else "", "content": content}


# ---------------- 来源清单 ----------------

def _material_rows(store) -> list[dict]:
    mdir = archive_index.materials_dir(store)
    if not mdir.exists():
        return []
    rows: list[dict] = []
    for path in sorted(mdir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("素材文件解析失败（来源清单跳过）: %s", path.name)
            continue
        if not isinstance(data, dict):
            continue
        source_type = str(data.get("source_type") or "").strip()
        rows.append({
            "mid": str(data.get("mid") or path.stem),
            "title": str(data.get("title") or ""),
            "source_type": source_type if source_type in SOURCE_TYPES else "",
            "source_type_label": SOURCE_TYPES.get(source_type, ""),
            "source_note": str(data.get("source_note") or ""),
            "source_url": str(data.get("source_url") or ""),
            "license_note": str(data.get("license_note") or ""),
            "missing": source_type not in SOURCE_TYPES,
        })
    return rows


def collect_sources(store) -> dict:
    """FR-3/4：来源清单汇总（未填来源的素材单列，便于前端标红/筛选）。"""
    require_source(store)
    rows = _material_rows(store)
    missing = [r for r in rows if r["missing"]]
    return {"items": rows, "total": len(rows), "missing": len(missing),
            "source_types": SOURCE_TYPES}


def sources_markdown(store) -> str:
    """导出用来源清单（只列公开资料/授权/拆书参考；原创与未填不虚构出处）。"""
    rows = [r for r in _material_rows(store)
            if r["source_type"] in ("public", "licensed", "teardown")]
    lines = ["# 来源清单", "",
             f"> 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
             "> 仅列出登记为公开资料 / 授权 / 拆书参考的素材；未登记来源的素材不在此列。", ""]
    if not rows:
        lines.append("本次导出未使用需标注出处的公开资料。")
        return "\n".join(lines) + "\n"
    for i, row in enumerate(rows, 1):
        lines.append(f"{i}. **{row['title'] or row['mid']}**")
        lines.append(f"   - 类型：{row['source_type_label']}")
        if row["source_note"]:
            lines.append(f"   - 说明：{row['source_note']}")
        if row["source_url"]:
            lines.append(f"   - 链接：{row['source_url']}")
        if row["license_note"]:
            lines.append(f"   - 授权：{row['license_note']}")
    return "\n".join(lines) + "\n"
