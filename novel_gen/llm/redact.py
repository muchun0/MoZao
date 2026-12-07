# -*- coding: utf-8 -*-
"""R43 提示词脱敏与唯一出口包装层。

设计约束（REQ/TECH-R43）：
- 脱敏只发生在 LLM 调用出口：本模块的 ``RedactingClient`` 实现 ``LLMClient`` 契约，
  由 ``factory.create_llm`` 在开关开启时包装真实客户端，provider 发送逻辑零改动；
- 正则 + 词表确定性替换，不额外调用模型；规则数据集中在本模块，避免多处各写一份；
- 映射表只在单次调用内存中存在（contextvar 隔离并发），不落盘、不进日志/trace；
- 脱敏异常按「异常即拦截」处理：抛出非重试 LLMError，绝不放行原文。
"""
from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Optional

from .base import E_REDACTION_FAILED, LLMClient, LLMError

logger = logging.getLogger(__name__)

__all__ = [
    "REDACT_LEVELS", "RedactPolicy", "RedactionSession", "RedactingClient",
    "normalize_level", "redact_text",
]

#: 三档策略：关闭 / 仅联系方式与证件 / 全部（含住址、真实人名与机构）
REDACT_LEVELS: tuple[str, ...] = ("off", "contact", "full")


@dataclass(frozen=True)
class _Rule:
    """一条确定性脱敏规则（规则数据与执行逻辑分离）。"""

    category: str
    label: str
    pattern: re.Pattern
    levels: tuple[str, ...]


#: 规则顺序：先证件与长数字（避免被住址/电话规则切碎），再联系方式，最后住址。
#: 所有规则共用同一份定义，禁止在调用方另写正则。
_RULES: tuple[_Rule, ...] = (
    _Rule(
        "id_card", "身份证",
        re.compile(
            r"(?<![0-9A-Za-z])"
            r"(?:[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
            r"|[1-9]\d{7}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3})"
            r"(?![0-9A-Za-z])"
        ),
        ("contact", "full"),
    ),
    _Rule(
        "bank_card", "银行卡",
        re.compile(r"(?<!\d)(?:62\d{14,17}|4\d{15}|5[1-5]\d{14})(?!\d)"),
        ("contact", "full"),
    ),
    _Rule(
        "phone", "手机号",
        re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
        ("contact", "full"),
    ),
    _Rule(
        "email", "邮箱",
        re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
        ("contact", "full"),
    ),
    _Rule(
        "ip", "IP",
        re.compile(
            r"(?<![\d.])"
            r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)"
            r"(?![\d.])"
        ),
        ("contact", "full"),
    ),
    # 住址采用「区/县 + 街道 + 门牌」的保守结构，避免把正文里的普通地名误判为住址
    _Rule(
        "address", "住址",
        re.compile(
            r"(?:(?:[\u4e00-\u9fa5]{2,8}(?:省|自治区|特别行政区))?"
            r"[\u4e00-\u9fa5]{2,10}(?:市|州|地区)"
            r"[\u4e00-\u9fa5]{2,10}(?:区|县|旗)"
            r"|[\u4e00-\u9fa5]{2,10}(?:区|县|旗))"
            r"[\u4e00-\u9fa5A-Za-z0-9]{2,20}(?:路|街|道|巷|弄|胡同|大道)"
            r"[\u4e00-\u9fa5A-Za-z0-9]{0,20}(?:号|栋|幢|单元|室|楼)"
        ),
        ("full",),
    ),
)

#: 单次调用内的映射表（contextvar 保证并发请求互不串台）
_ACTIVE_MAP: ContextVar[Optional[dict[str, str]]] = ContextVar("llm_redaction_map", default=None)


def normalize_level(value: str) -> str:
    """档位归一：空值=关闭；未知值回落到 contact（宁可多脱敏，不静默放行原文）。"""
    level = str(value or "").strip().lower()
    if not level or level == "off":
        return "off"
    return level if level in REDACT_LEVELS else "contact"


@dataclass(frozen=True)
class RedactPolicy:
    """一次调用使用的脱敏策略（白名单与词表来自项目 privacy.json）。"""

    level: str = "off"
    whitelist: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()

    @classmethod
    def build(cls, level: str, whitelist=None, terms=None) -> "RedactPolicy":
        def _clean(values) -> tuple[str, ...]:
            out: list[str] = []
            for item in values or []:
                text = str(item or "").strip()
                if text and text not in out:
                    out.append(text)
            return tuple(out)

        return cls(level=normalize_level(level), whitelist=_clean(whitelist), terms=_clean(terms))


