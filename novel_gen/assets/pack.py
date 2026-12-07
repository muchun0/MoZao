# -*- coding: utf-8 -*-
"""R41 创作资产包：`.mzpack` 序列化与 zip 安全解包（单一实现）。

设计约束（REQ-R41 第七章 / TECH-R41 第六章）：
- 包格式稳定：zip 内含 `manifest.json` + `asset.json` + 可选 `refs/*`；
  `schema_version` 不符直接拒绝，不猜测迁移；
- 安全边界：单包 ≤ 20 MB、条目 ≤ 500、单条目 ≤ 5 MB、解压总量 ≤ 100 MB、
  压缩比 ≤ 100:1；拒绝路径穿越、符号链接、可执行扩展名与加密条目；
- 校验与序列化同源：导出走 `build_pack_bytes`，导入走 `read_pack_bytes`，
  两侧共用同一套字段/体积校验，避免"导出能出、导入不认"。

本模块保持零 webapp 依赖，供 R42 打包复用安全解包函数。
"""
from __future__ import annotations

import io
import json
import os
import re
import stat
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

__all__ = [
    "SCHEMA_VERSION", "ASSET_TYPES", "TYPE_LABELS", "PackError",
    "safe_read_members", "safe_extract_to",
    "make_manifest", "validate_asset", "build_pack_bytes", "read_pack_bytes",
    "item_count", "now_iso",
]

#: 当前包格式版本；跨大版本不做隐式迁移（REQ-R41 第八章）
SCHEMA_VERSION = 1

#: 首期四类资产（顺序即前端展示顺序）
ASSET_TYPES: tuple[str, ...] = ("style", "world", "foreshadow", "terms")

TYPE_LABELS: dict[str, str] = {
    "style": "风格资产",
    "world": "设定模板",
    "foreshadow": "伏笔模板",
    "terms": "术语表",
}

# ---- 导入安全边界（REQ-R41 §七.3 / TECH-R41 §六）----
MAX_PACK_BYTES = 20 * 1024 * 1024        # 单包上限 20 MB
MAX_ENTRIES = 500                         # 条目数上限
MAX_ENTRY_BYTES = 5 * 1024 * 1024        # 单条目解压上限 5 MB
MAX_TOTAL_BYTES = 100 * 1024 * 1024      # 解压总量上限 100 MB
MAX_COMPRESS_RATIO = 100                  # 压缩比上限 100:1

_MEMBER_RE = re.compile(r"^(?:manifest\.json|asset\.json|refs/[A-Za-z0-9][A-Za-z0-9._-]{0,120})$")
_BAD_REF_SUFFIXES = {
    ".exe", ".bat", ".cmd", ".com", ".scr", ".msi", ".dll", ".so", ".dylib",
    ".ps1", ".vbs", ".js", ".jar", ".sh",
}


class PackError(ValueError):
    """资产包非法（格式/版本/安全校验失败）；调用方转 400/413 并留痕。"""


def now_iso() -> str:
    """统一时间格式（本地时区带偏移，导出再导入逐字一致）。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _as_int(value, field: str) -> int:
    """把外部输入转 int；非法值统一抛 PackError（避免 500）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError) as exc:
        raise PackError(f"{field} 必须是整数：{value!r}") from exc


