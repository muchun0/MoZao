# -*- coding: utf-8 -*-
"""R35 选题方案与价值验证专项测试。

覆盖：方案卡字段齐全 / 立意判重 / propose 不计费与限频 / 单卡重生成只换一张 /
越权 403 / 可行性验证有样本溯源与无样本降级 / 落地建书幂等（重复提交只建一个）/
开关关闭 404 / DB 层参数化读写。默认用假 LLM + 内存 DB，不依赖真实模型。
"""
from __future__ import annotations

import copy
import json
import sys
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import TOPIC_DAILY_LIMIT
from novel_gen.llm.base import LLMError
from novel_gen.pipeline import topic as tp
from webapp import core_topic
from webapp.routers import topics as topics_router


# ---------- 假数据 ----------

def _card(title: str, conflict: str | None = None) -> dict:
    conflict = conflict or f"{title}的核心冲突：主角必须在两难中做出选择"
    return {
        "title": title,
        "logline": f"{title}：一句话梗概",
        "core_conflict": conflict,
        "highlights": [f"{title}看点一", f"{title}看点二"],
        "audience": "男频读者",
        "differentiation": f"{title}的差异化定位",
        "opening_hook": f"{title}的开篇钩子",
    }


class FakeLLM:
    """按顺序返回预设 JSON；可模拟调用失败。"""

    def __init__(self, *payloads, fail: bool = False):
        self.payloads = list(payloads)
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    def chat_json(self, system, user, **kwargs):
        self.calls.append((system, user))
        if self.fail:
            raise LLMError("boom", code="E_API_ERROR")
        if not self.payloads:
            return {}
        item = self.payloads.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def fakedb(monkeypatch):
    """内存版 topic_proposals 数据层（不改 MySQL）。"""
    state = {"proposals": {}, "today": 0, "teardowns": [], "used": []}

    def create_proposal(uid, seed_text, genre, audience, cards):
        pid = f"tp_t{len(state['proposals']) + 1}"
        state["proposals"][pid] = {
            "id": pid, "user_id": int(uid), "seed_text": seed_text,
            "genre": genre, "audience": audience,
            "cards": copy.deepcopy(cards), "status": "draft", "project_id": "",
        }
        state["today"] += 1
        return pid

    def get_proposal(pid):
        row = state["proposals"].get(pid)
        return copy.deepcopy(row) if row else None

    def list_proposals(uid, status=""):
        rows = [copy.deepcopy(r) for r in state["proposals"].values()
                if int(r["user_id"]) == int(uid) and (not status or r["status"] == status)]
        return rows

    def update_cards(pid, uid, cards):
        row = state["proposals"].get(pid)
        if not row or int(row["user_id"]) != int(uid) or row["status"] != "draft":
            return False
        row["cards"] = copy.deepcopy(cards)
        return True

    def mark_used(pid, uid, project_id):
        row = state["proposals"].get(pid)
        if not row or int(row["user_id"]) != int(uid) or row["status"] != "draft":
            return False
        row["status"] = "used"
        row["project_id"] = project_id
        state["used"].append(pid)
        return True

    def list_teardowns(genre="", q="", page=1, page_size=20):
        items = [t for t in state["teardowns"] if not genre or t["genre"] == genre]
        return {"total": len(items), "items": items[:page_size]}

    monkeypatch.setattr(core_topic.db, "create_proposal", create_proposal)
    monkeypatch.setattr(core_topic.db, "get_proposal", get_proposal)
    monkeypatch.setattr(core_topic.db, "list_proposals", list_proposals)
    monkeypatch.setattr(core_topic.db, "update_cards", update_cards)
    monkeypatch.setattr(core_topic.db, "mark_used", mark_used)
    monkeypatch.setattr(core_topic.db, "list_teardowns", list_teardowns)
    monkeypatch.setattr(core_topic.db, "count_created_today", lambda uid: state["today"])
    return state


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(core_topic, "topic_enabled", lambda: True)
    monkeypatch.setattr(core_topic, "_guard_user_input", lambda *a, **k: None)


