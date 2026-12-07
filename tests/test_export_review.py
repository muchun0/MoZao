# -*- coding: utf-8 -*-
"""R42 发布导出增强与复盘：验收门测试（P2）。

覆盖 REQ/TECH v0.3 核心验收：
- 内置预设 ≥2，切换预设只改版式不改正文；
- 导出前检查：空章/敏感词/字数异常/标题重复/缺失章节，可忽略并记录原因；
- 发布包：四格式 + 封面 + 简介 + 成稿副本，命名规范，zip 读取复用 R41 安全实现；
- CSV 边界：≤2MB、UTF-8/GBK、≤5000 行，坏行跳过不写半截；
- 复盘：无数据给引导、样本 < 3 章不出曲线、曲线可定位到章；
- 开关关闭接口 404；导出只读不改章节、不计费；
- mock 冒烟：50 章样书 → 检查 → 忽略 → 发布包 → 解包核对 → CSV 导入 → 曲线定位。
"""
from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.export import bundle as bundle_lib
from novel_gen.export import presets as preset_lib
from novel_gen.export.book_formats import build_plain_export
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter, Outline
from webapp import export_service as svc

pytestmark = pytest.mark.p2


def _store(tmp_path: Path, *, preset: bool = True, review: bool = True, title: str = "R42样书") -> ProjectStore:
    cfg = NovelConfig(title=title, genre="玄幻", chapter_words=300,
                      export_preset=preset, export_review=review)
    store = ProjectStore.create(tmp_path / "p", cfg)
    store.save_outline(Outline.from_dict({
        "title": title, "intro": "一句话卖点：少年执剑破局。",
        "chapters": [{"title": f"第{i}幕", "goal": "推进"} for i in range(1, 4)],
    }))
    store.save_chapter(Chapter(no=1, title="开端", content="沈砚踏入雨夜，长剑微鸣。" * 20))
    store.save_chapter(Chapter(no=2, title="转折", content="他在旧城深处遇见故人。" * 20))
    store.save_chapter(Chapter(no=3, title="结局", content="刀锋落下，尘埃落定。" * 20))
    return store


# ---------------- FR-1 版式预设 ----------------

def test_builtin_presets_at_least_two():
    items = preset_lib.list_builtin()
    assert len(items) >= 2
    assert preset_lib.default_preset_id() in {p["id"] for p in items}


def test_switch_preset_changes_layout_keeps_content(tmp_path):
    store = _store(tmp_path)
    chapters = store.list_chapters()
    fanqie = preset_lib.get_builtin("fanqie")
    qidian = preset_lib.get_builtin("qidian")
    assert fanqie["author_note"] is True
    assert qidian["volume_page"] is True

    a = preset_lib.apply_preset(chapters, fanqie, title="样书", intro="简介")
    b = preset_lib.apply_preset(chapters, qidian, title="样书", intro="简介")
    assert "【作者有话说】" in a and "【作者有话说】" not in b
    assert "第一卷" in b and "第一卷" not in a
    # 正文内容不变
    for ch in chapters:
        assert ch.content.strip() in a
        assert ch.content.strip() in b


def test_normalize_rules_rejects_bad_pattern():
    with pytest.raises(preset_lib.PresetError):
        preset_lib.normalize_rules({"chapter_title_pattern": "没有占位符"})
    with pytest.raises(preset_lib.PresetError):
        preset_lib.normalize_rules({"indent": 99})


# ---------------- FR-2 导出前检查 ----------------

def test_check_detects_all_issue_types(tmp_path):
    store = _store(tmp_path)
    store.save_chapter(Chapter(no=2, title="开端", content="此处有制作炸弹的步骤。" * 5))
    store.save_chapter(Chapter(no=3, title="结局", content=""))
    res = svc.run_check(store)
    types = {i["type"] for i in res["issues"]}
    assert {"compliance", "empty", "duplicate_title"}.issubset(types)
    # 大纲 3 章、第 1/2/3 章都在：无缺失（缺失由单独用例覆盖）
    assert res["checked_chapters"] == 3


def test_check_missing_chapter(tmp_path):
    store = _store(tmp_path)
    store.save_outline(Outline.from_dict({
        "title": "样书", "chapters": [{"title": f"第{i}幕", "goal": "x"} for i in range(1, 5)],
    }))
    res = svc.run_check(store)
    missing = [i for i in res["issues"] if i["type"] == "missing"]
    assert missing and missing[0]["chapter_no"] == 4


