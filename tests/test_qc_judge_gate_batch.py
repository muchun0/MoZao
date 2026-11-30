# -*- coding: utf-8 -*-
"""REQ-qc-judge-gate-batch：评委重试 / 主观项不阻断 / 事件重复确定性删除 / 字数默认值。

覆盖：
- JSON 评委解析失败 → 按精简指令重试一次；两次都坏 → 报失败而不是静默通过；
- 读者主观项（爽点闭环）大改 → 降为中改、不阻断 passed；人物一致性仍阻断；
- 事件重复 LLM 改写失败时，确定性删除「后一版」段落，并受字数/次数双验收约束；
- 单章字数默认值 3000。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig                        # noqa: E402
from novel_gen.pipeline.quality import QualityChecker            # noqa: E402
from novel_gen.store.project import ProjectStore                 # noqa: E402


class FakeLLM:
    """按脚本顺序返回 chat 结果的假客户端（记录每次调用参数）。"""

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def chat(self, system, user, **kw):
        self.calls.append({"system": system, "user": user, **kw})
        return self.responses.pop(0) if self.responses else ""


@pytest.fixture
def store(tmp_path):
    cfg = NovelConfig(title="评委门禁测试", chapter_words=300, total_words=1000)
    return ProjectStore.create(tmp_path / "judge", cfg)


_GOOD_READER_JSON = (
    '{"issues":[{"type":"爽点闭环","detail":"主角救人后没有情绪释放","level":"大改",'
    '"suggestion":"补一句情绪出口"}],"追更欲":3}'
)


# ---------- P0-1 评委重试 ----------

@pytest.mark.p1
def test_reader_judge_retries_once_on_bad_json(store):
    llm = FakeLLM(["这不是 JSON，只是一段解释", _GOOD_READER_JSON])
    qc = QualityChecker(store.load_config(), llm, store)
    issues, hook, err = qc._reader_llm_check(1, "雨夜", "", "正文" * 50)

    assert err == ""
    assert len(issues) == 1 and issues[0]["type"] == "读者-爽点闭环"
    assert hook == 3
    assert len(llm.calls) == 2
    # 重试那次必须带精简指令、temperature=0、预算放大
    retry = llm.calls[1]
    assert "重试探针" in retry["user"]
    assert retry["temperature"] == 0.0
    assert retry["max_tokens"] > llm.calls[0]["max_tokens"]


@pytest.mark.p1
def test_reader_judge_reports_failure_after_two_bad_outputs(store):
    llm = FakeLLM(["坏输出", "还是坏输出"])
    qc = QualityChecker(store.load_config(), llm, store)
    issues, hook, err = qc._reader_llm_check(1, "雨夜", "", "正文" * 50)

    assert issues == [] and hook is None
    assert "无法解析" in err          # 必须显式失败，不能静默当"零问题通过"
    assert len(llm.calls) == 2


@pytest.mark.p1
def test_consistency_judge_retries_on_bad_json(store):
    """截断/夹带解释的不可解析输出 → 重试一次后拿到合法数组。"""
    llm = FakeLLM(["这是解释文字，不是 JSON", '{"contradictions":[]}'])
    qc = QualityChecker(store.load_config(), llm, store)
    issues, delta, attempted, err = qc._check_consistency(1, "正文" * 50)

    assert attempted is True and err == ""
    assert issues == [] and delta == 0
    assert len(llm.calls) == 2


@pytest.mark.p1
def test_consistency_judge_keeps_retry_budget_under_control(store):
    """重试只发 1 次：两次都不可解析就报失败，不无限追加调用。"""
    llm = FakeLLM(["坏输出一", "坏输出二"])
    qc = QualityChecker(store.load_config(), llm, store)
    issues, _delta, attempted, err = qc._check_consistency(1, "正文" * 50)

    assert attempted is True and "缺少 contradictions" in err
    assert len(llm.calls) == 2


# ---------- P0-2 主观项不阻断 ----------

@pytest.mark.p1
def test_subjective_reader_big_issue_does_not_block(store):
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    issues = [{"type": "读者-爽点闭环", "detail": "余韵不足", "level": "大改",
               "dimension": "reader", "source": "llm:reader"}]
    passed, uniq, _score = qc._finalize_issues(issues, 100)

    assert passed is True
    assert uniq[0]["level"] == "中改"
    assert uniq[0]["non_blocking"] is True


@pytest.mark.p1
def test_factual_reader_issue_still_blocks(store):
    """人物一致性是事实冲突，不能因为'读者维度'就放过。"""
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    issues = [{"type": "读者-人物一致性", "detail": "设定哑巴却能说话", "level": "大改",
               "dimension": "reader", "source": "llm:reader"}]
    passed, uniq, _score = qc._finalize_issues(issues, 100)

    assert passed is False
    assert uniq[0]["level"] == "大改"


@pytest.mark.p1
def test_consistency_issue_still_blocks(store):
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    issues = [{"type": "自相矛盾-事件重复", "detail": "同一救人写两遍", "level": "大改",
               "dimension": "consistency", "source": "llm:consistency"}]
    passed, _uniq, _score = qc._finalize_issues(issues, 100)

    assert passed is False


@pytest.mark.p1
def test_medium_level_never_blocks(store):
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    issues = [{"type": "读者-代入感", "detail": "情绪平淡", "level": "中改",
               "dimension": "reader"}]
    passed, _uniq, _score = qc._finalize_issues(issues, 100)

    assert passed is True


# ---------- P1 事件重复确定性删除 ----------

_ACT = "他把茶碗接住按在桌上"
_P1 = "贺枭的巴掌落在桌上，茶碗跳起来滚到桌角。" + _ACT + "，放回原处坐下去。"
_P2 = "外面雨声很密，屋檐下的水线一条条往下垂，灯影在墙上晃了一晃。"
_P3 = "贺枭又一次拍桌。" + _ACT + "，手背青筋跳了一下。"

_DUP_ISSUE = {
    "type": "自相矛盾-事件重复",
    "detail": f"前一处：{_ACT}。后一处：{_ACT}。",
    "level": "大改",
    "source": "llm:consistency",
    "dimension": "consistency",
}


@pytest.mark.p1
def test_drop_duplicate_span_removes_later_paragraph(store):
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    content = "\n\n".join([_P1, _P2, _P3])
    fixed, why = qc._drop_duplicate_span(content, _DUP_ISSUE)

    assert fixed != content
    assert "手背青筋" not in fixed            # 后一版段落被删掉
    assert _ACT in fixed                     # 前一版保留
    assert len(fixed) >= len(content) * 0.6


@pytest.mark.p1
def test_drop_duplicate_span_keeps_content_when_segment_too_long(store):
    """后一版占了半章以上 → 视为定位错误，保留原文。"""
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    big_later = _ACT + "，" + "他站着没动，心里把这句话翻来覆去想了很久。" * 6
    content = "\n\n".join([_ACT + "。", big_later])
    fixed, why = qc._drop_duplicate_span(content, _DUP_ISSUE)

    assert fixed == content
    assert "过长" in why


@pytest.mark.p1
def test_drop_duplicate_span_keeps_content_without_citation(store):
    qc = QualityChecker(store.load_config(), FakeLLM([]), store)
    content = "\n\n".join([_P1, _P2])
    fixed, why = qc._drop_duplicate_span(
        content, {**_DUP_ISSUE, "detail": "同一事件写了两遍，但没给引文"})

    assert fixed == content


# ---------- P2 字数默认值 ----------

@pytest.mark.p1
def test_default_chapter_words_is_3000():
    assert NovelConfig(title="默认值").chapter_words == 3000