def _use_llm(monkeypatch, llm):
    monkeypatch.setattr(core_topic, "_llm_for", lambda uid: llm)


def _proposal(fakedb, uid=1, cards=None, status="draft", project_id=""):
    pid = "tp_manual1"
    raw_cards = cards or [_card("方案甲"), _card("方案乙")]
    norm_cards = [c if "card_id" in c else tp.normalize_card(c, i)
                  for i, c in enumerate(raw_cards)]
    fakedb["proposals"][pid] = {
        "id": pid, "user_id": uid, "seed_text": "一句想法", "genre": "玄幻",
        "audience": "男频", "cards": copy.deepcopy(norm_cards),
        "status": status, "project_id": project_id,
    }
    return pid


# ---------- 纯逻辑 ----------

@pytest.mark.p1
def test_card_requires_all_fields_and_dedups_title():
    incomplete = _card("缺字段")
    incomplete.pop("opening_hook")
    assert tp.normalize_card(incomplete) is None
    cards = tp.parse_cards({"cards": [_card("甲"), _card("甲"), _card("乙")]})
    assert [c["title"] for c in cards] == ["甲", "乙"]
    assert cards[0]["card_id"] == "c1"


@pytest.mark.p1
def test_similarity_flags_near_duplicate():
    a = tp.normalize_card(_card("甲", "同一套核心冲突"))
    b = tp.normalize_card(_card("甲二", "同一套核心冲突"))
    cards = [a, b]
    assert tp.mark_similarity(cards) == 1
    assert cards[1]["similarity_flag"] is True


# ---------- propose ----------

@pytest.mark.p0
def test_propose_returns_full_cards_and_never_bills(fakedb, enabled, monkeypatch):
    import webapp.settle_ledger as ledger

    def _no_billing(*a, **k):
        raise AssertionError("选题不应进入计费链路")
    monkeypatch.setattr(ledger, "settle_product", _no_billing)

    llm = FakeLLM({"genre": "玄幻", "audience": "男频",
                   "cards": [
                       _card("废柴觉醒", "少年发现体内封印着上古魔尊，被迫与正道为敌"),
                       _card("宗门弃子", "被逐出师门的弟子带着禁术反攻山门"),
                       _card("系统绑定", "系统要求主角每章必须坑一个反派才能续命"),
                   ]})
    _use_llm(monkeypatch, llm)
    res = core_topic.propose({"id": 1}, {"seed_text": "废柴少年觉醒"})
    assert res["genre"] == "玄幻" and len(res["cards"]) == 3
    for card in res["cards"]:
        assert card["logline"] and card["core_conflict"] and card["opening_hook"]
        assert card["highlights"] and card["differentiation"] and card["audience"]
    assert fakedb["today"] == 1
    assert fakedb["proposals"][res["proposal_id"]]["status"] == "draft"
    assert len(llm.calls) == 1


@pytest.mark.p1
def test_propose_retries_once_when_cards_insufficient(fakedb, enabled, monkeypatch):
    llm = FakeLLM(
        {"cards": [_card("甲", "少年背负血海深仇，潜入敌国朝堂"),
                   _card("乙", "女将军重生回到灭门当夜")]},
        {"cards": [_card("甲", "少年背负血海深仇，潜入敌国朝堂"),
                   _card("乙", "女将军重生回到灭门当夜"),
                   _card("丙", "江湖骗子被迫冒充武林盟主"),
                   _card("丁", "废太子在边关养出十万铁骑")]},
    )
    _use_llm(monkeypatch, llm)
    res = core_topic.propose({"id": 1}, {"seed_text": "一句想法"})
    assert len(res["cards"]) >= tp.MIN_CARDS
    assert len(llm.calls) == 2


