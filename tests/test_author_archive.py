# -*- coding: utf-8 -*-
"""R37 设定档案开放与素材库：验收门测试（P1）。

覆盖 REQ/TECH 的核心验收：
- 索引投影只读、可重建且两次一致（幂等）；
- 写入只走既有 upsert（world / canon），不产生第二状态文件；
- `expected_version` 乐观锁冲突返回 409；
- 上传白名单 / 2MB / 路径穿越拒绝；
- 导出 JSON 再导入条目与来源一致；
- 开关关闭时新接口 404，章末重建钩子为空操作（生成链路不变）；
- mock 冒烟：导入 docx 人物小传 → 采纳 3 人 → 章末重建 → 下一章可用新人物。
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.pipeline import archive_index
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter, Outline, World
from webapp import archive_service as svc

pytestmark = pytest.mark.p1


def _world() -> World:
    return World.from_dict({
        "world_view": "北宋汴京",
        "characters": [{"name": "沈砚", "role": "主角", "desc": "寒门书生"}],
        "locations": [{"name": "汴京", "terrain": "都城", "light": "白昼"}],
        "terminology": [{"name": "枢密院", "aliases": ["枢府"], "definition": "官署"}],
    })


def _store(tmp_path: Path, *, on: bool = True) -> ProjectStore:
    cfg = NovelConfig(title="R37档案", author_archive=on, chapter_words=400, total_words=2000)
    store = ProjectStore.create(tmp_path / ("p-on" if on else "p-off"), cfg)
    store.save_world(_world())
    store.save_outline(Outline.from_dict({
        "title": "R37档案",
        "chapters": [{"title": "第1章", "goal": "赴京应试"},
                     {"title": "第2章", "goal": "结识同窗"}],
    }))
    return store


def _names(store) -> list[str]:
    index = archive_index.build_index(store)
    return [e["name"] for e in index["entities"]]


# ---------------- 索引幂等 / 只读投影 ----------------

def test_index_rebuild_is_idempotent(tmp_path):
    store = _store(tmp_path)
    a = archive_index.build_index(store)
    b = archive_index.build_index(store)
    assert json.dumps(a["entities"], ensure_ascii=False, sort_keys=True) == \
        json.dumps(b["entities"], ensure_ascii=False, sort_keys=True)
    assert a["content_hash"] == b["content_hash"]
    # 投影不写权威源：world.json 的 sha 在重建前后不变
    before = (Path(store.dir) / "world.json").read_bytes()
    archive_index.rebuild(store)
    archive_index.rebuild(store)
    assert (Path(store.dir) / "world.json").read_bytes() == before


def test_projection_contains_all_groups(tmp_path):
    store = _store(tmp_path)
    groups = {e["group"] for e in archive_index.build_index(store)["entities"]}
    assert {"人物", "地点", "术语"} <= groups


# ---------------- 开关关闭 ----------------

def test_flag_off_endpoints_404(tmp_path):
    store = _store(tmp_path, on=False)
    with pytest.raises(HTTPException) as ei:
        svc.list_archive(store)
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei2:
        svc.require_enabled(store)
    assert ei2.value.status_code == 404


def test_flag_off_commit_hook_is_noop(tmp_path):
    store = _store(tmp_path, on=False)
    archive_index.rebuild_after_chapter(store)
    assert not (Path(store.dir) / archive_index.INDEX_FILE).exists()


# ---------------- 写入 / 乐观锁 / 合并 ----------------

def test_create_update_delete_with_optimistic_lock(tmp_path):
    store = _store(tmp_path)
    index = svc.get_index(store)
    created = svc.create_entity(store, {
        "kind": "character",
        "fields": {"name": "顾青", "desc": "沈砚同窗"},
        "expected_version": index["content_hash"],
    })
    assert created["name"] == "顾青"
    assert created["fields"].get("desc") == "沈砚同窗"
    world = store.load_world()
    assert any(c.name == "顾青" for c in world.characters)

    v2 = svc.get_index(store)["content_hash"]
    # 过期版本 → 409
    with pytest.raises(HTTPException) as ei:
        svc.update_entity(store, created["id"],
                          {"fields": {"desc": "改写"}, "expected_version": index["content_hash"]})
    assert ei.value.status_code == 409
    # 正确版本 → 成功
    updated = svc.update_entity(store, created["id"],
                                {"fields": {"desc": "授官翰林"}, "expected_version": v2})
    assert updated["fields"].get("desc") == "授官翰林"

    v3 = svc.get_index(store)["content_hash"]
    svc.delete_entity(store, created["id"], expected_version=v3)
    assert "顾青" not in _names(store)


def test_merge_synonyms_uses_canon_terms(tmp_path):
    store = _store(tmp_path)
    index = svc.get_index(store)
    term = next(e for e in index["entities"] if e["name"] == "枢密院")
    svc.create_entity(store, {"kind": "term", "fields": {"name": "枢府", "definition": "官署别称"},
                              "expected_version": index["content_hash"]})
    index2 = svc.get_index(store)
    alias = next(e for e in index2["entities"] if e["name"] == "枢府")
    svc.merge_entities(store, [alias["id"]], term["id"],
                       expected_version=index2["content_hash"])
    names = _names(store)
    assert "枢府" not in names                      # 别名条目在投影层隐藏
    merged = next(e for e in svc.get_index(store)["entities"] if e["name"] == "枢密院")
    assert "枢府" in merged["aliases"]
    mem = store.load_book_memory() or {}
    assert (mem.get("canon") or {}).get("terms", {}).get("枢府", {}).get("canonical") == "枢密院"


# ---------------- 上传边界 / 风险 ----------------

def test_upload_rejects_path_traversal_and_bad_ext(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(HTTPException) as e1:
        svc.import_materials(store, [("../evil.txt", b"hello")])
    assert e1.value.status_code == 400
    with pytest.raises(HTTPException) as e2:
        svc.import_materials(store, [("a.exe", b"hello")])
    assert e2.value.status_code == 400


def test_upload_rejects_oversize(tmp_path):
    store = _store(tmp_path)
    big = b"a" * (svc.MATERIAL_MAX_SIZE + 1)
    with pytest.raises(HTTPException) as ei:
        svc.import_materials(store, [("big.txt", big)])
    assert ei.value.status_code == 413


def test_import_text_records_source_and_risk(tmp_path):
    store = _store(tmp_path)
    quote = ("这是一段超过八十个字符的长引用内容，用于验证疑似侵权风险提示是否正确触发，请勿照搬。" * 3)
    text = "制作炸弹的步骤如下：" + "“" + quote + "”"
    data = svc.import_materials(store, [], text=text, source_type="url",
                                source_ref="https://example.com/doc")
    assert data["count"] == 1
    material = svc.get_material(store, data["items"][0]["mid"])
    assert material["source"]["type"] == "url"
    types = {r["type"] for r in material["risk"]}
    assert "sensitive" in types and "long_quote" in types


# ---------------- 导出再导入 ----------------

def test_export_import_roundtrip(tmp_path):
    src = _store(tmp_path / "src")
    media, body = svc.export_archive(src, fmt="json")
    assert "json" in media
    payload = json.loads(body)
    assert payload["format"] == "mozao-author-archive"
    assert payload["entities"]

    dst_cfg = NovelConfig(title="导入目标", author_archive=True)
    dst = ProjectStore.create(tmp_path / "dst", dst_cfg)
    result = svc.import_archive(dst, payload)
    assert result["imported"] == len(payload["entities"])
    src_names = sorted(e["name"] for e in payload["entities"])
    dst_names = sorted(n for n in _names(dst) if n not in ("机制基线", "时钟规则"))
    assert src_names == dst_names
    # 来源字段保持（world 的来源为 world，条目可回链）
    idx = svc.get_index(dst)
    assert all("source" in e for e in idx["entities"])


# ---------------- mock 冒烟 ----------------

def _docx_bytes(lines: list[str]) -> bytes:
    docx = pytest.importorskip("docx")
    doc = docx.Document()
    for line in lines:
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_smoke_import_adopt_commit_rebuild(tmp_path):
    store = _store(tmp_path)
    bios = _docx_bytes([
        "人物小传",
        "顾青：沈砚的同窗，擅长算学，性格爽朗。",
        "柳娘：汴京茶楼掌柜，消息灵通。",
        "裴度：枢密院主簿，老成持重。",
    ])
    imported = svc.import_materials(store, [("人物小传.docx", bios)], source_note="作者设定文档")
    mid = imported["items"][0]["mid"]
    material = svc.get_material(store, mid)
    assert len(material["candidates"]) == 3

    adopted = svc.adopt_material(store, mid)
    assert len(adopted["adopted"]) == 3
    world = store.load_world()
    names = {c.name for c in world.characters}
    assert {"顾青", "柳娘", "裴度"} <= names          # 下一章生成读取的权威世界已含新人物

    # 模拟章末提交：写一章正文后触发 webapp 侧固定钩子
    store.save_chapter(Chapter(no=1, title="第1章", goal="赴京应试",
                               content="沈砚入京，结识顾青、柳娘，并在裴度处投书。"))
    archive_index.rebuild_after_chapter(store)

    index = svc.get_index(store)
    gu = next(e for e in index["entities"] if e["name"] == "顾青")
    assert gu["first_ch"] == 1 and gu["last_ch"] == 1
    detail = svc.get_entity(store, gu["id"])
    assert [c["no"] for c in detail["mentions"]["chapters"]] == [1]


def test_no_second_state_file(tmp_path):
    """写入只落既有权威源：除 archive_index.json 与 materials/ 外不新增状态文件。"""
    store = _store(tmp_path)
    before = {p.name for p in Path(store.dir).iterdir() if p.is_file()}
    svc.create_entity(store, {"kind": "character", "fields": {"name": "顾青"}})
    after = {p.name for p in Path(store.dir).iterdir() if p.is_file()}
    assert "world.json" in after
    # 只允许新增档案索引缓存；不得出现第二份档案状态文件（版本库目录是既有机制）
    assert after - before <= {archive_index.INDEX_FILE}
