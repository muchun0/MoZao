# -*- coding: utf-8 -*-
"""REQ-质检标点口径修复：半角省略号收尾 / 纯标点分隔行（P1）。

覆盖：
- `......` 收尾不再判"疑似截断"，单个 "." 仍不放行（防 3.5/Mr. 误判）；
- `...........` 纯标点行不再算作"多稿拼接"的短促收尾标记；
- 真正的中途截断、真正的短句重复仍能检出（防放宽导致漏检）。
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig                       # noqa: E402
from novel_gen.pipeline.quality import QualityChecker          # noqa: E402
from novel_gen.pipeline.quality.constants import (             # noqa: E402
    _ELLIPSIS_TAIL, _PUNCT_ONLY_LINE,
)
from novel_gen.store.project import ProjectStore               # noqa: E402


@pytest.fixture
def store(tmp_path):
    cfg = NovelConfig(title="标点口径测试", chapter_words=300, total_words=1000)
    return ProjectStore.create(tmp_path / "punct", cfg)


def _qc(store):
    llm = MagicMock()
    llm.chat.return_value = ""       # 所有 LLM 评委解析失败 → 只留确定性规则
    return QualityChecker(store.load_config(), llm, store)


# ---------- 正负样本 ----------

_SEP = "..........."                # 网文分场景分隔符（正落在 8~16 字短行区间）

_BODY_WITH_SEPS = "\n".join([
    "雨落在青石板上，许七安把伞收了，抖了抖水。",
    _SEP,
    "巷子尽头有家面摊，老板正低头剁葱，刀声一下一下。",
    _SEP,
    "他坐了下来，要了一碗素面，没急着吃，先看街对面的灯。",
    _SEP,
    "灯下站着个人，穿黑衫，脸藏在阴影里，很久没有动。",
    "许七安把筷子放下，手按在刀柄上，问了一句：谁？",
    "那人抬起头，笑了笑，说，路过。",
    "雨声忽然大了。",
]) + "\n......"                     # 章节留白，半角点串收尾


_TRUNCATED = "\n".join([
    "雨落在青石板上，许七安把伞收了，抖了抖水。",
    "巷子尽头有家面摊，老板正低头剁葱，刀声一下一下。",
    "他坐了下来，要了一碗素面，没急着吃，先看街对面的灯。",
    "灯下站着个人，穿黑衫，脸藏在阴影里，很久没有动，于是他就",
])                                  # 停在句中，真截断


# ---------- 单元：收尾判定 ----------

@pytest.mark.p1
def test_halfwidth_ellipsis_is_terminal():
    """半角点串收尾视为完整（真人网文常规写法）。"""
    assert _ELLIPSIS_TAIL.search("他推开门......")
    assert _ELLIPSIS_TAIL.search("......")          # 整行点串
    assert not _ELLIPSIS_TAIL.search("3.5")          # 单个点不算
    assert not _ELLIPSIS_TAIL.search("他说，")


@pytest.mark.p1
def test_punct_only_line_regex():
    assert _PUNCT_ONLY_LINE.match("...........")
    assert _PUNCT_ONLY_LINE.match("—— — ——")
    assert not _PUNCT_ONLY_LINE.match("许七安笑了。")
    assert not _PUNCT_ONLY_LINE.match("...他说")


@pytest.mark.p1
def test_ending_issues_accepts_ellipsis(store):
    qc = _qc(store)
    assert qc._ending_issues("他推开门，风灌进来......") == []
    assert qc._ending_issues("他推开门，风灌进来…") == []
    assert qc._ending_issues("他推开门，风灌进来。") == []


@pytest.mark.p1
def test_ending_issues_still_catches_truncation(store):
    qc = _qc(store)
    issues = qc._ending_issues(_TRUNCATED)
    assert len(issues) == 1
    assert issues[0]["type"] == "结构-正文未完整收尾（疑似截断）"
    assert issues[0]["level"] == "大改"
    # 单个点收尾不放行（避免把英语句点当完整收尾）
    assert len(qc._ending_issues("他说 Mr.")) == 1


# ---------- 单元：多稿拼接标记 ----------

@pytest.mark.p1
def test_draft_markers_ignore_punct_only_lines():
    body = f"A段。\n{_SEP}\nB段。\n{_SEP}\nC段。\n{_SEP}\nD段。"
    assert QualityChecker._draft_markers(body, min_count=3) == {}


@pytest.mark.p1
def test_draft_markers_keep_real_repeat():
    """真短句跨大跨度重复 3 次，仍应识别为分界标记（不放宽真信号）。"""
    line = "许七安笑了，把手按在刀柄上。"                  # 14 字，落在 8~16 区间
    filler = "这是一段用来拉开字距的正常叙述。" * 20      # ≈340 字 > _SALVAGE_SPREAD
    body = f"{line}\n{filler}\n{line}\n{filler}\n{line}"
    markers = QualityChecker._draft_markers(body, min_count=3)
    assert line in markers


# ---------- 集成：整章 check ----------

@pytest.mark.p1
def test_check_passes_human_style_chapter(store):
    """点串分隔 + 点串收尾的真人风格章节：两条大改规则都不应触发。"""
    qc = _qc(store)
    r = qc.check(1, "雨夜面摊", "", _BODY_WITH_SEPS)
    types = {it["type"] for it in r["issues"]}
    assert "结构-正文未完整收尾（疑似截断）" not in types
    assert "结构-章内大量自重复（疑似多稿拼接）" not in types
    assert r["passed"] is True


@pytest.mark.p1
def test_check_blocks_truncated_chapter(store):
    qc = _qc(store)
    r = qc.check(1, "雨夜面摊", "", _TRUNCATED)
    types = {it["type"] for it in r["issues"]}
    assert "结构-正文未完整收尾（疑似截断）" in types
    assert r["passed"] is False