@pytest.mark.p1
def test_propose_adds_one_card_when_similarity_flagged(fakedb, enabled, monkeypatch):
    same = _card("甲", "完全相同的核心冲突")
    llm = FakeLLM(
        {"cards": [same, dict(same, title="甲二"), _card("丙"), _card("丁")]},
        {"card": _card("戊", "另一个完全不同的故事冲突")},
    )
    _use_llm(monkeypatch, llm)
    res = core_topic.propose({"id": 1}, {"seed_text": "一句想法"})
    assert len(llm.calls) == 2
    assert len(res["cards"]) <= tp.MAX_CARDS


@pytest.mark.p0
def test_propose_rate_limited_without_llm(fakedb, enabled, monkeypatch):
    fakedb["today"] = TOPIC_DAILY_LIMIT
    llm = FakeLLM({"cards": [_card("甲")]})
    _use_llm(monkeypatch, llm)
    with pytest.raises(core_topic.TopicError) as ei:
        core_topic.propose({"id": 1}, {"seed_text": "一句想法"})
    assert ei.value.status_code == 429
    assert llm.calls == []


@pytest.mark.p1
def test_propose_injects_teardown_samples_when_genre_given(fakedb, enabled, monkeypatch):
    fakedb["teardowns"] = [{"genre": "玄幻", "title": "爆款样本", "summary": "共性：快节奏"}]
    llm = FakeLLM({"cards": [_card("甲"), _card("乙"), _card("丙")]})
    _use_llm(monkeypatch, llm)
    core_topic.propose({"id": 1}, {"seed_text": "废柴觉醒", "genre": "玄幻"})
    assert "爆款样本" in llm.calls[0][1]


# ---------- expand / 越权 ----------

@pytest.mark.p1
def test_expand_replaces_only_target_card(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb)
    before = copy.deepcopy(fakedb["proposals"][pid]["cards"])
    llm = FakeLLM({"card": _card("全新方案", "完全不同的冲突走向")})
    _use_llm(monkeypatch, llm)
    res = core_topic.expand({"id": 1}, pid, {"card_id": before[0]["card_id"]})
    assert len(res["cards"]) == len(before)
    assert res["cards"][0]["title"] == "全新方案"
    assert res["cards"][1]["title"] == before[1]["title"]
    assert res["card"]["card_id"] == before[0]["card_id"]


@pytest.mark.p0
def test_other_user_proposal_forbidden(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb, uid=2)
    _use_llm(monkeypatch, FakeLLM({"card": _card("x")}))
    for call in (
        lambda: core_topic.expand({"id": 1}, pid, {"card_id": "c1"}),
        lambda: core_topic.validate({"id": 1}, pid, {"card_id": "c1"}),
        lambda: core_topic.create_project({"id": 1}, pid, {}),
    ):
        with pytest.raises(core_topic.TopicError) as ei:
            call()
        assert ei.value.status_code == 403


@pytest.mark.p0
def test_router_forbidden_maps_to_403(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb, uid=2)
    _use_llm(monkeypatch, FakeLLM({"card": _card("x")}))
    with pytest.raises(HTTPException) as ei:
        topics_router.topics_expand(pid, {"card_id": "c1"}, user={"id": 1})
    assert ei.value.status_code == 403


# ---------- validate ----------

@pytest.mark.p0
def test_validate_without_samples_degrades_without_error(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb)
    _use_llm(monkeypatch, FakeLLM(fail=True))
    res = core_topic.validate({"id": 1}, pid, {"card_id": "c1"})
    assert res["market"] is None and res["sources"] == []
    assert any("暂无同题材样本" in f for f in res["inference_flags"])