def _decode_json(raw: bytes, name: str) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackError(f"{name} 不是合法 UTF-8 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise PackError(f"{name} 顶层必须是对象")
    return data


def _safe_member_name(name: str, pattern: re.Pattern = _MEMBER_RE) -> str:
    """校验 zip 内条目名：白名单相对路径，拒绝穿越/绝对路径/反斜杠。

    `pattern` 允许调用方传入自己的条目白名单（如 R42 发布包的多格式文件），
    默认保持资产包白名单不变，避免影响既有 `.mzpack` 行为。
    """
    raw = str(name or "")
    if not raw or "\\" in raw or raw.startswith("/") or raw.startswith("~"):
        raise PackError(f"非法条目路径：{name!r}")
    if any(part in ("..", ".") for part in raw.split("/")):
        raise PackError(f"条目路径含越界段：{name!r}")
    if not pattern.match(raw):
        raise PackError(f"条目不在允许白名单内：{name!r}")
    if raw.startswith("refs/"):
        suffix = Path(raw).suffix.lower()
        if suffix in _BAD_REF_SUFFIXES:
            raise PackError(f"拒绝可执行附件：{name!r}")
    return raw


def _check_entry(info: zipfile.ZipInfo) -> None:
    """逐条校验体积、压缩比、符号链接与加密标记。"""
    if info.is_dir():
        raise PackError(f"包内不允许目录条目：{info.filename!r}")
    if info.flag_bits & 0x1:
        raise PackError(f"拒绝加密条目：{info.filename!r}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode and stat.S_ISLNK(mode):
        raise PackError(f"拒绝符号链接：{info.filename!r}")
    size = int(info.file_size or 0)
    comp = int(info.compress_size or 0)
    if size > MAX_ENTRY_BYTES:
        raise PackError(f"单条目超过 5 MB：{info.filename!r}")
    if size and comp <= 0:
        raise PackError(f"条目压缩数据异常：{info.filename!r}")
    if comp and size / comp > MAX_COMPRESS_RATIO:
        raise PackError(f"压缩比超过 {MAX_COMPRESS_RATIO}:1：{info.filename!r}")


def safe_read_members(data: bytes, pattern: re.Pattern | None = None) -> dict[str, bytes]:
    """安全读取 zip 全部条目（不落盘），返回 {相对路径: bytes}。

    R42 打包预览/解包核对可直接复用本函数；所有上限与路径校验在此统一执行。
    `pattern` 为空时沿用资产包白名单（`.mzpack`），调用方可传入自定义条目白名单。
    """
    allowed = pattern or _MEMBER_RE
    if not isinstance(data, (bytes, bytearray)):
        raise PackError("资产包必须是二进制 zip")
    if len(data) > MAX_PACK_BYTES:
        raise PackError(f"资产包超过 {MAX_PACK_BYTES // (1024 * 1024)} MB 上限")
    try:
        zf = zipfile.ZipFile(io.BytesIO(bytes(data)))
    except zipfile.BadZipFile as exc:
        raise PackError("不是合法的 zip 资产包") from exc
    members: dict[str, bytes] = {}
    total = 0
    with zf:
        infos = zf.infolist()
        if not infos:
            raise PackError("资产包为空")
        if len(infos) > MAX_ENTRIES:
            raise PackError(f"条目数超过 {MAX_ENTRIES} 上限")
        for info in infos:
            name = _safe_member_name(info.filename, allowed)
            if name in members:
                raise PackError(f"条目重复：{name!r}")
            _check_entry(info)
            total += int(info.file_size or 0)
            if total > MAX_TOTAL_BYTES:
                raise PackError(f"解压总量超过 {MAX_TOTAL_BYTES // (1024 * 1024)} MB 上限")
            members[name] = zf.read(info)
    return members


def safe_extract_to(data: bytes, dest_dir: str | Path,
                    pattern: re.Pattern | None = None) -> list[str]:
    """安全解包到目标目录（供 R42 复用），返回写出的相对路径列表。

    除 `safe_read_members` 的全部校验外，落盘前再校验 `realpath` 位于目标目录内，
    双重防护路径穿越；写入使用 `..mzpack-tmp` 临时文件 + `os.replace`。
    """
    members = safe_read_members(data, pattern)
    dest = Path(dest_dir).resolve()
    written: list[str] = []
    for name, raw in members.items():
        target = (dest / name).resolve()
        if not target.is_relative_to(dest):
            raise PackError(f"条目越出目标目录：{name!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".mzpack-tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, target)
        written.append(name)
    return written


def item_count(asset: dict) -> int:
    items = asset.get("items") if isinstance(asset, dict) else None
    return len(items) if isinstance(items, list) else 0


_KIND_WHITELIST = {"character", "faction", "location"}


def _validate_items(asset_type: str, items: list) -> None:
    """按类型校验条目字段（导入不信任外部内容，非法直接拒绝）。"""
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise PackError(f"第 {idx + 1} 条不是对象")
        if asset_type == "style":
            if idx > 0:
                raise PackError("风格资产只能含 1 个条目")
            if not str(raw.get("role_prompt") or "").strip() and not str(raw.get("reference_text") or "").strip():
                raise PackError("风格资产缺少 role_prompt/reference_text")
        elif asset_type == "world":
            if str(raw.get("kind") or "") not in _KIND_WHITELIST:
                raise PackError(f"第 {idx + 1} 条 kind 非法：{raw.get('kind')!r}")
            if not str(raw.get("name") or "").strip():
                raise PackError(f"第 {idx + 1} 条缺少 name")
        elif asset_type == "foreshadow":
            if not str(raw.get("name") or "").strip():
                raise PackError(f"第 {idx + 1} 条缺少 name")
        elif asset_type == "terms":
            if not str(raw.get("name") or "").strip():
                raise PackError(f"第 {idx + 1} 条缺少 name")
            aliases = raw.get("aliases")
            if aliases is not None and not isinstance(aliases, list):
                raise PackError(f"第 {idx + 1} 条 aliases 必须是数组")


def validate_asset(asset: dict) -> dict:
    """校验并归一化资产结构（导出与导入共用）。"""
    if not isinstance(asset, dict):
        raise PackError("资产内容必须是对象")
    asset_type = str(asset.get("asset_type") or "").strip()
    if asset_type not in ASSET_TYPES:
        raise PackError(f"不支持的资产类型：{asset_type or '(空)'}")
    name = str(asset.get("name") or "").strip()
    if not name:
        raise PackError("资产名称不能为空")
    if len(name) > 128:
        raise PackError("资产名称超过 128 字")
    schema_version = _as_int(asset.get("schema_version"), "schema_version")
    if schema_version != SCHEMA_VERSION:
        raise PackError(f"资产版本不符：期望 {SCHEMA_VERSION}，文件 {schema_version or '(空)'}")
    items = asset.get("items")
    if not isinstance(items, list):
        raise PackError("items 必须是数组")
    if len(items) > MAX_ENTRIES:
        raise PackError(f"条目数超过 {MAX_ENTRIES} 上限")
    _validate_items(asset_type, items)
    sources = asset.get("sources")
    if sources is not None and not isinstance(sources, list):
        raise PackError("sources 必须是数组")
    refs = asset.get("refs")
    if refs is not None:
        if not isinstance(refs, list):
            raise PackError("refs 必须是数组")
        for r in refs:
            if not str(r).startswith("refs/"):
                raise PackError(f"refs 必须是 refs/ 下的相对路径：{r!r}")
            _safe_member_name(str(r))
    out = dict(asset)
    out["asset_type"] = asset_type
    out["name"] = name
    out["schema_version"] = SCHEMA_VERSION
    out["items"] = items
    out["sources"] = list(sources or [])
    out["refs"] = [str(r) for r in (refs or [])]
    return out


def make_manifest(asset: dict) -> dict:
    """由资产生成包清单（导出与导入比对同源）。"""
    a = validate_asset(asset)
    return {
        "format": "mozao-asset-pack",
        "schema_version": SCHEMA_VERSION,
        "asset_type": a["asset_type"],
        "name": a["name"],
        "created_at": a.get("created_at") or now_iso(),
        "items_count": item_count(a),
        "sources": a["sources"],
        "refs": a["refs"],
    }


def build_pack_bytes(asset: dict, refs: Iterable[tuple[str, str]] | None = None) -> bytes:
    """构建 `.mzpack` 字节流（manifest + asset + refs），原子性由调用方保证。"""
    a = validate_asset(asset)
    ref_map: dict[str, str] = {}
    for name, text in refs or []:
        n = str(name)
        if not n.startswith("refs/"):
            n = "refs/" + Path(n).name
        _safe_member_name(n)
        if Path(n).suffix.lower() in _BAD_REF_SUFFIXES:
            raise PackError(f"拒绝可执行附件：{n!r}")
        ref_map[n] = str(text or "")
    # refs 声明与实际文件保持一致：未声明的附件不写，声明缺失的附件补空文件
    declared = [r for r in a["refs"] if r in ref_map] or sorted(ref_map)
    a = dict(a)
    a["refs"] = declared
    manifest = make_manifest(a)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("asset.json", json.dumps(a, ensure_ascii=False, indent=2))
        for name in declared:
            zf.writestr(name, ref_map.get(name, ""))
    return buf.getvalue()


def read_pack_bytes(data: bytes) -> dict:
    """安全解析 `.mzpack`，返回 {"manifest","asset","refs"}。

    校验顺序：zip 安全边界 → JSON 可解析 → schema_version → 类型/条目数一致。
    任一步失败抛 `PackError`，调用方不得写半截资产。
    """
    members = safe_read_members(data)
    if "manifest.json" not in members or "asset.json" not in members:
        raise PackError("资产包缺少 manifest.json 或 asset.json")
    manifest = _decode_json(members["manifest.json"], "manifest.json")
    asset = _decode_json(members["asset.json"], "asset.json")
    if str(manifest.get("format") or "") != "mozao-asset-pack":
        raise PackError("不是墨造资产包（manifest.format 不符）")
    file_version = _as_int(manifest.get("schema_version"), "schema_version")
    if file_version != SCHEMA_VERSION:
        raise PackError(f"包版本不兼容：期望 {SCHEMA_VERSION}，文件 {file_version or '(空)'}")
    if _as_int(asset.get("schema_version"), "schema_version") != file_version:
        raise PackError("manifest 与 asset 的 schema_version 不一致")
    a = validate_asset(asset)
    if str(manifest.get("asset_type") or "") != a["asset_type"]:
        raise PackError("manifest 与 asset 的资产类型不一致")
    if _as_int(manifest.get("items_count", -1), "items_count") != item_count(a):
        raise PackError("manifest 与 asset 的条目数不一致")
    missing = [name for name in a["refs"] if name not in members]
    if missing:
        raise PackError(f"资产包缺少声明的参考文本：{','.join(missing)}")
    refs = {name: members[name].decode("utf-8", errors="replace")
            for name in a["refs"]}
    return {"manifest": manifest, "asset": a, "refs": refs}