class RedactionSession:
    """单次脱敏会话：同一原文映射同一占位符，restore 只用于本地回填。

    中间态使用 ``\\x00<seq>\\x00`` 私有哨兵，避免后续规则/词表误伤已生成的占位符；
    最终输出前统一替换成 ``【类别N】``。映射只存在内存，不写文件。
    """

    def __init__(self, policy: RedactPolicy):
        self.policy = policy
        self._original_to_placeholder: dict[str, str] = {}
        self._original_to_sentinel: dict[str, str] = {}
        self._sentinel_to_placeholder: dict[str, str] = {}
        self._label_seq: dict[str, int] = {}
        self.hits: list[dict] = []

    @property
    def mapping(self) -> dict[str, str]:
        """占位符 → 原文（只读快照，供本地预览/回填）。"""
        return dict(self._original_to_placeholder)

    def _placeholder(self, original: str, label: str) -> str:
        existing = self._original_to_placeholder.get(original)
        if existing:
            return existing
        seq = self._label_seq.get(label, 0) + 1
        self._label_seq[label] = seq
        placeholder = f"【{label}{seq}】"
        sentinel = f"\x00{len(self._sentinel_to_placeholder)}\x00"
        self._original_to_placeholder[original] = placeholder
        self._original_to_sentinel[original] = sentinel
        self._sentinel_to_placeholder[sentinel] = placeholder
        self.hits.append({"placeholder": placeholder, "original": original,
                          "category": label})
        return placeholder

    def _sub(self, match: re.Match, label: str) -> str:
        original = match.group(0)
        if original in self.policy.whitelist:
            return original
        placeholder = self._placeholder(original, label)
        return self._original_to_sentinel[original]

    def redact(self, text: str) -> str:
        """按档位脱敏；返回含私有哨兵的中间文本，须经 finalize。"""
        source = str(text or "")
        if self.policy.level == "off" or not source:
            return source
        out = source
        for rule in _RULES:
            if self.policy.level in rule.levels:
                out = rule.pattern.sub(lambda m, label=rule.label: self._sub(m, label), out)
        # 人名/机构词表：full 档才启用；长词优先，避免短词先切断长词。
        # 先把白名单整体保护起来，避免短词（如「张三」）误伤白名单长名（如「张三丰」）。
        if self.policy.level == "full":
            protected: dict[str, str] = {}
            for i, name in enumerate(self.policy.whitelist):
                if name and name in out:
                    sentinel = f"\x01w{i}\x01"
                    protected[sentinel] = name
                    out = out.replace(name, sentinel)
            for term in sorted(self.policy.terms, key=len, reverse=True):
                if term in self.policy.whitelist or term not in out:
                    continue
                self._placeholder(term, "人名")
                # 用哨兵替换，后续词/规则不会二次命中
                out = out.replace(term, self._original_to_sentinel[term])
            for sentinel, name in protected.items():
                out = out.replace(sentinel, name)
        return out

    def finalize(self, text: str) -> str:
        """把私有哨兵替换为对模型可见的占位符。"""
        out = str(text or "")
        for sentinel, placeholder in self._sentinel_to_placeholder.items():
            out = out.replace(sentinel, placeholder)
        return out

    def restore(self, text: str) -> str:
        """本地回填：占位符 → 原文（长占位符优先，避免前缀误替换）。"""
        out = str(text or "")
        pairs = sorted(((ph, orig) for orig, ph in self._original_to_placeholder.items()),
                       key=lambda pair: len(pair[0]), reverse=True)
        for placeholder, original in pairs:
            out = out.replace(placeholder, original)
        return out


def redact_text(text: str, policy: RedactPolicy) -> tuple[str, RedactionSession]:
    """纯函数入口（预览/测试复用）：返回脱敏后文本与会话。"""
    session = RedactionSession(policy)
    return session.finalize(session.redact(text)), session


