# -*- coding: utf-8 -*-
"""R43 隐私脱敏与来源合规：安全 P0 验收测试。

覆盖：
- 20 条敏感样本 full 档召回、占位符稳定、白名单不脱敏；
- 正常 / chat_json 重试 / 降级重试三条路径均经过唯一出口，请求体无原文；
- 脱敏异常即拦截（不发送任何内容）；
- 并发隔离与日志 0 原文；
- 开关关闭：不包装客户端、行为与原文逐字符一致；
- 素材来源登记、未填标红、来源清单随 R42 发布包导出。
"""
from __future__ import annotations

import io
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from novel_gen.config import LLMConfig, NovelConfig
from novel_gen.export import bundle as bundle_lib
from novel_gen.llm.base import E_PARAM_UNSUPPORTED, E_REDACTION_FAILED, LLMClient, LLMError
from novel_gen.llm.factory import create_llm
from novel_gen.llm.redact import (
    RedactPolicy, RedactingClient, RedactionSession, redact_text,
)
from novel_gen.store.project import ProjectStore
from novel_gen.store.schemas import Chapter, Outline
from webapp import archive_service, privacy_service

pytestmark = pytest.mark.p0

PHONES = ["13800138000", "13900139000", "15000150000", "18600186000"]
IDS = ["110101199003071234", "31010119881212002X", "440101200001011234"]
EMAILS = ["zhang@example.com", "li.si@corp.cn", "wang@mail.org"]
BANKS = ["6222020200112233445", "6217000010001234567", "6228480402564890018"]
IPS = ["192.168.1.10", "10.0.0.8", "172.16.5.20"]
ADDRESSES = ["北京市朝阳区建国路88号", "上海市浦东新区世纪大道100号"]
NAMES = ["张三", "某某科技有限公司"]
SECRETS = PHONES + IDS + EMAILS + BANKS + IPS + ADDRESSES + NAMES


def _sample_text() -> str:
    parts = []
    parts += [f"手机号{i + 1}：{v}" for i, v in enumerate(PHONES)]
    parts += [f"身份证{i + 1}：{v}" for i, v in enumerate(IDS)]
    parts += [f"邮箱{i + 1}：{v}" for i, v in enumerate(EMAILS)]
    parts += [f"银行卡{i + 1}：{v}" for i, v in enumerate(BANKS)]
    parts += [f"IP{i + 1}：{v}" for i, v in enumerate(IPS)]
    parts += [f"住址{i + 1}：{v}" for i, v in enumerate(ADDRESSES)]
    parts += [f"联系人：{v}" for v in NAMES]
    return "；".join(parts)


class CapturingClient(LLMClient):
    """测试替身：记录每次真实发送的 system/user（模拟 provider 请求体）。"""

    name = "capturing"

    def __init__(self, responses):
        super().__init__()
        self.calls: list[tuple[str, str]] = []
        self.responses = list(responses)

    def _chat_impl(self, system, user, temperature=None, max_tokens=None,
                   frequency_penalty=None, presence_penalty=None, json_mode=None):
        self.calls.append((system, user))
        item = self.responses.pop(0) if self.responses else "ok"
        if isinstance(item, Exception):
            raise item
        return item


# ---------------- 规则与占位符 ----------------

def test_full_redaction_recalls_20_sensitive_items():
    assert len(SECRETS) == 20
    redacted, session = redact_text(
        _sample_text(), RedactPolicy.build("full", [], NAMES))
    for secret in SECRETS:
        assert secret not in redacted, f"未脱敏：{secret}"
    assert "【手机号1】" in redacted and "【身份证1】" in redacted
    assert "【邮箱1】" in redacted and "【银行卡1】" in redacted
    assert session.restore(redacted) == _sample_text()


def test_placeholder_stable_and_whitelist_protected():
    text = "张三报警，电话13800138000；张三再次来电13800138000。张三丰是主角。"
    redacted, session = redact_text(
        text, RedactPolicy.build("full", ["张三丰"], ["张三"]))
    assert redacted.count("【人名1】") == 2           # 同一原文→同一占位符
    assert redacted.count("【手机号1】") == 2
    assert "张三丰" in redacted                       # 白名单长名不被短词误伤
    assert "13800138000" not in redacted
    assert session.restore(redacted) == text


def test_contact_level_keeps_names_but_redacts_contacts():
    redacted, _ = redact_text(
        "张三 电话13800138000 住址北京市朝阳区建国路88号",
        RedactPolicy.build("contact", [], ["张三"]))
    assert "张三" in redacted
    assert "13800138000" not in redacted
    assert "建国路88号" in redacted          # 住址只在 full 档处理


