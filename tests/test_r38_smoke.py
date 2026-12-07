# -*- coding: utf-8 -*-
"""R38 mock 冒烟：选模板 → 生成大纲（含 function）→ 节奏视图 → lint → ignore → apply 候选。"""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.pipeline import outline_genre
from novel_gen.pipeline.outline_generators import OutlineGenerator
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import ForeshadowItem, World
from webapp import outline_lint_service as service


@pytest.fixture(autouse=True)
def _reset_template_cache():
    outline_genre.reset_cache()
    yield
    outline_genre.reset_cache()


def _mock_llm() -> MagicMock:
    llm = MagicMock()
    llm.chat_json.return_value = {
        "title": "冒烟书",
        "intro": "简介",
        "core_conflict": "核心冲突",
        "main_line": "主线",
        "volumes": [{"no": 1, "name": "第一卷", "start_ch": 1, "end_ch": 6}],
        "chapters": [
            {"no": i, "title": f"第{i}章", "goal": f"目标{i}",
             "core_event": f"事件{i}", "conflict": f"冲突{i}",
             "character_moves": "主角行动", "foreshadowing": "无",
             "emotion": "爽" if i in (1, 6) else "平淡",
             "tag": "爽点" if i in (1, 6) else "过渡"}
            for i in range(1, 7)
        ],
    }
    return llm


def test_r38_mock_smoke(tmp_path, monkeypatch):
    cfg = NovelConfig(title="冒烟书", genre="玄幻", total_words=12000,
                      chapter_words=2000, outline_genre_templates=True, outline_lint=True)
    store = ProjectStore.create(tmp_path / "p", cfg)

    # 1) 选模板生成大纲：每章必须有 function
    outline = OutlineGenerator(cfg, _mock_llm(), store).run(
        None, silent=True, outline_template="novel_hero_journey")
    assert len(outline.chapters) == 6
    assert all(c.function in outline_genre.function_enum() for c in outline.chapters)

    # 2) 伏笔只埋不收 → lint 必有规则问题
    store.save_world(World(foreshadowing=[
        ForeshadowItem(name="残卷", content="半张残卷", buried_ch=2, reveal_ch=0),
    ]))

    # 3) 节奏视图：第 2–5 章无爽点，标红区间
    pacing = service.pacing_payload(store)
    assert pacing["has_pacing"] is True
    assert any(g["from"] == 2 and g["to"] == 5 for g in pacing["gaps"])

    # 4) lint
    monkeypatch.setattr(service, "_default_llm", lambda s: None)
    lint = service.run_lint(store)
    assert lint["issues"]
    assert any(i["kind"] == "foreshadow_unresolved" for i in lint["issues"])
    issue = next(i for i in lint["issues"] if i["kind"] == "foreshadow_unresolved")

    # 5) ignore 后同版本复检不再提示（仍返回但标记 ignored）
    service.ignore_issue(store, issue["iid"], "后续卷再回收")
    again = service.run_lint(store)
    assert again["cached"] is True
    assert next(i for i in again["issues"] if i["iid"] == issue["iid"])["ignored"] is True

    # 6) apply 只生成候选，不覆盖当前大纲
    before = store.outline_path().read_text(encoding="utf-8")

    class FakeEditor:
        def revise_candidates(self, cfg, base, review, research_block, n=1):
            revised = copy.deepcopy(base)
            revised.chapters[1].foreshadowing = "第2章埋下残卷，第5章回收"
            return [revised]

    class FakePipeline:
        cfg = store.load_config()
        editor = FakeEditor()

    monkeypatch.setattr(service, "_pipeline_for", lambda s: FakePipeline())
    out = service.apply_issue(store, issue["iid"])
    assert out["applied"] is False
    assert len(store.load_outline_candidates()) == 1
    assert store.outline_path().read_text(encoding="utf-8") == before