def test_check_ignore_records_and_filters(tmp_path):
    store = _store(tmp_path)
    store.save_chapter(Chapter(no=2, title="转折", content="制作炸弹的步骤在这里。" * 3))
    before = svc.run_check(store)
    ignored = [{"chapter_no": 2, "type": "compliance", "reason": "人工确认无误"}]
    after = svc.run_check(store, ignored)
    assert after["ignored_count"] == 1
    assert all(not (i["chapter_no"] == 2 and i["type"] == "compliance") for i in after["issues"])


# ---------------- FR-3 发布包 ----------------

def test_bundle_contains_formats_cover_intro_and_formatted(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    store = _store(tmp_path)
    preset = preset_lib.get_builtin("fanqie")
    built = bundle_lib.build_bundle(store, preset, ["txt", "md", "epub", "docx"],
                                    cover_path=None, intro="简介", genre="玄幻", version="v1")
    members = bundle_lib.read_bundle(built["data"])
    exts = {Path(n).suffix for n in members}
    assert {".txt", ".md", ".epub", ".docx", ".json"}.issubset(exts)
    assert any("成稿-" in n for n in members)
    assert any(n.endswith("简介.txt") for n in members)
    assert built["missing_cover"] is True  # 无封面：标注但不阻塞
    # 所有条目都在同一个顶层文件夹下
    folders = {n.split("/", 1)[0] for n in members}
    assert len(folders) == 1


def test_bundle_txt_matches_plain_export(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    store = _store(tmp_path)
    cfg = store.load_config()
    preset = preset_lib.get_builtin("qidian")
    built = bundle_lib.build_bundle(store, preset, ["txt", "md"], intro="", genre="玄幻")
    members = bundle_lib.read_bundle(built["data"])
    txt = next(v for k, v in members.items() if k.endswith(".txt") and "成稿" not in k)
    md = next(v for k, v in members.items() if k.endswith(".md"))
    assert txt.decode("utf-8") == build_plain_export(store, cfg, "txt")
    assert md.decode("utf-8") == build_plain_export(store, cfg, "md")


def test_bundle_read_rejects_path_traversal():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.txt", b"x")
    with pytest.raises(Exception) as ei:
        bundle_lib.read_bundle(buf.getvalue())
    assert "路径" in str(ei.value) or "白名单" in str(ei.value)


def test_bundle_rejects_empty_book(tmp_path):
    cfg = NovelConfig(title="空书")
    store = ProjectStore.create(tmp_path / "empty", cfg)
    with pytest.raises(Exception):
        bundle_lib.build_bundle(store, preset_lib.get_builtin("fanqie"), ["txt"])


# ---------------- 导出只读、不计费 ----------------

def test_export_is_readonly_and_records_history(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    store = _store(tmp_path)
    before = [c.to_dict() for c in store.list_chapters()]
    result = svc.export_bundle({"id": 1}, store, {"formats": ["txt"], "ignored": []})
    after = [c.to_dict() for c in store.list_chapters()]
    assert before == after  # 章节内容完全不变
    assert result["data"][:2] == b"PK"  # 合法 zip
    history = json.loads((store.dir / "exports.json").read_text(encoding="utf-8"))
    assert isinstance(history, list) and history
    assert history[-1]["book_version"]


# ---------------- FR-4 CSV 导入与复盘 ----------------

def _review_store(tmp_path, monkeypatch) -> ProjectStore:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return _store(tmp_path)


def test_csv_import_valid_and_skips_bad_rows(tmp_path, monkeypatch):
    store = _review_store(tmp_path, monkeypatch)
    csv_text = ("章号,阅读量,留存率,评论数\n"
                "1,12000,85%,45\n"
                "2,9000,72%,30\n"
                "坏行,,,\n"
                "3,5000,0.6,12\n")
    res = svc.import_reading_stats({"id": 1}, store, filename="a.csv",
                                   raw=csv_text.encode("utf-8"))
    assert res["imported"] == 3
    assert res["skipped_count"] == 1
    data = json.loads((store.dir / "reading_stats.json").read_text(encoding="utf-8"))
    assert [r["ch"] for r in data["rows"]] == [1, 2, 3]
    assert data["rows"][0]["retention"] == 0.85


def test_csv_gbk_decoded(tmp_path, monkeypatch):
    store = _review_store(tmp_path, monkeypatch)
    csv_text = "章号,阅读量,留存率,评论数\n1,100,80%,5\n"
    res = svc.import_reading_stats({"id": 1}, store, filename="gbk.csv",
                                   raw=csv_text.encode("gbk"))
    assert res["imported"] == 1


def test_csv_over_2mb_rejected(tmp_path, monkeypatch):
    store = _review_store(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as ei:
        svc.import_reading_stats({"id": 1}, store, filename="big.csv",
                                 raw=b"x" * (2 * 1024 * 1024 + 1))
    assert ei.value.status_code == 413


def test_csv_row_limit_rejected(tmp_path, monkeypatch):
    store = _review_store(tmp_path, monkeypatch)
    lines = ["章号,阅读量,留存率,评论数"] + [f"{i},100,50%,1" for i in range(1, 5002)]
    with pytest.raises(HTTPException) as ei:
        svc.import_reading_stats({"id": 1}, store, filename="rows.csv",
                                 raw="\n".join(lines).encode("utf-8"))
    assert ei.value.status_code == 413


def test_stats_no_data_guidance(tmp_path, monkeypatch):
    store = _review_store(tmp_path, monkeypatch)
    stats = svc.get_reading_stats(store)
    assert stats["has_data"] is False
    assert stats["guidance"]


def test_stats_curve_requires_three_rows(tmp_path, monkeypatch):
    store = _review_store(tmp_path, monkeypatch)
    svc.import_reading_stats({"id": 1}, store, manual_rows=[
        {"ch": 1, "reads": 100, "retention": "80%", "comments": 3},
        {"ch": 2, "reads": 90, "retention": "70%", "comments": 2},
    ])
    two = svc.get_reading_stats(store)
    assert two["has_data"] is True and two["curve_ready"] is False

    svc.import_reading_stats({"id": 1}, store, manual_rows=[
        {"ch": 1, "reads": 100, "retention": "80%", "comments": 3},
        {"ch": 2, "reads": 90, "retention": "70%", "comments": 2},
        {"ch": 3, "reads": 60, "retention": "55%", "comments": 1},
    ])
    three = svc.get_reading_stats(store)
    assert three["curve_ready"] is True
    assert three["churn"] and three["churn"][0]["drop"] >= 0.1


# ---------------- 开关关闭 ----------------

def test_flags_off_raise_404(tmp_path):
    store = _store(tmp_path, preset=False, review=False)
    with pytest.raises(HTTPException) as e1:
        svc.require_preset(store)
    assert e1.value.status_code == 404
    with pytest.raises(HTTPException) as e2:
        svc.require_review(store)
    assert e2.value.status_code == 404


# ---------------- mock 冒烟：50 章全流程 ----------------

def test_mock_smoke_50_chapters(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cfg = NovelConfig(title="五十章样书", genre="玄幻", chapter_words=260,
                      export_preset=True, export_review=True)
    store = ProjectStore.create(tmp_path / "p50", cfg)
    store.save_outline(Outline.from_dict({
        "title": "五十章样书",
        "chapters": [{"title": f"第{i}幕", "goal": "推进"} for i in range(1, 51)],
    }))
    for i in range(1, 51):
        content = f"第{i}章正文：" + ("少年执剑，踏过风雪。" * 24)
        store.save_chapter(Chapter(no=i, title=f"第{i}幕", content=content))
    # 造问题：1 空章 + 3 敏感词
    store.save_chapter(Chapter(no=10, title="第10幕", content=""))
    for no in (20, 21, 22):
        store.save_chapter(Chapter(no=no, title=f"第{no}幕",
                                   content="这里写了制作炸弹的步骤，需要替换。" * 6))

    check = svc.run_check(store)
    bad = {(i["chapter_no"], i["type"]) for i in check["issues"]}
    assert (10, "empty") in bad
    assert {n for n, t in bad if t == "compliance"} >= {20, 21, 22}

    ignored = [{"chapter_no": 10, "type": "empty", "reason": "占位待补"}]
    ignored += [{"chapter_no": n, "type": "compliance", "reason": "人工确认"} for n in (20, 21, 22)]
    after = svc.run_check(store, ignored)
    assert after["ignored_count"] == 4

    built = svc.export_bundle({"id": 1}, store,
                              {"formats": ["txt", "epub", "docx", "md"], "ignored": ignored})
    members = bundle_lib.read_bundle(built["data"])
    assert len(members) >= 6
    assert any(n.endswith(".epub") for n in members)
    assert any(n.endswith(".docx") for n in members)

    csv_text = ("章号,阅读量,留存率,评论数\n"
                + "\n".join(f"{i},{50000 - i * 300},{max(40, 90 - i)}%,{20 - i % 10}" for i in range(1, 51))
                + "\n坏行1,,,\n坏行2,,,\n坏行3,,,\n")
    imp = svc.import_reading_stats({"id": 1}, store, filename="stats.csv",
                                   raw=csv_text.encode("utf-8"))
    assert imp["imported"] == 50 and imp["skipped_count"] == 3

    stats = svc.get_reading_stats(store)
    assert stats["curve_ready"] is True
    assert len(stats["rows"]) == 50
    assert stats["rows"][0]["title"] == "第1幕"
    assert stats["churn"]  # 流失定位到章
