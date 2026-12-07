# -*- coding: utf-8 -*-
"""R36 分层润色与选句批注核销专项测试。

覆盖 REQ/TECH 验收门：
- 三档差异分类器（L1 同义改写必须越界）；
- 规则检查位置准确、零 LLM；
- 选句只改选中区间、区间外逐字不变；
- accept/reject 幂等、apply 只加 1 版且可回退、apply 幂等；
- 退回后同章不再重复提出；
- 开关关闭新接口 404；
- 定向压缩 / AI 痕迹报告可定位。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.pipeline.polish import constants as C
from novel_gen.pipeline.polish import rules
from novel_gen.pipeline.polish.session import (
    PolishError,
    apply_session,
    build_draft,
    clear_active,
    is_rejected,
    load_rejected,
    load_session,
    record_rejection,
)
from novel_gen.pipeline.polish.tiers import classify_change
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter
from webapp import polish_service

PID = "p-polish"

CONTENT = "开头句子。他笑了了。中间句子。她说,这很好。结尾句子。"


class FakeLLM:
    """固定返回一次 JSON；记录调用次数。"""

    def __init__(self, payload: str):
        self.payload = payload
        self.calls = 0

    def chat(self, system, user, **kwargs):
        self.calls += 1
        return self.payload


def _l2_payload() -> str:
    return (
        '{"items":['
        '{"original":"他笑了了。","suggested":"他笑了。","reason":"去掉重复字"},'
        '{"original":"她说,这很好。","suggested":"她说，这很好。","reason":"全角标点"},'
        '{"original":"中间句子。","suggested":"过渡段落。","reason":"改写"}'
        ']}'
    )


@pytest.fixture
def store(tmp_path):
    cfg = NovelConfig(title="润色测试", total_words=10000, chapter_words=2000)
    st = ProjectStore.create(tmp_path / PID, cfg)
    st.save_chapter(Chapter(no=1, title="第1章", content=CONTENT))
    return st


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    """不连 MySQL 读全局覆盖；计费替换为本地桩。"""
    monkeypatch.setattr(polish_service, "apply_global_overrides", lambda cfg: None)
    monkeypatch.setattr(polish_service, "_settle_billing_mode", lambda store: "platform")
    monkeypatch.setattr(polish_service, "settle_product",
                        lambda *a, **k: {"charged": 0.0, "entry": "polish:test:v1"})
    # 默认只测模型层；规则层单独用 rules 用例覆盖
    monkeypatch.setattr(polish_service, "_rule_check_on", lambda store: False)


def _enable(store, rule_check: bool = False):
    cfg = store.load_config()
    cfg.polish_tiers = True
    cfg.polish_rule_check = rule_check
    store.save_config(cfg)


# ---------- 差异分类器 ----------

@pytest.mark.p0
def test_l1_rejects_synonym_rewrite():
    verdict = classify_change("他忽然笑了", "他猛地笑了", "L1")
    assert verdict["out_of_tier"] is True
    assert verdict["allowed"] is False


@pytest.mark.p0
def test_l1_allows_punctuation_and_typo():
    assert classify_change("他说,好", "他说，好", "L1")["allowed"] is True
    assert classify_change("他在次出发", "他再次出发", "L1")["allowed"] is True
    assert classify_change("笑了了。", "笑了。", "L1")["allowed"] is True


@pytest.mark.p0
def test_l2_blocks_information_loss():
    verdict = classify_change("他拿了 3 枚灵石", "他拿了灵石", "L2")
    assert verdict["out_of_tier"] is True
    ok = classify_change("他拿了 3 枚灵石", "他握有 3 枚灵石", "L2")
    assert ok["allowed"] is True


# ---------- 规则层 ----------

@pytest.mark.p0
def test_rules_positions_match_content():
    items = rules.scan_rules(CONTENT)
    assert items, "应检出确定性规则问题"
    subtypes = {it["subtype"] for it in items}
    assert "duplicate" in subtypes and "punctuation" in subtypes
    for it in items:
        s, e = it["span"]
        assert CONTENT[s:e] == it["original"], f"区间与原文不一致: {it}"


@pytest.mark.p1
def test_ai_report_has_locatable_spans():
    text = ("他愤怒地看着前方，心里充满震惊与无奈。然而他因此明白，事实上这一切都值得注意。\n"
            + "他走了。他走了。他走了。")
    report = rules.build_report(text)
    assert report["ai_taste"]["score"] <= 100
    for hit in report["repetition"]["items"]:
        assert hit["count"] >= 2
        for s, e in hit["spans"]:
            assert 0 <= s < e <= len(text)
    for hit in report["ai_taste"]["items"]:
        s, e = hit["span"]
        assert 0 <= s < e <= len(text)


# ---------- 拒绝清单单写入口 ----------

@pytest.mark.p0
def test_rejected_json_single_writer_idempotent(store):
    record_rejection(store, chapter_no=1, original="他笑了了。", kind="expression",
                     scope="polish", reason="不改")
    record_rejection(store, chapter_no=1, original="他笑了了。", kind="expression",
                     scope="polish", reason="重复退回")
    items = load_rejected(store)
    assert len([x for x in items if x["scope"] == "polish"]) == 1
    assert is_rejected(store, 1, "他笑了了。", "expression") is True
    # R40 通过同一函数追加一致性 scope，不影响 polish 过滤
    record_rejection(store, chapter_no=1, original="证据片段", kind="consistency",
                     scope="consistency")
    assert is_rejected(store, 1, "证据片段", "consistency", scope="consistency") is True
    assert is_rejected(store, 1, "证据片段", "consistency", scope="polish") is False


# ---------- 草稿只改选中区间 ----------

@pytest.mark.p0
def test_build_draft_only_changes_spans(store):
    a_start = CONTENT.index("他笑了了。")
    b_start = CONTENT.index("她说,这很好。")
    items = [
        {"status": "accepted", "actionable": True, "span": [a_start, a_start + len("他笑了了。")],
         "original": "他笑了了。", "suggested": "他笑了。"},
        {"status": "accepted", "actionable": True, "span": [b_start, b_start + len("她说,这很好。")],
         "original": "她说,这很好。", "suggested": "她说，这很好。"},
        {"status": "rejected", "actionable": True, "span": [CONTENT.index("中间句子。"),
                                                            CONTENT.index("中间句子。") + 5],
         "original": "中间句子。", "suggested": "过渡段落。"},
    ]
    draft = build_draft(CONTENT, items)
    expected = CONTENT.replace("他笑了了。", "他笑了。").replace("她说,这很好。", "她说，这很好。")
    assert draft == expected
    # 区间外逐字不变
    assert draft.startswith("开头句子。")
    assert draft.endswith("结尾句子。")
    assert "中间句子。" in draft  # 被退回的条目未应用


# ---------- 会话端到端（服务层） ----------

@pytest.mark.p0
def test_session_accept_reject_apply_rollback(store):
    """mock 冒烟：建章 → 规则检查 → L2 润色 → 接受 2/退回 1 → apply → +1 版 → 回退。"""
    _enable(store, rule_check=False)
    # 规则检查：零模型调用，位置可校验
    rules_res = polish_service.rules_check(store, 1)
    assert rules_res["count"] >= 1
    assert all(CONTENT[s:e] == it["original"]
               for it in rules_res["items"] for s, e in [it["span"]])

    llm = FakeLLM(_l2_payload())
    session = polish_service.create_polish_session(store, 1, "L2", llm=llm)
    assert session["status"] == "open" and len(session["items"]) == 3
    assert llm.calls == 1

    iids = [it["iid"] for it in session["items"]]
    # 接受 2 条（幂等：重复接受不重复递增）
    r1 = polish_service.accept(store, session["session_id"], iids[0])
    r2 = polish_service.accept(store, session["session_id"], iids[1])
    r3 = polish_service.accept(store, session["session_id"], iids[1])
    assert r2["draft_rev"] == r3["draft_rev"] == 2
    assert r1["draft_rev"] == 1
    # 退回 1 条（幂等）
    polish_service.reject(store, session["session_id"], iids[2], "不需要")
    polish_service.reject(store, session["session_id"], iids[2], "再次退回")
    assert is_rejected(store, 1, "中间句子。", "expression") is True

    expected = CONTENT.replace("他笑了了。", "他笑了。").replace("她说,这很好。", "她说，这很好。")
    # apply：只产生一个版本
    res = polish_service.apply(store, session["session_id"])
    assert res["applied_version"] == 2
    assert store.load_chapter(1).content == expected
    versions = store.list_versions(1)
    assert [v["v"] for v in versions] == [1, 2]
    assert versions[-1]["source"] == "polish"

    # apply 幂等：不新增版本
    res2 = polish_service.apply(store, session["session_id"])
    assert res2["applied_version"] == 2
    assert [v["v"] for v in store.list_versions(1)] == [1, 2]

    # 可回退到上一版
    assert store.select_version(1, 1).content == CONTENT


@pytest.mark.p0
def test_rejected_not_repeated_in_next_session(store):
    _enable(store, rule_check=False)
    session = polish_service.create_polish_session(store, 1, "L2", llm=FakeLLM(_l2_payload()))
    iids = [it["iid"] for it in session["items"]]
    polish_service.reject(store, session["session_id"], iids[2], "不需要")
    polish_service.apply(store, session["session_id"])  # 结束会话占用

    # 同一批建议再次生成：被退回的那条应被过滤
    session2 = polish_service.create_polish_session(store, 1, "L2", llm=FakeLLM(_l2_payload()))
    originals = [it["original"] for it in session2["items"]]
    assert "中间句子。" not in originals
    assert len(originals) == 2


@pytest.mark.p0
def test_apply_stale_base_409(store):
    _enable(store, rule_check=False)
    session = polish_service.create_polish_session(store, 1, "L2", llm=FakeLLM(_l2_payload()))
    polish_service.accept(store, session["session_id"], session["items"][0]["iid"])
    # 正文被另一处改动（新增版本）
    store.save_chapter(Chapter(no=1, title="第1章", content=CONTENT + "外部修改。"), source="user")
    with pytest.raises(Exception) as exc:
        polish_service.apply(store, session["session_id"])
    assert getattr(exc.value, "status_code", None) == 409


@pytest.mark.p0
def test_polish_disabled_returns_404(store):
    from webapp.routers import projects_polish as pp
    _check = pp._check_project_access
    try:
        pp._check_project_access = lambda pid, user: None
        pp._find_project = lambda pid: store
        with pytest.raises(HTTPException) as exc:
            pp.create_polish(store.dir.name, 1, {"tier": "L2"}, user={"id": 1})
        assert exc.value.status_code == 404
    finally:
        pp._check_project_access = _check


@pytest.mark.p1
def test_rules_check_route_when_enabled(store):
    from webapp.routers import projects_polish as pp
    _enable(store, rule_check=True)
    old_access, old_find = pp._check_project_access, pp._find_project
    try:
        pp._check_project_access = lambda pid, user: None
        pp._find_project = lambda pid: store
        res = pp.polish_rules_check(store.dir.name, 1, {}, user={"id": 1})
        assert res["count"] >= 1 and res["elapsed_ms"] >= 0
        assert all("span" in it for it in res["items"])
    finally:
        pp._check_project_access, pp._find_project = old_access, old_find


@pytest.mark.p1
def test_compress_session_info_points(store):
    _enable(store, rule_check=False)
    payload = '{"suggested":"他笑了笑。","reason":"精简"}'
    session = polish_service.create_special_session(
        store, 1, mode="compress", scope={"type": "span", "start": CONTENT.index("他笑了了。"),
                                          "end": CONTENT.index("他笑了了。") + 5},
        target_chars=4, llm=FakeLLM(payload))
    assert session["kind"] == "compress"
    item = session["items"][0]
    assert item["kind"] == "compress"
    assert item["info_points_before"] >= item["info_points_after"] >= 0
    assert session["scope"]["type"] == "span"
