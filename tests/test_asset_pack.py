# -*- coding: utf-8 -*-
"""R41 创作资产包跨书复用：验收门测试（P1）。

覆盖 REQ/TECH 核心验收：
- `.mzpack` 序列化往返、版本不符拒绝；
- zip 路径穿越 / 解压炸弹（单条超限、压缩比）/ 符号链接拒绝；
- 归属越权 403；开关关闭接口 404；
- 沉淀四类资产、apply 不静默覆盖已有设定；
- 导出 → 删除 → 导入，条目与来源一致；
- 资产目录落在 DATA_DIR 下；
- mock 冒烟：distill 风格+术语 → 新书 apply → 生成 1 章（风格注入生效）。
"""
from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.assets import pack
from novel_gen.assets.distill import distill_asset
from novel_gen.config import NovelConfig
from novel_gen.pipeline.memory import Memory
from novel_gen.pipeline.stages import ChapterWriter
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter, ChapterPlan, Character, Outline, TerminologyItem, World
from webapp import asset_service as svc

pytestmark = pytest.mark.p1

AP_ID = "ap_0123456789abcdef"


def _style_asset(name: str = "我的风格") -> dict:
    return {
        "schema_version": 1, "asset_type": "style", "name": name,
        "created_at": "2026-12-08T10:00:00+08:00",
        "source_project_id": "p1", "source_range": "1-3",
        "items": [{"name": name, "role_prompt": "冷峻克制，多用短句。",
                   "reference_text": "刀锋般的短句。冷冽的对话。", "taboos": ["绝绝子"]}],
        "sources": [{"project_id": "p1", "title": "源书", "chapter_count": 3}],
        "refs": ["refs/reference.txt"],
    }


def _raw_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries.items():
            if isinstance(name, zipfile.ZipInfo):
                zf.writestr(name, data)
            else:
                zf.writestr(name, data)
    return buf.getvalue()


def _pack_with(manifest_version: int = 1, items_count: int | None = None) -> bytes:
    asset = _style_asset()
    manifest = pack.make_manifest(asset)
    manifest["schema_version"] = manifest_version
    if items_count is not None:
        manifest["items_count"] = items_count
    import json
    return _raw_zip({
        "manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        "asset.json": json.dumps(asset, ensure_ascii=False).encode(),
        "refs/reference.txt": "刀锋般的短句。".encode(),
    })


# ---------------- 包格式 ----------------

def test_pack_roundtrip_keeps_items_sources_refs():
    asset = _style_asset()
    data = pack.build_pack_bytes(asset, [("refs/reference.txt", "刀锋般的短句。冷冽的对话。")])
    parsed = pack.read_pack_bytes(data)
    assert parsed["asset"]["items"] == asset["items"]
    assert parsed["asset"]["sources"] == asset["sources"]
    assert parsed["asset"]["refs"] == ["refs/reference.txt"]
    assert parsed["refs"]["refs/reference.txt"].startswith("刀锋般")
    assert parsed["manifest"]["items_count"] == 1


def test_pack_version_mismatch_rejected():
    with pytest.raises(pack.PackError) as ei:
        pack.read_pack_bytes(_pack_with(manifest_version=999))
    assert "版本" in str(ei.value)


def test_pack_items_count_mismatch_rejected():
    with pytest.raises(pack.PackError) as ei:
        pack.read_pack_bytes(_pack_with(items_count=99))
    assert "条目数" in str(ei.value)


# ---------------- zip 安全 ----------------

def test_zip_path_traversal_rejected():
    data = _raw_zip({"../evil.json": b"{}"})
    with pytest.raises(pack.PackError) as ei:
        pack.safe_read_members(data)
    assert "路径" in str(ei.value)


def test_zip_symlink_rejected():
    info = zipfile.ZipInfo("refs/link")
    info.external_attr = (0o120777 << 16)  # S_IFLNK
    data = _raw_zip({info: b"/etc/passwd"})
    with pytest.raises(pack.PackError) as ei:
        pack.safe_read_members(data)
    assert "符号链接" in str(ei.value)


def test_zip_compression_ratio_bomb_rejected():
    info = zipfile.ZipInfo("refs/a.txt")
    info.compress_type = zipfile.ZIP_DEFLATED
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(info, b"0" * (1024 * 1024))
    with pytest.raises(pack.PackError) as ei:
        pack.safe_read_members(buf.getvalue())
    assert "压缩比" in str(ei.value)


def test_zip_single_entry_too_large_rejected():
    data = _raw_zip({"refs/big.txt": b"x" * (6 * 1024 * 1024)})
    with pytest.raises(pack.PackError) as ei:
        pack.safe_read_members(data)
    assert "5 MB" in str(ei.value)