@pytest.mark.p1
def test_validate_with_samples_merges_source_titles(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb)
    fakedb["teardowns"] = [{"genre": "玄幻", "title": "爆款甲", "summary": "快节奏"},
                           {"genre": "玄幻", "title": "爆款乙", "summary": "强冲突"}]
    llm = FakeLLM({"market": "同题材已有若干部", "saturation": "高",
                   "strengths": ["设定新"], "blind_spots": ["开篇慢"],
                   "angle": "从反派视角切入", "sources": [], "inference_flags": []})
    _use_llm(monkeypatch, llm)
    res = core_topic.validate({"id": 1}, pid, {"card_id": "c1"})
    titles = {s["title"] for s in res["sources"]}
    assert {"爆款甲", "爆款乙"} <= titles
    assert res["market"] and res["angle"]


# ---------- create-project ----------

def _patch_create(monkeypatch):
    from webapp.routers import projects_base as pb
    calls: list = []

    def fake_create(req, user):
        calls.append(req)
        return {"id": f"proj_r35_{len(calls)}", "title": req.title}

    monkeypatch.setattr(pb, "create_project", fake_create)
    monkeypatch.setattr(core_topic, "_discard_project", lambda pid: None)
    return calls


@pytest.mark.p0
def test_create_project_only_once_and_prefills_card(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb)
    calls = _patch_create(monkeypatch)

    first = core_topic.create_project({"id": 1}, pid, {"card_id": "c1"})
    second = core_topic.create_project({"id": 1}, pid, {"card_id": "c1"})

    assert len(calls) == 1
    assert first["project_id"] == second["project_id"]
    assert second["already_used"] is True
    assert fakedb["proposals"][pid]["status"] == "used"

    req = calls[0]
    card = fakedb["proposals"][pid]["cards"][0]
    assert req.genre == "玄幻"
    assert req.premise == card["logline"]
    assert card["core_conflict"] in req.plot_direction
    assert card["opening_hook"] in req.plot_direction
    assert card["audience"] in req.custom_prompt
    assert card["differentiation"] in req.custom_prompt


@pytest.mark.p0
def test_create_project_concurrent_only_one(fakedb, enabled, monkeypatch):
    pid = _proposal(fakedb)
    calls = _patch_create(monkeypatch)
    results, errors = [], []

    def _run():
        try:
            results.append(core_topic.create_project({"id": 1}, pid, {"card_id": "c1"}))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert len(calls) == 1
    assert len({r["project_id"] for r in results}) == 1


# ---------- 开关 ----------

@pytest.mark.p0
def test_router_returns_404_when_flag_off(monkeypatch):
    monkeypatch.setattr(topics_router.service, "topic_enabled", lambda: False)
    with pytest.raises(HTTPException) as ei:
        topics_router.topics_propose({"seed_text": "一句想法"}, user={"id": 1})
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei2:
        topics_router.topics_list(user={"id": 1})
    assert ei2.value.status_code == 404


@pytest.mark.p0
def test_http_guard_runs_before_auth(monkeypatch):
    """关闭态未登录也必须 404（而不是先被鉴权拦成 401）。"""
    from fastapi.testclient import TestClient
    from webapp.server import app

    c = TestClient(app)
    monkeypatch.setattr(topics_router.service, "topic_enabled", lambda: False)
    assert c.post("/api/topics/propose", json={"seed_text": "x"}).status_code == 404
    assert c.get("/api/topics").status_code == 404
    # 开关开启但未登录 → 恢复为正常鉴权 401
    monkeypatch.setattr(topics_router.service, "topic_enabled", lambda: True)
    assert c.get("/api/topics").status_code == 401


# ---------- DB 层（真实 MySQL，缺失时跳过） ----------

def _db_ok() -> bool:
    try:
        from webapp import db
        with db._connect() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


