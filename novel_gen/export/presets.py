# -*- coding: utf-8 -*-
"""R42 平台版式预设：加载、校验与应用（纯函数，无 Web 依赖）。

设计约束（REQ-R42 / TECH-R42 v0.3）：
- 内置预设随代码发布，落 `export_presets.json`；新增平台只加配置，不写死代码；
- 项目自定义预设由 webapp 侧落 MySQL（`export_presets` 表），本模块只接收已解码 rules；
- 预设只作用于「打包内的成稿副本」，不修改项目正文，也不改 `book_formats` 的输出，
  以保证四格式逐字节回归可验证。

rules 字段（TECH-R42 §2.2）：chapter_title_pattern / volume_page / author_note / indent / blank_line。
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

__all__ = [
    "RULES_FIELDS", "DEFAULT_PATTERN", "PresetError",
    "list_builtin", "default_preset_id", "get_builtin",
    "normalize_rules", "apply_preset",
]

#: rules 允许的字段（其余字段一律忽略，避免外部注入未知结构）
RULES_FIELDS: tuple[str, ...] = (
    "chapter_title_pattern", "volume_page", "author_note", "indent", "blank_line",
)

DEFAULT_PATTERN = "第{no}章 {title}"

_PRESET_FILE = Path(__file__).with_name("export_presets.json")
_PLACEHOLDER_RE = re.compile(r"\{(no|title)\}")


class PresetError(ValueError):
    """预设非法（字段类型/取值越界）；调用方转 400。"""


@lru_cache(maxsize=1)
def _load_file() -> dict:
    """读取内置预设文件（只读一次；文件缺失/损坏时回退空，调用方用默认值兜底）。"""
    try:
        data = json.loads(_PRESET_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"default": "fanqie", "presets": []}
    presets = data.get("presets")
    if not isinstance(presets, list):
        presets = []
    return {"default": str(data.get("default") or "fanqie"), "presets": presets}


def _clean_preset(raw: dict) -> dict:
    """把内置/自定义预设归一为稳定结构（含 id/name/builtin）。"""
    rules = normalize_rules(raw)
    return {
        "id": str(raw.get("id") or "").strip(),
        "name": str(raw.get("name") or raw.get("id") or "").strip() or "未命名预设",
        "builtin": bool(raw.get("builtin", False)),
        **rules,
    }


def list_builtin() -> list[dict]:
    """返回内置预设列表（规范结构）。"""
    return [_clean_preset(p) for p in _load_file()["presets"] if isinstance(p, dict)]


def default_preset_id() -> str:
    """默认预设 id（文件未声明或声明无效时回退第一个内置预设）。"""
    pid = str(_load_file().get("default") or "").strip()
    ids = {p["id"] for p in list_builtin()}
    if pid in ids:
        return pid
    return next(iter(ids), "default")


def get_builtin(preset_id: str) -> dict | None:
    for p in list_builtin():
        if p["id"] == preset_id:
            return p
    return None


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _as_int(value, field: str, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise PresetError(f"{field} 必须是整数：{value!r}") from exc
    if n < lo or n > hi:
        raise PresetError(f"{field} 超出范围 [{lo}, {hi}]：{n}")
    return n


def normalize_rules(raw: dict) -> dict:
    """校验并归一 rules（只保留白名单字段，非法直接抛 PresetError）。"""
    if not isinstance(raw, dict):
        raise PresetError("预设内容必须是对象")
    pattern = str(raw.get("chapter_title_pattern") or DEFAULT_PATTERN).strip()
    if not pattern:
        pattern = DEFAULT_PATTERN
    if not _PLACEHOLDER_RE.search(pattern):
        # 无占位符等于所有章同名，判为非法
        raise PresetError("chapter_title_pattern 必须包含 {no} 或 {title}")
    return {
        "chapter_title_pattern": pattern[:200],
        "volume_page": _as_bool(raw.get("volume_page", False)),
        "author_note": _as_bool(raw.get("author_note", False)),
        "indent": _as_int(raw.get("indent", 2), "indent", 0, 8),
        "blank_line": _as_int(raw.get("blank_line", 1), "blank_line", 0, 4),
    }


def _chapter_heading(pattern: str, ch) -> str:
    """按预设规则生成章节标题（只替换 {no}/{title}，不解析其它花括号）。"""
    title = str(getattr(ch, "title", "") or "").strip()
    return (pattern.replace("{no}", str(getattr(ch, "no", "")))
            .replace("{title}", title)).strip()


def apply_preset(chapters, preset: dict, *, title: str, intro: str = "",
                 author_note_text: str = "感谢阅读，欢迎留言讨论。") -> str:
    """把预设版式应用到「成稿副本」文本（不改动原章节对象）。

    - chapter_title_pattern：重写文内章节标题；
    - volume_page：在正文前插入一页「第一卷」分卷页；
    - author_note：每章末尾追加「作者有话说」区块；
    - indent / blank_line：段落缩进全角空格数、段间空行数。
    """
    rules = normalize_rules(preset)
    pattern = rules["chapter_title_pattern"]
    indent = "　" * int(rules["indent"])
    gap = "\n" * (int(rules["blank_line"]) + 1)

    lines: list[str] = [f"《{title}》", ""]
    if intro:
        lines += [intro.strip(), ""]
    if rules["volume_page"]:
        # 无卷元数据时按单卷处理：首章前插入分卷页
        lines += ["第一卷", ""]

    for ch in chapters:
        lines += [_chapter_heading(pattern, ch), ""]
        for para in str(getattr(ch, "content", "") or "").splitlines():
            text = para.strip()
            if text:
                lines.append(indent + text)
                lines.append("")
        if rules["author_note"]:
            lines += ["【作者有话说】", author_note_text, ""]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