def test_safe_extract_stays_in_destination(tmp_path):
    asset = _style_asset()
    data = pack.build_pack_bytes(asset, [("refs/reference.txt", "内容")])
    written = pack.safe_extract_to(data, tmp_path / "out")
    assert "asset.json" in written
    assert (tmp_path / "out" / "refs" / "reference.txt").read_text(encoding="utf-8") == "内容"


# ---------------- 开关 / 归属 / 存储根 ----------------

def test_asset_root_under_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert svc.asset_root() == tmp_path / "assets"


def test_flag_off_endpoints_404(monkeypatch):
    monkeypatch.setattr(svc.assets_db, "asset_pack_enabled", lambda: False)
    with pytest.raises(HTTPException) as ei:
        svc.require_enabled()
    assert ei.value.status_code == 404


def test_other_user_asset_forbidden(monkeypatch):
    monkeypatch.setattr(svc.assets_db, "get_asset_pack",
                        lambda ap_id: {"id": ap_id, "user_id": 2, "name": "x", "asset_type": "style"})
    with pytest.raises(HTTPException) as ei:
        svc._owned_row(AP_ID, {"id": 1})
    assert ei.value.status_code == 403


# ---------------- 沉淀与 apply ----------------

def _source_store(tmp_path) -> ProjectStore:
    cfg = NovelConfig(title="源书", style_role_prompt="克苏鲁悬疑克制风。",
                      style_role_reference="雨落在旧城砖上，声音很轻。")
    store = ProjectStore.create(tmp_path / "src", cfg)
    store.save_world(World(
        characters=[Character(name="沈砚", desc="寒门书生", role="主角")],
        terminology=[TerminologyItem(name="枢密院", aliases=["枢府"], definition="官署")],
        style_taboos=["禁用网络词"],
    ))
    store.save_chapter(Chapter(no=1, title="第一章", content="沈砚走进雨里。" * 30, user_edited=True))
    return store


def test_distill_four_types(tmp_path):
    store = _source_store(tmp_path)
    style = distill_asset(store, "style", "我的风格")
    assert style["items"][0]["role_prompt"].startswith("克苏鲁")
    assert style["items"][0]["reference_text"].startswith("雨落在")
    assert style["refs"] == ["refs/reference.txt"]
    world = distill_asset(store, "world", "设定骨架")
    assert any(i["name"] == "沈砚" for i in world["items"])
    terms = distill_asset(store, "terms", "术语表")
    assert terms["items"][0]["aliases"] == ["枢府"]
    fs = distill_asset(store, "foreshadow", "伏笔链")
    assert fs["items"] == []  # 源书没有伏笔：空包也合法


def test_apply_does_not_overwrite_existing(tmp_path):
    src = _source_store(tmp_path)
    target = ProjectStore.create(tmp_path / "dst", NovelConfig(title="新书"))
    target.save_world(World(characters=[Character(name="沈砚", desc="新书原生设定")]))

    world_asset = distill_asset(src, "world", "设定骨架")
    res = svc.apply_asset_to_project(target, world_asset)
    assert res["created"] == 0
    assert res["conflicts"][0]["name"] == "沈砚"
    chars = target.load_world().characters
    assert len(chars) == 1 and chars[0].desc == "新书原生设定"

    terms = distill_asset(src, "terms", "术语表")
    res2 = svc.apply_asset_to_project(target, terms)
    assert res2["created"] == 1
    assert [t.name for t in target.load_world().terminology] == ["枢密院"]
    # 幂等：重复 apply 不再新增
    assert svc.apply_asset_to_project(target, terms)["created"] == 0


def test_apply_style_snapshot_and_taboos(tmp_path):
    src = _source_store(tmp_path)
    target = ProjectStore.create(tmp_path / "dst", NovelConfig(title="新书"))
    style_asset = distill_asset(src, "style", "我的风格")
    res = svc.apply_asset_to_project(target, style_asset)
    assert res["created"] == 1
    cfg = target.load_config()
    assert cfg.style_role_prompt.startswith("克苏鲁")
    assert cfg.style_role_reference.startswith("雨落在")
    assert "禁用网络词" in (target.load_world().style_taboos or [])
    # 已有风格时不覆盖，列冲突
    again = svc.apply_asset_to_project(target, style_asset)
    assert again["created"] == 0 and again["conflicts"]


# ---------------- 导出 / 删除 / 导入一致 ----------------

