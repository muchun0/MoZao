# -*- coding: utf-8 -*-
"""R42 发布包：多格式 + 封面 + 简介草稿的 zip 打包（服务侧组装，不改 provider 输出）。

设计约束（TECH-R42 v0.3）：
- 四格式仍由既有门面产出（TXT/Markdown 走 `build_plain_export`，EPUB/DOCX 走 `book_formats`），
  本模块只在打包层加预设成稿副本，保证四格式逐字节回归可验证；
- zip 条目名由服务端模板生成（书名/预设/日期），不使用用户输入直接拼路径；
- 重名加序号；缺封面跳过并在结果中标注；
- 读取/解包复用 R41 `novel_gen.assets.pack` 的安全实现，不另写一套。
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterable

from ..assets.pack import PackError, safe_read_members
from ..store.project import _display_name
from .book_formats import build_plain_export, export_docx, export_epub
from .presets import apply_preset

__all__ = [
    "SUPPORTED_FORMATS", "MAX_CHAPTERS_SYNC", "BOOK_MEMBER_RE",
    "build_bundle", "read_bundle", "bundle_entry_names",
]

SUPPORTED_FORMATS: tuple[str, ...] = ("txt", "epub", "docx", "md")

#: 同步打包章数上限；超过时调用方应转后台（本期显式报错，不返回残缺包）
MAX_CHAPTERS_SYNC = 500

#: 发布包条目白名单：`<文件夹>/<文件>` 两段相对路径（中文允许，禁穿越/反斜杠）
BOOK_MEMBER_RE = re.compile(r"^[^/\\]{1,120}/[^/\\]{1,200}$")
_ALLOWED_SUFFIXES = {".txt", ".md", ".epub", ".docx", ".png", ".json"}


def _safe_part(value: str) -> str:
    """文件名片段清洗：去掉路径分隔与控制字符，空则回退。"""
    cleaned = _display_name(str(value or ""))
    cleaned = cleaned.replace("/", "_").replace("\\", "_").strip()
    return cleaned or "novel"


def _unique(used: set[str], name: str) -> str:
    """重名加序号：`a.txt` → `a(2).txt`。"""
    if name not in used:
        used.add(name)
        return name
    p = Path(name)
    stem, suffix = p.stem, p.suffix
    i = 2
    while f"{stem}({i}){suffix}" in used:
        i += 1
    final = f"{stem}({i}){suffix}"
    used.add(final)
    return final


def _validate_entry(name: str) -> None:
    """条目标名校验（与读取侧共用同一白名单口径）。"""
    if not BOOK_MEMBER_RE.match(name):
        raise PackError(f"非法发布包条目：{name!r}")
    if Path(name).suffix.lower() not in _ALLOWED_SUFFIXES:
        raise PackError(f"发布包条目扩展名不允许：{name!r}")


def bundle_entry_names(title: str, preset_name: str, date: str | None = None) -> tuple[str, str]:
    """返回 (顶层文件夹名, zip 文件名)，供接口 Content-Disposition 复用。"""
    day = date or datetime.now().strftime("%Y%m%d")
    folder = f"{_safe_part(title)}-{_safe_part(preset_name)}-{day}"
    return folder, f"{folder}.zip"


def _intro_draft(title: str, intro: str, genre: str) -> str:
    """简介草稿：优先用大纲简介，缺省时给可直接改写的模板。"""
    body = (intro or "").strip()
    if not body:
        body = f"《{title}》是一部{genre or '网络'}题材作品。请在此补充一句话卖点、主角目标与核心冲突。"
    return f"《{title}》\n\n{body}\n"


def build_bundle(store, preset: dict, formats: Iterable[str], *,
                 cover_path: str | Path | None = None,
                 intro: str = "", genre: str = "",
                 version: str = "", date: str | None = None,
                 sources_markdown: str = "") -> dict:
    """构建发布包 zip 字节流（全量在内存完成，成功才返回，失败不落半成品）。

    返回 ``{"filename", "folder", "data", "entries", "missing_cover"}``。
    ``sources_markdown`` 非空时追加「来源清单.md」（R43 扩展点，不改变既有条目结构）。
    """
    cfg = store.load_config()
    title = cfg.effective_title()
    chapters = store.list_chapters()
    if not chapters:
        raise PackError("还没有已保存的章节正文，无法生成发布包")
    if len(chapters) > MAX_CHAPTERS_SYNC:
        raise PackError(f"章节数超过 {MAX_CHAPTERS_SYNC}，请分批导出")

    folder, zip_name = bundle_entry_names(title, preset.get("name", ""), date)
    used: set[str] = set()
    entries: list[str] = []
    buf = io.BytesIO()

    def _add(zf: zipfile.ZipFile, name: str, data: bytes) -> None:
        _validate_entry(name)
        final = _unique(used, name)
        zf.writestr(final, data)
        entries.append(final)

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for fmt in formats:
            f = str(fmt or "").lower()
            if f not in SUPPORTED_FORMATS:
                continue
            if f in ("txt", "md"):
                payload = build_plain_export(store, cfg, f).encode("utf-8")
            elif f == "epub":
                payload = Path(export_epub(store)).read_bytes()
            else:  # docx
                payload = Path(export_docx(store)).read_bytes()
            _add(zf, f"{folder}/{_safe_part(title)}.{f}", payload)

        # 预设成稿副本：版式随预设变化，内容与正文一致（不改项目正文）
        formatted = apply_preset(chapters, preset, title=title, intro=intro)
        _add(zf, f"{folder}/成稿-{_safe_part(preset.get('name', ''))}.txt",
             formatted.encode("utf-8"))

        # 简介草稿
        _add(zf, f"{folder}/简介.txt",
             _intro_draft(title, intro, genre).encode("utf-8"))

        # 封面（缺封面跳过并在结果标注，不影响打包）
        cover = Path(cover_path) if cover_path else None
        missing_cover = not (cover and cover.exists())
        if not missing_cover:
            _add(zf, f"{folder}/封面{cover.suffix or '.png'}", cover.read_bytes())

        # 导出记录（可追溯：版本/预设/时间）
        meta = (
            '{\n'
            f'  "title": {_json_str(title)},\n'
            f'  "preset": {_json_str(preset.get("name", ""))},\n'
            f'  "book_version": {_json_str(version)},\n'
            f'  "formats": {_json_arr(formats)},\n'
            f'  "chapters": {len(chapters)}\n'
            '}'
        )
        _add(zf, f"{folder}/export_meta.json", meta.encode("utf-8"))

        # R43：可选来源清单（服务端生成，文件名固定，不含用户输入）
        if (sources_markdown or "").strip():
            _add(zf, f"{folder}/来源清单.md", sources_markdown.encode("utf-8"))

    data = buf.getvalue()
    # 自检：用 R41 安全读取器再走一遍（读取失败即报错，不返回残缺包）
    read_bundle(data)
    return {"filename": zip_name, "folder": folder, "data": data,
            "entries": entries, "missing_cover": missing_cover}


def read_bundle(data: bytes) -> dict[str, bytes]:
    """安全读取发布包（复用 R41 safe_read_members + 本包条目白名单）。"""
    members = safe_read_members(data, BOOK_MEMBER_RE)
    for name in members:
        if Path(name).suffix.lower() not in _ALLOWED_SUFFIXES:
            raise PackError(f"发布包含非法扩展名：{name!r}")
    return members


def _json_str(value) -> str:
    import json
    return json.dumps(str(value or ""), ensure_ascii=False)


def _json_arr(values) -> str:
    import json
    return json.dumps([str(v) for v in values], ensure_ascii=False)
