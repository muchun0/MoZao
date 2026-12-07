# -*- coding: utf-8 -*-
"""R38 体裁模板：加载、schema 校验、章功能填充与生成接线。"""
from __future__ import annotations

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
from novel_gen.store.schemas import ChapterPlan, Outline


@pytest.fixture(autouse=True)
def _reset_template_cache():
    outline_genre.reset_cache()
    yield
    outline_genre.reset_cache()


def _outline(count: int = 6) -> Outline:
    return Outline(
        title="测试书",
        intro="简介",
        chapters=[
            ChapterPlan(no=i, title=f"第{i}章", goal=f"目标{i}", tag="高潮" if i == count else "冲突")
            for i in range(1, count + 1)
        ],
    )


def test_templates_cover_required_genres():
    templates = outline_genre.load_templates()
    required = {
        "novel_three_act", "novel_qi_cheng_zhuan_he", "novel_hero_journey",
        "nonfiction_pyramid", "nonfiction_golden_circle", "copy_aida", "general_four_step",
    }
    assert required.issubset(templates.keys())
    assert outline_genre.function_enum() == ("铺垫", "冲突", "升级", "反转", "收束", "过渡")


def test_schema_mismatch_is_rejected():
    enum = outline_genre.function_enum()
    bad = {
        "label": "坏模板",
        "applies_to": ["novel"],
        "levels": ["chapter"],
        "chapter_fields": ["title", "unknown_field", "function"],
        "beats": [{"vol": 1, "ratio": 1.0, "name": "全文", "function": "铺垫"}],
    }
    with pytest.raises(outline_genre.TemplateError):
        outline_genre._validate_template("bad_template", bad, enum)


def test_unknown_template_rejected():
    with pytest.raises(outline_genre.TemplateError):
        outline_genre.get_template("not_exists")


def test_apply_template_fills_function_without_overwrite():
    outline = _outline(6)
    outline.chapters[0].function = "反转"  # 已有功能不覆盖
    tpl = outline_genre.get_template("novel_three_act")
    filled = outline_genre.apply_template(outline, tpl)
    assert filled == 5
    assert outline.chapters[0].function == "反转"
    for chapter in outline.chapters:
        assert chapter.function in outline_genre.function_enum()


def test_function_fallback_by_position():
    tpl = outline_genre.get_template("novel_three_act")
    enum = outline_genre.function_enum()
    first = outline_genre.function_for_position(1, 10, tpl["beats"], enum)
    last = outline_genre.function_for_position(10, 10, tpl["beats"], enum)
    assert first == "铺垫"
    assert last == "收束"


def test_outline_generator_applies_template(tmp_path):
    cfg = NovelConfig(title="模板书", genre="玄幻",
                      total_words=8000, chapter_words=2000)
    store = ProjectStore.create(tmp_path / "p", cfg)
    llm = MagicMock()
    llm.chat_json.return_value = {
        "title": "模板书",
        "intro": "简介",
        "core_conflict": "冲突",
        "main_line": "主线",
        "volumes": [{"no": 1, "name": "第一卷", "start_ch": 1, "end_ch": 4}],
        "chapters": [
            {"no": i, "title": f"第{i}章", "goal": f"目标{i}",
             "core_event": f"事件{i}", "conflict": f"冲突{i}",
             "character_moves": "主角行动", "foreshadowing": "无",
             "emotion": "爽点" if i == 3 else "悬念", "tag": "高潮" if i == 4 else "冲突"}
            for i in range(1, 5)
        ],
    }
    outline = OutlineGenerator(cfg, llm, store).run(
        None, silent=True, outline_template="novel_three_act")
    assert len(outline.chapters) == 4
    assert all(c.function in outline_genre.function_enum() for c in outline.chapters)
    # 模板提示块确实进入了大纲生成提示词
    _, user = llm.chat_json.call_args.args[:2]
    assert "【结构模板】三幕式" in user


def test_guard_outline_template_whitelist_and_switch(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from webapp import generate_service
    import webapp.config_overrides as overrides

    monkeypatch.setattr(overrides, "apply_global_overrides", lambda cfg: None)
    on_store = ProjectStore.create(
        tmp_path / "on", NovelConfig(title="开", outline_genre_templates=True))
    assert generate_service.guard_outline_template(
        on_store, "architect.outline", "novel_three_act") == "novel_three_act"
    with pytest.raises(HTTPException) as exc:
        generate_service.guard_outline_template(on_store, "architect.outline", "bogus")
    assert exc.value.status_code == 400

    off_store = ProjectStore.create(
        tmp_path / "off", NovelConfig(title="关", outline_genre_templates=False))
    assert generate_service.guard_outline_template(
        off_store, "architect.outline", "novel_three_act") == ""
    # 非大纲 agent 不接受模板参数
    assert generate_service.guard_outline_template(
        on_store, "writer.chapter", "novel_three_act") == ""


def test_empty_template_keeps_prompt_unchanged(tmp_path):
    cfg = NovelConfig(title="无模板书", genre="玄幻",
                      total_words=4000, chapter_words=2000)
    store = ProjectStore.create(tmp_path / "q", cfg)
    llm = MagicMock()
    llm.chat_json.return_value = {
        "title": "无模板书", "intro": "简介",
        "chapters": [{"no": 1, "title": "第1章", "goal": "目标1"},
                     {"no": 2, "title": "第2章", "goal": "目标2"}],
    }
    outline = OutlineGenerator(cfg, llm, store).run(None, silent=True)
    assert all(not c.function for c in outline.chapters)
    _, user = llm.chat_json.call_args.args[:2]
    assert "【结构模板】" not in user
