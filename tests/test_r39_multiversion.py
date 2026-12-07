# -*- coding: utf-8 -*-
"""R39 正文可控生成与多版并行 专项测试。

覆盖验收门：
- 文风指纹确定性 + 漂移报告；
- generation_params 守卫（开关关闭忽略 / 枚举与范围 / emphasis 上限）；
- 开关关闭时提示词逐字一致（直接对比 memory_context 注入块）；
- 3 版候选同一 group、候选不顶稿、按各自实际字数计费、失败版回滚不计费；
- 选定只结算一次，选定后 HEAD 生效并调用既有账本同步。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.pipeline import stages
from novel_gen.pipeline import style_fingerprint as sf
from novel_gen.pipeline.stages import ChapterWriter
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter
from webapp import generate_service, settle_ledger

PID = "p"


@pytest.fixture(autouse=True)
def _no_global_overrides(monkeypatch):
    """隔离 DB：全局开关覆盖一律视为空，测试只看项目配置。"""
    monkeypatch.setattr("webapp.config_overrides.config_db.list_configs", lambda: [])


@pytest.fixture
def store(tmp_path):
    cfg = NovelConfig(title="测试书", genre="玄幻", total_words=10000, chapter_words=1500)
    return ProjectStore.create(tmp_path / PID, cfg)


@pytest.fixture
def wallet(monkeypatch):
    state = {"balance": 100.0, "charge": []}
    monkeypatch.setattr(settle_ledger.db, "project_owner", lambda pid: 1)
    monkeypatch.setattr(settle_ledger.db, "project_discount", lambda pid: 1.0)
    monkeypatch.setattr(settle_ledger.db, "get_user", lambda uid: {"id": uid, "balance": state["balance"]})
    monkeypatch.setattr(settle_ledger.db, "change_balance",
                        lambda uid, delta, note: state["charge"].append(delta))
    monkeypatch.setattr(settle_ledger.db, "update_project_price", lambda pid, price: None)
    monkeypatch.setattr(settle_ledger, "_grant_commission", lambda *a, **k: None)
    return state


# ---------- 文风指纹 ----------

@pytest.mark.p1
def test_fingerprint_deterministic_and_fields():
    text = ("「你终于来了。」少年推门而入，铁箱内躺着一枚蚀晶。"
            "他想起师父的话，心头一沉，仿佛窗外暮色都压了下来。"
            "老僧闭目打坐，指尖捻过檀木念珠，半晌才抬眼看他。")
    a = sf.compute_metrics(text)
    b = sf.compute_metrics(text)
    assert a == b
    for key in sf.METRICS:
        assert key in a
    assert a["dialogue_ratio"] > 0
    assert a["metaphor_density"] > 0
    assert a["total_chars"] > 0


@pytest.mark.p1
def test_drift_between_chapters(store):
    store.save_chapter(Chapter(no=1, title="第1章",
                               content="他推开门。" * 20, summary="a"))
    store.save_chapter(Chapter(no=2, title="第2章",
                               content="「走吧。」他说。" * 20, summary="b"))
    rep = sf.drift(store, 1, 2)
    assert rep["from_ch"] == 1 and rep["to_ch"] == 2
    assert set(sf.METRICS).issubset(rep["delta"].keys())
    assert rep["drift_score"] >= 0
    assert rep["to"]["dialogue_ratio"] > rep["from"]["dialogue_ratio"]


@pytest.mark.p1
def test_compute_and_save_atomic(store):
    store.save_chapter(Chapter(no=1, title="第1章", content="正文。" * 50, summary="s"))
    data = sf.compute_and_save(store)
    assert sf.fingerprint_path(store).exists()
    assert data["book"]["chapter_count"] == 1
    assert sf.load_fingerprint(store)["chapters"]["1"]["total_chars"] > 0


# ---------- 参数守卫 ----------

def _set_flag(store, **flags):
    cfg = store.load_config()
    for k, v in flags.items():
        setattr(cfg, k, v)
    store.save_config(cfg)


@pytest.mark.p1
def test_guard_ignored_when_flag_off(store):
    _set_flag(store, chapter_multiversion=False)
    assert generate_service.guard_generation_params(
        store, "writer.chapter", {"versions": 99, "tone": "不存在"}) == {}


@pytest.mark.p1
def test_guard_valid_and_bounds(store):
    _set_flag(store, chapter_multiversion=True)
    gp = generate_service.guard_generation_params(store, "writer.chapter", {
        "function": "对话交锋", "tone": "紧张", "pov": "第三人称限知",
        "target_chars": 300, "versions": 3, "emphasis": ["节奏快", "少旁白"],
    })
    assert gp == {"function": "对话交锋", "tone": "紧张", "pov": "第三人称限知",
                  "target_chars": 300, "versions": 3, "emphasis": ["节奏快", "少旁白"]}
    for bad in ({"tone": "不存在"}, {"target_chars": 50}, {"versions": 4},
                {"emphasis": ["x"] * 5}, {"unknown": 1}):
        with pytest.raises(HTTPException) as ei:
            generate_service.guard_generation_params(store, "writer.chapter", bad)
        assert ei.value.status_code == 400


# ---------- 开关关闭：提示词逐字一致 ----------

def _make_writer(tmp_path, flag: bool):
    cfg = NovelConfig(title="t", genre="玄幻", total_words=10000, chapter_words=1500,
                      scene_split=False, high_quality_mode=False,
                      chapter_multiversion=flag, book_memory=False,
                      pitfall_reconcile=False)
    cfg.agent_guard = SimpleNamespace(enabled=False, quality_check=False)
    store = ProjectStore.create(tmp_path / f"p{flag}", cfg)
    llm = MagicMock()
    llm.chat.return_value = "正文内容。\n【摘要】摘要内容"
    memory = MagicMock()
    memory.build_context.return_value = ""   # 真实字符串，便于断言注入块
    writer = ChapterWriter(cfg, llm, store, memory)
    writer._prev_tail = lambda no: ""
    writer._prev_chapter_refs = lambda no: []
    writer._inject_memory_blocks = lambda no, world, mc, title, goal: (mc, "", "")
    writer._build_pitfall_injection = lambda no: MagicMock(patterns={}, params={})
    writer._ensure_length = lambda content, title, goal, system: content
    writer._user_memory_block = lambda: ""
    writer._teardown_anchor = lambda: ""
    writer._personal_anchor = lambda: ""
    writer._rolling_style_anchor = lambda no: ""
    writer._fixed_style_anchor = lambda: ""
    writer._panel_whitelist_block = lambda: ""
    return writer, store


def _capture_ctx(monkeypatch, writer, params):
    captured = {}

    def _fake_chapter_prompt(cfg, **kw):
        captured["memory_context"] = kw.get("memory_context")
        return "sys", "user"

    monkeypatch.setattr(stages, "chapter_prompt", _fake_chapter_prompt)
    writer._write_body(1, "第1章", "目标", None, False, True,
                       generation_params=params)
    return captured["memory_context"]


@pytest.mark.p0
def test_prompt_identical_when_flag_off(tmp_path, monkeypatch):
    gp = {"function": "对话交锋", "tone": "紧张", "pov": "三人称", "target_chars": 300}
    writer_off, _ = _make_writer(tmp_path, flag=False)
    base = _capture_ctx(monkeypatch, writer_off, None)
    with_params = _capture_ctx(monkeypatch, writer_off, gp)
    assert with_params == base  # 开关关闭：参数不进入提示词

    writer_on, _ = _make_writer(tmp_path / "on", flag=True)
    enabled = _capture_ctx(monkeypatch, writer_on, gp)
    assert enabled != base
    assert "段落功能：对话交锋" in enabled
    assert "情绪基调：紧张" in enabled


# ---------- 多版：同 group / 候选不顶稿 / 计费 ----------

class _FakeWriter:
    def __init__(self, store, fail_at: int = 0):
        self.store = store
        self.cfg = SimpleNamespace(chapter_words=3000)
        self.calls: list[dict] = []
        self.fail_at = fail_at

    def write(self, no, title, goal, research, **kw):
        gp = dict(kw.get("generation_params") or {})
        self.calls.append(gp)
        if self.fail_at and len(self.calls) == self.fail_at:
            # 先落一版再失败：验证失败版本被回滚、不计费
            self.store.save_chapter(Chapter(no=no, title=title, content="失败稿" * 50,
                                            summary="x"), source="ai", promote=False,
                                    group_id=gp.get("group_id"))
            raise RuntimeError("provider 429")
        self.store.save_chapter(Chapter(no=no, title=title, content="字" * 300,
                                        summary="摘要"), source="ai", promote=False,
                                group_id=gp.get("group_id"),
                                emphasis=gp.get("emphasis"))
        return Chapter(no=no, title=title, content="字" * 300, summary="摘要")


def _outline():
    return SimpleNamespace(chapters=[SimpleNamespace(title="第1章", goal="目标")])


def _gp(**kw):
    base = {"function": "对话交锋", "tone": "紧张", "pov": "第三人称限知",
            "target_chars": 300, "versions": 3, "emphasis": ["节奏快"]}
    base.update(kw)
    return base


@pytest.mark.p0
def test_three_versions_same_group_and_billing(store, wallet):
    writer = _FakeWriter(store)
    pipeline = SimpleNamespace(chapter_writer=writer)
    before = settle_ledger.snapshot_chapter_versions(store, 1)  # noqa: F841
    generate_service._generate_multiversion(
        store, pipeline, _outline(), None, 1, 1,
        {"mode": "platform", "project_id": PID}, PID, [], [], _gp(), None)

    versions = store.list_versions(1)
    assert len(versions) == 3
    groups = {v["group_id"] for v in versions}
    assert len(groups) == 1
    assert {v["v"] for v in versions if v["selected"]} == set()   # 候选不顶稿
    assert store.load_chapter(1) is None                          # HEAD 未被写
    for v in versions:
        assert 270 <= v["words"] <= 330

    ledger = settle_ledger.load_ledger(store)
    assert set(ledger["entries"]) == {"chapter:1:v1", "chapter:1:v2", "chapter:1:v3"}
    assert sum(e["words"] for e in ledger["entries"].values()) == 900
    assert len(wallet["charge"]) == 3

    # 选定只结算一次：选定不新增版本，再结算无新增
    ch = store.select_version(1, 2)
    assert ch is not None and store.load_chapter(1).content == "字" * 300
    after = settle_ledger.snapshot_chapter_versions(store, 1)
    assert settle_ledger.settle_chapter_versions(
        store, 1, after, mode="platform", project_id=PID) == []
    assert len(store.list_versions(1)) == 3


@pytest.mark.p0
def test_failed_version_rolled_back_not_billed(store, wallet):
    writer = _FakeWriter(store, fail_at=2)
    pipeline = SimpleNamespace(chapter_writer=writer)
    generate_service._generate_multiversion(
        store, pipeline, _outline(), None, 1, 1,
        {"mode": "platform", "project_id": PID}, PID, [], [], _gp(), None)
    versions = store.list_versions(1)
    assert len(versions) == 2                       # 失败版已回滚
    assert len(writer.calls) == 3                   # 第三版继续生成
    ledger = settle_ledger.load_ledger(store)
    assert len(ledger["entries"]) == 2
    assert all(e["words"] == 300 for e in ledger["entries"].values())


@pytest.mark.p0
def test_select_version_triggers_ledger_sync(store, monkeypatch):
    # 准备两个候选版本（promote=False）
    store.save_chapter(Chapter(no=1, title="第1章", content="候选甲" * 50, summary="a"),
                       source="ai", promote=False, group_id="g1")
    store.save_chapter(Chapter(no=1, title="第1章", content="候选乙" * 50, summary="b"),
                       source="ai", promote=False, group_id="g1")

    from webapp.routers import projects_chapters as pc
    calls = []
    monkeypatch.setattr(pc, "_check_project_access", lambda pid, user: None)
    monkeypatch.setattr(pc, "_find_project", lambda pid: store)
    monkeypatch.setattr(pc, "_assert_not_locked", lambda *a, **k: None)
    monkeypatch.setattr(pc, "_open_pipeline", lambda s: SimpleNamespace())
    monkeypatch.setattr(pc, "sync_after_rewrite",
                        lambda s, p, no, version=0: calls.append((no, version)) or {"status": "ok"})
    monkeypatch.setattr(pc, "_RUNS", {})
    res = pc.select_chapter_version(PID, 1, 2, {"id": 1})
    assert res["selected_version"] == 2
    assert store.load_chapter(1).content == "候选乙" * 50
    assert calls == [(1, 2)]                         # 选定后走既有账本同步
    assert pc.sync_after_rewrite is not None


# ---------- 开关关闭：新接口 404 ----------

@pytest.mark.p0
def test_new_endpoints_404_when_flags_off(store, monkeypatch):
    _set_flag(store, chapter_multiversion=False, style_fingerprint=False)
    from webapp.routers import projects_chapters as pc
    monkeypatch.setattr(pc, "_check_project_access", lambda pid, user: None)
    monkeypatch.setattr(pc, "_find_project", lambda pid: store)
    for fn, args in ((pc.get_style_fingerprint, (PID, {"id": 1})),
                     (pc.list_chapter_version_group, (PID, 1, "g1", {"id": 1})),
                     (pc.get_style_drift, (PID, 1, 2, {"id": 1}))):
        with pytest.raises(HTTPException) as ei:
            fn(*args)
        assert ei.value.status_code == 404