class RedactingClient(LLMClient):
    """LLM 唯一出口包装层：实现同一 LLMClient 契约，所有调用先脱敏再发送。

    - 正常、``chat_json`` 重试、provider 降级重试都走 ``chat``，因此都经过本层；
    - 返回内容在本地回填原文（映射不落盘），保证生成语义不变；
    - 脱敏自身异常直接抛 ``REDACTION_FAILED``（不可重试），绝不降级为原文直送。
    """

    name = "redacting"

    def __init__(self, inner: LLMClient, policy: RedactPolicy):
        # _inner 必须先于父类初始化赋值：父类会设置 usage/recorder 等属性，
        # 这些属性在本类被转发到真实客户端。
        self._inner = inner
        super().__init__()
        self.policy = policy

    # ---- 包装层需把可观测状态/配置转发给真实客户端（manager 会直接赋值） ----

    @property
    def usage(self):
        return self._inner.usage

    @usage.setter
    def usage(self, value):
        self._inner.usage = value

    @property
    def recorder(self):
        return self._inner.recorder

    @recorder.setter
    def recorder(self, value):
        self._inner.recorder = value

    @property
    def guard(self):
        return self._inner.guard

    @guard.setter
    def guard(self, value):
        self._inner.guard = value

    @property
    def json_schema_output(self):
        return self._inner.json_schema_output

    @json_schema_output.setter
    def json_schema_output(self, value):
        self._inner.json_schema_output = value

    @property
    def last_finish_reason(self):
        return getattr(self._inner, "last_finish_reason", "")

    @property
    def last_response_model(self):
        return getattr(self._inner, "last_response_model", "")

    @property
    def last_param_dropped(self):
        return list(getattr(self._inner, "last_param_dropped", []) or [])

    def model_label(self) -> str:
        return self._inner.model_label()

    def clone_with(self, *, timeout: Optional[float] = None,
                   max_retries: Optional[int] = None, **kwargs) -> "RedactingClient":
        clone = getattr(self._inner, "clone_with", None)
        inner = clone(timeout=timeout, max_retries=max_retries, **kwargs) \
            if callable(clone) else self._inner
        return RedactingClient(inner, self.policy)

    def clone_limited(self, timeout: float, max_retries: int,
                      connect_timeout: Optional[float] = None) -> "RedactingClient":
        """质检快速失败路径同样保留脱敏出口。"""
        clone = getattr(self._inner, "clone_limited", None)
        if callable(clone):
            inner = clone(timeout=timeout, max_retries=max_retries,
                          connect_timeout=connect_timeout)
        else:
            inner = self._inner
        return RedactingClient(inner, self.policy)

    def close(self) -> None:
        self._inner.close()

    def chat(self, system: str, user: str, temperature: Optional[float] = None,
             max_tokens: Optional[int] = None,
             frequency_penalty: Optional[float] = None,
             presence_penalty: Optional[float] = None,
             json_mode: Optional[bool] = None) -> str:
        """脱敏 → 发送 → 本地回填；全程不把原文写进日志或异常文案。"""
        session = RedactionSession(self.policy)
        try:
            red_system = session.finalize(session.redact(system))
            red_user = session.finalize(session.redact(user))
        except Exception as exc:  # 安全路径：宁可拦截，不放行原文
            logger.error("提示词脱敏失败，已拦截本次 LLM 调用（%s）", type(exc).__name__)
            raise LLMError("提示词脱敏失败，本次请求已拦截（未发送任何内容）",
                           code=E_REDACTION_FAILED, retriable=False) from None

        token = _ACTIVE_MAP.set(session.mapping)
        try:
            text = self._inner.chat(
                red_system, red_user,
                temperature=temperature,
                max_tokens=max_tokens,
                frequency_penalty=frequency_penalty,
                presence_penalty=presence_penalty,
                json_mode=json_mode,
            )
        finally:
            _ACTIVE_MAP.reset(token)
        try:
            return session.restore(text)
        except Exception as exc:  # 回填失败同样按安全路径拦截
            logger.error("脱敏回填失败，已拦截本次 LLM 返回（%s）", type(exc).__name__)
            raise LLMError("脱敏回填失败，本次返回已拦截",
                           code=E_REDACTION_FAILED, retriable=False) from None

    def _chat_impl(self, system: str, user: str, temperature=None, max_tokens=None,
                   frequency_penalty=None, presence_penalty=None,
                   json_mode=None) -> str:  # pragma: no cover - 包装层不走模板方法
        raise NotImplementedError("RedactingClient 重写 chat，不使用 _chat_impl")
