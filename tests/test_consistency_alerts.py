# -*- coding: utf-8 -*-
"""R40 一致性告警与可干预闭环：验收门测试（P1）。

覆盖 REQ/TECH 核心验收：
- 告警只读投影、aid_hash 稳定、双端证据可定位；
- 第 32 章死亡、第 40 章再出场 → 1 条 death_state 告警 → ignore → 复检为空；
- 影响面以 stale 判定为权威（逐章一致），regenerate_from 对齐；
- 记忆装配预览只读且能指出设定注入块；
- 拒绝清单复用 R36 唯一写入口（scope=consistency），同章生成前注入过滤；
- 账本损坏按 kind 降级，不整页报错。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import NovelConfig
from novel_gen.pipeline import consistency_alerts as alerts
from novel_gen.pipeline.polish.session import rejected_path
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter, Outline, World

pytestmark = pytest.mark.p1


def _store(tmp_path: Path, *, on: bool = True) -> ProjectStore:
    cfg = NovelConfig(title="R40告警", consistency_alert_panel=on, memory_preview=on,
                      chapter_words=400, total_words=2000)
    store = ProjectStore.create(tmp_path / ("p-on" if on else "p-off"), cfg)
    store.save_world(World.from_dict({
        "world_view": "边城",
        "characters": [{"name": "张三", "role": "主角", "desc": "刀客"}],
        "items": [{"name": "断刀", "owner": "张三"}],
    }))
    store.save_outline(Outline.from_dict({
        "title": "R40告警",
        "chapters": [{"title": f"第{i}章", "goal": "推进", "character_moves": "张三"}
                     for i in range(1, 41)],
    }))
    store.save_chapter(Chapter(no=32, title="第32章", content="张三倒在血泊里，气息断绝。"))
    store.save_chapter(Chapter(no=40, title="第40章", content="张三推门而入，拱手笑道：久等。"))
    store.save_scenes(32, [], {"characters": {"张三": "已死亡"}})
    store.save_scenes(40, [], {"characters": {"张三": "存活"}})
    store.events_path().write_text(json.dumps({
        "id": "e-40-1", "ch": 40, "desc": "张三推门而入", "participants": ["张三"],
        "type": "action",
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    return store


def test_death_alert_projection_evidence_and_ignore(tmp_path):
    store = _store(tmp_path)
    data = alerts.build_alerts(store, 40, store.load_config())
    assert data["total"] == 1, data
    item = data["items"][0]
    assert item["kind"] == "death_state" and item["level"] == "fatal"
    assert item["span"] and item["span"]["ch"] == 40
    # 双端证据：本章位置 + 第 32 章死亡处
    assert {e["ch"] for e in item["evidence"]} >= {32, 40}
    assert item["aid"].startswith("40-")

    # aid 复检稳定（同问题不同空白/标点 → 同 hash）
    again = alerts.build_alerts(store, 40, store.load_config())["items"][0]
    assert again["aid"] == item["aid"]

    # 误报忽略 → 复检为空；统计可见
    alerts.record_ignored(store, aid=item["aid"], aid_hash_=item["aid_hash"],
                          kind=item["kind"], chapter_no=40, reason="作者确认不是问题")
    assert alerts.build_alerts(store, 40, store.load_config())["total"] == 0
    ignored = alerts.load_ignored(store)
    assert len(ignored) == 1 and ignored[0]["aid"] == item["aid"]
    stats = alerts.build_alerts(store, 40, store.load_config(), include_ignored=True)
    assert stats["ignored_count"] == 1 and stats["false_positive_rate"] > 0


def test_aid_hash_is_stable_and_scoped():
    a = alerts.aid_hash("death_state", 40, ["张三 已 于第32章死亡。"])
    b = alerts.aid_hash("death_state", 40, ["张三已于第32章死亡"])
    assert a == b
    assert a != alerts.aid_hash("death_state", 41, ["张三已于第32章死亡"])
    assert a != alerts.aid_hash("item_owner", 40, ["张三已于第32章死亡"])


def test_impact_follows_stale_as_single_source(tmp_path, monkeypatch):
    store = _store(tmp_path)
    fake = {"summary": {"stale_chapters": [38, 39, 40], "regenerate_from": 38,
                        "causes": [{"kind": "world", "current": 2}]},
            "chapters": [], "data_gaps": []}
    monkeypatch.setattr(alerts, "build_chapter_staleness", lambda _s: fake)
    data = alerts.build_impact(store, "张三", change="改了身份", from_ch=40)
    assert data["affected_chapters"] == [38, 39, 40]
    assert data["regenerate_from"] == 38
    assert all(x["stale"] for x in data["affected"])


def test_memory_preview_is_read_only_and_locates_entity(tmp_path):
    store = _store(tmp_path)
    before = (Path(store.dir) / "world.json").read_bytes()
    data = alerts.build_memory_preview(store, 40, store.load_config(), entity="张三")
    assert data["available"] is True
    assert data["block_count"] > 0
    assert data["entity_injected"] is True
    assert data["entity_blocks"]
    # 只读：预览不写世界观
    assert (Path(store.dir) / "world.json").read_bytes() == before


def test_rejection_uses_r36_single_writer_and_prompt_block(tmp_path):
    from webapp.inline_prompt import _rejected_block

    store = _store(tmp_path)
    first = alerts.record_consistency_rejection(
        store, chapter_no=40, original="张三推门而入", kind="expression", reason="太俗")
    assert first["scope"] == "consistency" and rejected_path(store).exists()
    second = alerts.record_consistency_rejection(
        store, chapter_no=40, original="张三推门而入", kind="expression", reason="太俗")
    assert second["ts"] == first["ts"]
    rows = json.loads(rejected_path(store).read_text(encoding="utf-8"))["items"]
    assert len(rows) == 1 and rows[0]["scope"] == "consistency"

    cfg = store.load_config()
    block = _rejected_block(store, cfg, 40)
    assert "张三推门而入" in block
    cfg.consistency_alert_panel = False
    assert _rejected_block(store, cfg, 40) == ""


def test_mock_smoke_alerts_ignore_impact_memory(tmp_path):
    """REQ-R40 mock 冒烟：32 章死亡→40 章再出场→1 条告警→忽略→影响面→记忆预览。"""
    from novel_gen.pipeline.chapter_staleness import build_chapter_staleness

    cfg = NovelConfig(title="R40冒烟", consistency_alert_panel=True, memory_preview=True,
                      chapter_words=400, total_words=2000)
    store = ProjectStore.create(tmp_path / "smoke", cfg)
    store.save_outline(Outline.from_dict({
        "title": "R40冒烟",
        "chapters": [{"title": f"第{i}章", "goal": "推进", "character_moves": "张三"}
                     for i in range(1, 41)],
    }), commit=True, source="user")
    store.save_world(World.from_dict({
        "world_view": "边城", "characters": [{"name": "张三", "desc": "刀客"}],
    }), commit=True, source="user")
    store.save_chapter(Chapter(no=32, title="第32章", content="张三倒在血泊里，气息断绝。"))
    store.save_chapter(Chapter(no=40, title="第40章", content="张三推门而入，拱手笑道：久等。"))
    store.save_scenes(32, [], {"characters": {"张三": "已死亡"}})
    store.save_scenes(40, [], {"characters": {"张三": "存活"}})
    store.events_path().write_text(json.dumps({
        "id": "e-40-smoke", "ch": 40, "desc": "张三推门而入",
        "participants": ["张三"], "type": "action",
    }, ensure_ascii=False) + "\n", encoding="utf-8")

    data = alerts.build_alerts(store, 40, store.load_config())
    assert data["total"] == 1
    assert {e["ch"] for e in data["items"][0]["evidence"]} >= {32, 40}

    alerts.record_ignored(store, aid=data["items"][0]["aid"],
                          aid_hash_=data["items"][0]["aid_hash"],
                          kind="death_state", chapter_no=40, reason="冒烟忽略")
    assert alerts.build_alerts(store, 40, store.load_config())["total"] == 0

    # 改世界观 → 既有 stale 判定；impact 必须与之逐章一致
    store.save_world(World.from_dict({
        "world_view": "边城（新设定）", "characters": [{"name": "张三", "desc": "刀客"}],
    }), commit=True, source="user")
    stale = build_chapter_staleness(store)["summary"]
    impact = alerts.build_impact(store, "张三", from_ch=40)
    assert impact["affected_chapters"] == stale["stale_chapters"]
    assert impact["regenerate_from"] == stale["regenerate_from"]

    preview = alerts.build_memory_preview(store, 40, store.load_config(), entity="张三")
    assert preview["available"] and preview["entity_injected"]


def test_broken_ledger_degrades_per_kind(tmp_path, monkeypatch):
    store = _store(tmp_path)

    def boom(_store):
        raise ValueError("账本损坏")

    # 模拟「体检账本」读取失败：只降级对应 kind，不整页报错
    monkeypatch.setattr(alerts.report, "build_conflicts_with_counts", boom)
    data = alerts.build_alerts(store, 40, store.load_config())
    assert isinstance(data["items"], list)
    assert any(x["kind"] == "conflicts" for x in data["unavailable"])
    assert any(x["kind"] == "death_state" for x in data["items"])