# ---------------- 唯一出口：正常 / 重试 / 降级 ----------------

def test_all_paths_go_through_unique_exit(caplog):
    caplog.set_level("DEBUG")
    policy = RedactPolicy.build("full", [], NAMES)
    inner = CapturingClient([
        "正常返回：联系【人名1】",
        "不是 JSON",                      # chat_json 首次解析失败 → 重试
        '{"ok": 1}',
        LLMError("参数不支持", code=E_PARAM_UNSUPPORTED, retriable=True),  # 降级重试
        '{"ok": 2}',
    ])
    client = RedactingClient(inner, policy)
    text = _sample_text()

    out = client.chat("系统提示", text)
    assert ("张三" in out or "某某科技有限公司" in out) and "13800138000" not in out
    assert "【人名1】" in inner.calls[0][1]              # 真正发送的是占位符
    assert client.chat_json("系统提示", text) == {"ok": 1}
    assert client.chat_json("系统提示", text) == {"ok": 2}   # 降级重试也经过出口

    assert len(inner.calls) == 5
    for system, user in inner.calls:
        for secret in SECRETS:
            assert secret not in system and secret not in user
    for secret in SECRETS:
        assert secret not in caplog.text


def test_redaction_failure_blocks_call(monkeypatch):
    inner = CapturingClient(["不应发出"])
    client = RedactingClient(inner, RedactPolicy.build("full", [], NAMES))

    def _boom(self, _text):
        raise RuntimeError("规则异常")

    monkeypatch.setattr(RedactionSession, "redact", _boom)
    with pytest.raises(LLMError) as ei:
        client.chat("系统", "张三 13800138000")
    assert ei.value.code == E_REDACTION_FAILED
    assert ei.value.retriable is False
    assert inner.calls == []          # 一个字都没发出去


def test_concurrent_calls_do_not_mix_mappings():
    policy = RedactPolicy.build("full", [], [])

    def _run(i: int) -> tuple[str, str]:
        phone = f"1380013{i:04d}"
        inner = CapturingClient([f"回复 {phone}"])
        client = RedactingClient(inner, policy)
        restored = client.chat("系统", f"我的电话{phone}")
        return inner.calls[0][1], restored

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_run, range(6)))
    for i, (sent, restored) in enumerate(results):
        phone = f"1380013{i:04d}"
        assert phone not in sent          # 发送侧无原文
        assert phone in restored          # 各自回填正确，未串台


# ---------------- 开关关闭：不包装、逐字符一致 ----------------

def test_factory_off_returns_unwrapped_and_payload_identical(tmp_path):
    cfg = NovelConfig(title="R43开关", prompt_redaction=False)
    store = ProjectStore.create(tmp_path / "p", cfg)
    llm_cfg = store.load_config().llm
    privacy_service.apply_to_llm_config(store, store.load_config())
    assert llm_cfg.redact_level == ""
    client = create_llm(LLMConfig(provider="mock"))
    assert not isinstance(client, RedactingClient)

    # 开关开启后 factory 返回包装实例
    cfg_on = store.load_config()
    cfg_on.prompt_redaction = True
    store.save_config(cfg_on)
    cfg_on.llm.redact_level = "full"
    wrapped = create_llm(LLMConfig(provider="mock", redact_level="full",
                                   redact_terms=NAMES))
    assert isinstance(wrapped, RedactingClient)
    assert wrapped.policy.level == "full"


# ---------------- 项目隐私配置 / 预览 ----------------

def test_privacy_config_default_save_and_audit(tmp_path, caplog):
    store = ProjectStore.create(
        tmp_path / "p", NovelConfig(title="R43隐私", prompt_redaction=True))
    assert privacy_service.load_privacy(store)["redact_level"] == "contact"
    saved = privacy_service.save_privacy(store, {"id": 7}, {
        "redact_level": "full",
        "name_whitelist": ["主角"],
        "custom_terms": NAMES,
    })
    assert saved["redact_level"] == "full"
    assert privacy_service.load_privacy(store)["custom_terms"] == NAMES
    audit = (Path(store.dir) / "ledger_audit.jsonl").read_text(encoding="utf-8")
    assert "privacy_update" in audit and "full" in audit

    preview = privacy_service.redact_preview(store, _sample_text())
    assert preview["local_only"] is True
    for secret in SECRETS:
        assert secret not in preview["redacted"]
    for secret in SECRETS:
        assert secret not in caplog.text


