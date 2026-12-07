# -*- coding: utf-8 -*-
"""R36 分层润色与选句批注核销的生成侧实现。

模块边界：
- `tiers`   三档契约与差异分类器（纯函数）；
- `rules`   确定性规则检查与只读报告（零 LLM）；
- `session` 会话/核销台账与 rejected.json 唯一写入口（原子写）。
本包不依赖 webapp；正文写入仍复用 `novel_gen.store.inline_edit`。
"""
from .constants import TIER_LABELS
from .rules import build_report, count_info_points, scan_rules
from .session import (
    PolishConflict,
    PolishError,
    PolishNotFound,
    accept_item,
    apply_session,
    build_draft,
    is_rejected,
    list_sessions,
    load_rejected,
    load_session,
    record_rejection,
    reject_item,
    save_session,
)
from .tiers import classify_change, load_polish_prompt

__all__ = [
    "TIER_LABELS",
    "classify_change",
    "load_polish_prompt",
    "scan_rules",
    "build_report",
    "count_info_points",
    "PolishError",
    "PolishNotFound",
    "PolishConflict",
    "accept_item",
    "reject_item",
    "apply_session",
    "build_draft",
    "save_session",
    "load_session",
    "list_sessions",
    "record_rejection",
    "load_rejected",
    "is_rejected",
]