@pytest.mark.p1
@pytest.mark.skipif(not _db_ok(), reason="本机 MySQL 不可用")
def test_db_topics_roundtrip():
    from webapp import db
    uid = 999991
    try:
        pid = db.create_proposal(uid, "一句想法", "玄幻", "男频", [_card("甲")])
        row = db.get_proposal(pid)
        assert row["user_id"] == uid and row["status"] == "draft"
        assert row["cards"][0]["title"] == "甲"
        assert db.update_cards(pid, uid, [_card("乙")]) is True
        assert db.get_proposal(pid)["cards"][0]["title"] == "乙"
        assert db.mark_used(pid, uid, "proj_x") is True
        assert db.mark_used(pid, uid, "proj_y") is False  # 第二次原子更新失败
        row = db.get_proposal(pid)
        assert row["status"] == "used" and row["project_id"] == "proj_x"
        assert db.count_created_today(uid) >= 1
        assert any(r["id"] == pid for r in db.list_proposals(uid))
    finally:
        with db._connect() as conn:
            conn.execute("DELETE FROM topic_proposals WHERE user_id=%s", (uid,))


# ---------- 端到端 Mock 冒烟（真实 DB + MockClient + 真实建书/调研） ----------

@pytest.mark.p0
@pytest.mark.skipif(not _db_ok(), reason="本机 MySQL 不可用")
def test_mock_smoke_idea_to_research(monkeypatch):
    """一句想法 → propose → expand → validate → create-project → 调研启动。

    用真实 DB 与真实建书链路，仅把模型换成 provider=mock；调研走 NovelPipeline，
    验证「建书后能启动调研」而不依赖外网。
    """
    import shutil

    from webapp import db
    from webapp.routers import projects_base as pb
    from webapp.core_project import _open_pipeline

    uid = 999992
    fake_user = {"id": uid, "username": "smoke", "balance": 100.0,
                 "is_admin": 0, "agent_discount": 1.0}
    monkeypatch.setenv("PLATFORM_LLM_PROVIDER", "mock")
    monkeypatch.setattr(core_topic, "topic_enabled", lambda: True)
    monkeypatch.setattr(db, "count_created_today", lambda _uid: 0)
    monkeypatch.setattr(db, "get_user", lambda _uid: dict(fake_user))
    monkeypatch.setattr(db, "get_user_llm", lambda _uid: {})
    monkeypatch.setattr(db, "project_owner", lambda _pid: uid)
    monkeypatch.setattr(db, "claim_project", lambda *a, **k: None)

    store_dir = None
    try:
        # 同题材样本：验证阶段能拿到来源
        with db._connect() as conn:
            conn.execute("DELETE FROM book_teardown WHERE title=%s", ("R35冒烟样本",))
        db.insert_manual_teardown("玄幻", "R35冒烟样本", "共性：强开局、快节奏", "content", uid)

        prop = core_topic.propose({"id": uid}, {"seed_text": "被逐出师门的少年觉醒功法面板",
                                                "genre": "玄幻"})
        assert len(prop["cards"]) >= tp.MIN_CARDS
        pid = prop["proposal_id"]

        card_id = prop["cards"][0]["card_id"]
        expanded = core_topic.expand({"id": uid}, pid, {"card_id": card_id})
        assert len(expanded["cards"]) == len(prop["cards"])

        verdict = core_topic.validate({"id": uid}, pid, {"card_id": card_id})
        assert verdict["sources"], "有同题材样本时应给出可溯源来源"

        created = core_topic.create_project(
            fake_user, pid, {"card_id": card_id,
                             "overrides": {"llm": {"provider": "mock", "model": "mock"},
                                           "total_words": 30000}})
        project_id = created["project_id"]
        assert project_id

        # 调研启动：打开建好的项目，跑真实调研流水线（Mock 模型）
        from webapp.core_project import _find_project
        store = _find_project(project_id)
        store_dir = store.dir
        pipeline = _open_pipeline(store)
        pipeline.run_research(silent=True)
        assert (store.dir / "research.json").exists()
    finally:
        if store_dir is not None:
            shutil.rmtree(store_dir, ignore_errors=True)
        with db._connect() as conn:
            conn.execute("DELETE FROM topic_proposals WHERE user_id=%s", (uid,))
            conn.execute("DELETE FROM book_teardown WHERE title=%s", ("R35冒烟样本",))
