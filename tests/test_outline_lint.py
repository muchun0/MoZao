# -*- coding: utf-8 -*-
"""R38 大纲结构校验与节奏视图：规则、版本绑定、忽略、候选、接口门控。"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.pipeline import outline_lint
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import (
    ChapterPlan, ForeshadowItem, KeyNode, Outline, Volume, World,
)
from webapp import outline_lint_service as service

USER = {"id": 1, "username": "tester"}


def _store(tmp_path, **flags) -> ProjectStore:
    cfg = NovelConfig(title="校验书", genre="玄幻",
                      total_words=16000, chapter_words=2000, **flags)
    return ProjectStore.create(tmp_path / "p", cfg)


def _outline(count: int = 6) -> Outline:
    return Outline(
        title="校验书",
        chapters=[
            ChapterPlan(
                no=i, title=f"第{i}章", goal=f"目标{i}",
                tag=("高潮" if i == count else "冲突"),
                function=("收束" if i == count else "冲突"),
            )
            for i in range(1, count + 1)
        ],
    )


def test_deterministic_rules_hit():
    outline = _outline(6)
    outline.volumes = [
        Volume(no=1, name="第一卷", start_ch=5, end_ch=2),   # 起止倒置
        Volume(no=2, name="第二卷", start_ch=4, end_ch=8),   # 与前卷重叠
    ]
    outline.key_nodes = [KeyNode(kind="终极高潮", chapter_no=99)]
    world = World(foreshadowing=[
        ForeshadowItem(name="密令", content="半张密令", buried_ch=1, reveal_ch=0),
        ForeshadowItem(name="旧信", content="旧信", buried_ch=2, reveal_ch=99),
    ])
    issues = outline_lint.deterministic_issues(outline, world)
    kinds = {i["kind"] for i in issues}
    assert "volume_order" in kinds
    assert "key_node_range" in kinds
    assert "foreshadow_unresolved" in kinds


def test_function_repeat_rule():
    outline = _outline(5)
    for chapter in outline.chapters:
        chapter.function = "铺垫"
        chapter.tag = "日常"
    issues = outline_lint.deterministic_issues(outline)
    assert any(i["kind"] == "function_repeat" and i["ch"] == 1 for i in issues)


def test_issue_id_stable():
    first = outline_lint.issue_id("foreshadow_unresolved", 3, "foreshadowing", "密令")
    second = outline_lint.issue_id("foreshadow_unresolved", 3, "foreshadowing", "密令")
    assert first == second
    assert first != outline_lint.issue_id("foreshadow_unresolved", 4, "foreshadowing", "密令")


def test_outline_version_changes_with_content(tmp_path):
    store = _store(tmp_path)
    outline = _outline(3)
    v1 = service.outline_version(outline)
    outline.chapters[0].title = "改过的标题"
    v2 = service.outline_version(outline)
    assert v1 != v2


def test_lint_ignore_and_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_default_llm", lambda store: None)
    store = _store(tmp_path)
    outline = _outline(5)
    for chapter in outline.chapters:
        chapter.function = "铺垫"
        chapter.tag = "日常"
    store.save_outline(outline)

    result = service.run_lint(store)
    assert result["issues"]
    assert result["semantic_reviewed"] is False
    issue = result["issues"][0]

    service.ignore_issue(store, issue["iid"], "有意为之")
    cached = service.run_lint(store)
    assert cached["cached"] is True
    matched = next(i for i in cached["issues"] if i["iid"] == issue["iid"])
    assert matched["ignored"] is True
    assert matched["ignore_reason"] == "有意为之"

    # 大纲变更后旧结果过期，ignore 明确 409
    outline.chapters[0].title = "新标题"
    store.save_outline(outline)
    with pytest.raises(HTTPException) as exc:
        service.ignore_issue(store, issue["iid"], "再次忽略")
    assert exc.value.status_code == 409


def test_apply_only_writes_candidates(tmp_path, monkeypatch):
    store = _store(tmp_path)
    outline = _outline(5)
    for chapter in outline.chapters:
        chapter.function = "铺垫"
        chapter.tag = "日常"
    store.save_outline(outline)
    before = store.outline_path().read_text(encoding="utf-8")

    monkeypatch.setattr(service, "_default_llm", lambda store: None)
    result = service.run_lint(store)
    issue = result["issues"][0]

    class FakeEditor:
        def revise_candidates(self, cfg, base, review, research_block, n=1):
            revised = copy.deepcopy(base)
            revised.chapters[0].goal = "按建议修正后的目标"
            return [revised]

    class FakePipeline:
        cfg = store.load_config()
        editor = FakeEditor()

    monkeypatch.setattr(service, "_pipeline_for", lambda s: FakePipeline())
    out = service.apply_issue(store, issue["iid"])
    assert out["applied"] is False
    candidates = store.load_outline_candidates()
    assert len(candidates) == 1
    assert candidates[0]["chapters"][0]["goal"] == "按建议修正后的目标"
    # 当前大纲 HEAD 未被覆盖
    assert store.outline_path().read_text(encoding="utf-8") == before


def test_pacing_reuses_fields_and_marks_gaps(tmp_path):
    store = _store(tmp_path)
    outline = Outline(title="节奏书", chapters=[
        ChapterPlan(no=1, title="1", tag="爽点", emotion="爽"),
        ChapterPlan(no=2, title="2", tag="过渡", emotion="平淡"),
        ChapterPlan(no=3, title="3", tag="过渡", emotion="平淡"),
        ChapterPlan(no=4, title="4", tag="过渡", emotion="平淡"),
        ChapterPlan(no=5, title="5", tag="爽点", emotion="爽"),
        ChapterPlan(no=6, title="6", tag="悬念", emotion="悬念"),
    ])
    store.save_outline(outline)
    data = service.pacing_payload(store)
    assert data["has_pacing"] is True
    assert len(data["chapters"]) == 6
    gap = next(g for g in data["gaps"] if g["from"] == 2)
    assert gap["to"] == 4


def test_pacing_empty_outline_degrades(tmp_path):
    store = _store(tmp_path)
    data = service.pacing_payload(store)
    assert data["chapters"] == []
    assert data["has_pacing"] is False


def test_templates_payload_and_switch_off(tmp_path, monkeypatch):
    store = _store(tmp_path, outline_genre_templates=True, outline_lint=True)
    monkeypatch.setattr(service, "feature_on", lambda s, key: True)
    payload = service.templates_payload(store)
    assert payload["templates"]
    assert payload["recommended"] == "novel_three_act"
    assert payload["lint_enabled"] is True

    monkeypatch.setattr(service, "feature_on", lambda s, key: False)
    from webapp.routers import outline_lint as router

    monkeypatch.setattr(router, "_check_project_access", lambda pid, user: None)
    monkeypatch.setattr(router, "_find_project", lambda pid: store)
    with pytest.raises(HTTPException) as exc:
        router.outline_templates("p1", USER)
    assert exc.value.status_code == 404


def test_router_passes_through_when_enabled(tmp_path, monkeypatch):
    store = _store(tmp_path, outline_genre_templates=True, outline_lint=True)
    from webapp.routers import outline_lint as router

    monkeypatch.setattr(service, "feature_on", lambda s, key: True)
    monkeypatch.setattr(router, "_check_project_access", lambda pid, user: None)
    monkeypatch.setattr(router, "_find_project", lambda pid: store)
    monkeypatch.setattr(router.service, "run_lint", lambda s, force=False: {"ok": True})
    data = router.outline_lint_run("p1", None, USER)
    assert data == {"ok": True}


def test_semantic_skipped_when_rules_enough():
    outline = _outline(5)
    for chapter in outline.chapters:
        chapter.function = "铺垫"
        chapter.tag = "日常"
    outline.volumes = [Volume(no=1, start_ch=5, end_ch=1)]
    world = World(foreshadowing=[ForeshadowItem(name="密令", buried_ch=1, reveal_ch=0)])
    called = {"n": 0}

    class FakeLLM:
        def chat_json(self, *args, **kwargs):
            called["n"] += 1
            return {"issues": []}

    result = outline_lint.collect_issues(outline, world, llm=FakeLLM())
    assert called["n"] == 0
    assert result["semantic_skipped"] is True