def test_privacy_switch_off_404(tmp_path):
    store = ProjectStore.create(
        tmp_path / "p", NovelConfig(title="R43关闭"))
    with pytest.raises(HTTPException) as ei:
        privacy_service.require_redaction(store)
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei2:
        privacy_service.require_source(store)
    assert ei2.value.status_code == 404


# ---------------- 来源登记与导出 ----------------

def test_mock_smoke_20_items_full_then_off(tmp_path, monkeypatch, caplog):
    """验收口径串跑：full 脱敏 → 抓请求体 → 预览回填 → 日志 0 原文 → 关闭逐字一致。"""
    caplog.set_level("DEBUG")
    store = ProjectStore.create(
        tmp_path / "p", NovelConfig(title="R43冒烟", prompt_redaction=True))
    privacy_service.save_privacy(store, {"id": 1}, {
        "redact_level": "full", "name_whitelist": [], "custom_terms": NAMES})
    cfg = store.load_config()
    privacy_service.apply_to_llm_config(store, cfg)
    assert cfg.llm.redact_level == "full" and cfg.llm.redact_terms == NAMES

    made: list[CapturingClient] = []

    def _fake_client(**_kwargs):
        client = CapturingClient(["已收到"])
        made.append(client)
        return client

    import novel_gen.llm.factory as factory_mod
    monkeypatch.setattr(factory_mod, "OpenAICompatibleClient", _fake_client)
    client = create_llm(cfg.llm)
    assert isinstance(client, RedactingClient)
    client.chat("系统提示", _sample_text())
    for secret in SECRETS:
        assert secret not in made[-1].calls[0][1]
        assert secret not in caplog.text

    preview = privacy_service.redact_preview(store, _sample_text())
    assert preview["restored"] == _sample_text()      # 预览回填
    for secret in SECRETS:
        assert secret not in preview["redacted"]
        assert secret not in caplog.text

    # 关闭开关复跑：不包装、请求体与原文逐字符一致
    cfg.prompt_redaction = False
    privacy_service.apply_to_llm_config(store, cfg)
    plain = create_llm(cfg.llm)
    assert not isinstance(plain, RedactingClient)
    plain.chat("系统提示", _sample_text())
    assert made[-1].calls[0] == ("系统提示", _sample_text())


def _source_store(tmp_path: Path, *, on: bool = True) -> ProjectStore:
    cfg = NovelConfig(title="R43来源", author_archive=True, source_registry=on,
                      chapter_words=300)
    store = ProjectStore.create(tmp_path / ("p-on" if on else "p-off"), cfg)
    store.save_outline(Outline.from_dict({
        "title": "R43来源",
        "chapters": [{"title": "第1章", "goal": "推进"}],
    }))
    store.save_chapter(Chapter(no=1, title="第1章", content="正文内容。" * 40))
    return store


def test_source_registry_requires_type_and_exports_manifest(tmp_path):
    store = _source_store(tmp_path)
    with pytest.raises(HTTPException) as ei:
        archive_service.import_materials(store, [], text="素材A", source_type="file")
    assert ei.value.status_code == 400

    archive_service.import_materials(
        store, [], text="素材A", source_type="public",
        source_note="公开报道", source_url="https://example.com/a")
    # 一条历史素材（R37 只写 source，无新字段）→ 应标记缺失
    mdir = Path(store.dir) / "materials"
    legacy = {"mid": "20260101_000000_abcdef", "title": "旧素材",
              "content": "x", "source": {"type": "manual"}}
    store._write_json(mdir / f"{legacy['mid']}.json", legacy)

    sources = privacy_service.collect_sources(store)
    assert sources["total"] == 2 and sources["missing"] == 1
    manifest = privacy_service.sources_markdown(store)
    assert "素材A" in manifest and "https://example.com/a" in manifest
    assert "旧素材" not in manifest        # 未填来源不虚构出处

    built = bundle_lib.build_bundle(
        store, {"name": "测试预设"}, ["txt"], sources_markdown=manifest)
    names = zipfile.ZipFile(io.BytesIO(built["data"])).namelist()
    assert any(name.endswith("来源清单.md") for name in names)


def test_source_off_keeps_r37_behavior(tmp_path):
    store = _source_store(tmp_path, on=False)
    archive_service.import_materials(store, [], text="素材B", source_type="manual")
    rows = archive_service.list_materials(store)["items"]
    assert rows and "source_missing" not in rows[0]