def _fake_db(monkeypatch) -> dict:
    rows: dict[str, dict] = {}

    def _create(ap_id, user_id, name, asset_type, payload_path, schema_version=1,
                source_project_id="", source_range=""):
        rows[ap_id] = {"id": ap_id, "user_id": user_id, "name": name,
                       "asset_type": asset_type, "payload_path": payload_path,
                       "schema_version": schema_version,
                       "source_project_id": source_project_id,
                       "source_range": source_range, "created_at": "", "updated_at": ""}
        return ap_id

    def _find(user_id, name, asset_type):
        return next((r for r in rows.values()
                     if r["user_id"] == user_id and r["name"] == name
                     and r["asset_type"] == asset_type), None)

    monkeypatch.setattr(svc.assets_db, "create_asset_pack", _create)
    monkeypatch.setattr(svc.assets_db, "get_asset_pack", lambda ap_id: rows.get(ap_id))
    monkeypatch.setattr(svc.assets_db, "find_asset_pack", _find)
    monkeypatch.setattr(svc.assets_db, "delete_asset_pack", lambda ap_id: rows.pop(ap_id, None))
    monkeypatch.setattr(svc.assets_db, "update_asset_pack",
                        lambda ap_id, **f: bool(rows.get(ap_id) and rows[ap_id].update(f)))
    monkeypatch.setattr(svc, "references_of", lambda user, ap_id: [])
    return rows


def test_export_delete_import_keeps_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    rows = _fake_db(monkeypatch)
    user = {"id": 1}
    asset = _style_asset("可携带风格")
    ap_id = AP_ID
    svc._write_pack_dir(1, ap_id, asset, {"refs/reference.txt": asset["items"][0]["reference_text"]})
    rows[ap_id] = {"id": ap_id, "user_id": 1, "name": asset["name"], "asset_type": "style",
                   "payload_path": f"assets/1/{ap_id}/asset.json", "schema_version": 1,
                   "source_project_id": "p1", "source_range": "1-3",
                   "created_at": "", "updated_at": ""}

    filename, data = svc.export_bytes(user, ap_id)
    assert filename.endswith(".mzpack")

    # 删除资产 → 重新导入 → 条目与来源一致
    svc.delete_asset(user, ap_id, force=True)
    assert rows == {}
    res = svc.import_bytes(user, data)
    new_id = res["id"]
    assert new_id != ap_id and res["item_count"] == 1
    got = svc.get_asset(user, new_id)
    assert got["asset"]["items"][0]["reference_text"] == asset["items"][0]["reference_text"]
    assert got["asset"]["sources"] == asset["sources"]


def test_import_same_name_requires_overwrite(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    rows = _fake_db(monkeypatch)
    user = {"id": 1}
    asset = _style_asset("重名风格")
    ap_id = AP_ID
    svc._write_pack_dir(1, ap_id, asset, {})
    rows[ap_id] = {"id": ap_id, "user_id": 1, "name": asset["name"], "asset_type": "style",
                   "payload_path": f"assets/1/{ap_id}/asset.json", "schema_version": 1,
                   "source_project_id": "", "source_range": "", "created_at": "", "updated_at": ""}
    data = pack.build_pack_bytes(asset)
    with pytest.raises(HTTPException) as ei:
        svc.import_bytes(user, data)
    assert ei.value.status_code == 409
    res = svc.import_bytes(user, data, overwrite=True)
    assert res["overwritten"] == ap_id and len(rows) == 1


# ---------------- mock 冒烟：应用 → 生成 1 章 ----------------

def test_mock_smoke_apply_then_generate(tmp_path):
    src = _source_store(tmp_path)
    cfg = NovelConfig(title="新书", chapter_words=600, total_words=1200)
    target = ProjectStore.create(tmp_path / "new", cfg)
    target.save_outline(Outline(title="新书", chapters=[
        ChapterPlan(no=1, title="第一章 雨夜", goal="沈砚在雨夜追查失踪案")]))

    svc.apply_asset_to_project(target, distill_asset(src, "style", "我的风格"))
    svc.apply_asset_to_project(target, distill_asset(src, "terms", "术语表"))

    new_cfg = target.load_config()
    new_cfg.scene_split = False
    new_cfg.agent_guard.quality_check = False
    target.save_config(new_cfg)

    # 风格注入链路：生成前的系统提示确实拼入风格快照
    from novel_gen.pipeline.manager import NovelPipeline
    pipe = NovelPipeline(new_cfg, MagicMock(), target)
    assert "克苏鲁悬疑克制风" in pipe._with_stylist("BASE")

    llm = MagicMock()
    body = ("沈砚推开枢密院的木门，雨水顺着衣角滴落。他没有说话。"
            "院里的人抬头看他，又低下头去。") * 60 + "【摘要】沈砚雨夜追查失踪案"
    llm.chat.return_value = body
    writer = ChapterWriter(new_cfg, llm, target, Memory(target, 5))
    ch = writer.write(1, "第一章 雨夜", "沈砚在雨夜追查失踪案", None, silent=True)
    assert ch.content
    assert target.load_chapter(1) is not None
    # 术语资产已落到权威源，下一章记忆可读
    assert [t.name for t in target.load_world().terminology] == ["枢密院"]
