# -*- coding: utf-8 -*-
"""R35 选题方案纯逻辑：提示词组装、方案卡字段校验、差异化判重、可行性结果归一。

本模块不依赖 webapp / 数据库 / 网络，只处理字符串与 JSON，便于离线单测。
三层落位约定：路由 `webapp/routers/topics.py` → 编排 `webapp/core_topic.py`
→ 纯逻辑 `novel_gen/pipeline/topic.py`。
"""
from __future__ import annotations

from typing import Iterable

__all__ = [
    "MIN_CARDS", "MAX_CARDS", "DEFAULT_CARDS", "SIMILARITY_THRESHOLD",
    "CARD_FIELDS", "MAX_SEED_CHARS", "MAX_REFERENCE_CHARS",
    "MARK_PROPOSE", "MARK_EXPAND", "MARK_VALIDATE",
    "normalize_card", "parse_cards", "parse_single_card", "mark_similarity",
    "needs_extra", "similarity", "build_propose_prompt", "build_expand_prompt",
    "build_validate_prompt", "parse_validation",
]

# 离线 MockClient 的阶段标记（不得与其它阶段提示词关键字冲突）
MARK_PROPOSE = "【选题方案卡·propose】"
MARK_EXPAND = "【选题方案卡·expand】"
MARK_VALIDATE = "【选题方案卡·validate】"

MIN_CARDS, MAX_CARDS, DEFAULT_CARDS = 3, 5, 4
SIMILARITY_THRESHOLD = 0.55
MAX_SEED_CHARS = 200
MAX_REFERENCE_CHARS = 200

# 方案卡固定字段（前后端共用的唯一 schema 说明；前端 ProjectList.vue 按此渲染）
CARD_FIELDS = ("card_id", "title", "logline", "core_conflict", "highlights",
               "audience", "differentiation", "opening_hook", "similarity_flag")

_TEXT_LIMITS = {
    "title": 40, "logline": 120, "core_conflict": 200,
    "audience": 80, "differentiation": 200, "opening_hook": 200,
}
_REQUIRED = ("title", "logline", "core_conflict", "audience",
             "differentiation", "opening_hook")


def _clean(text, limit: int) -> str:
    return str(text or "").strip()[:limit]


def _clean_list(value, *, max_items: int = 4, item_limit: int = 40) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out = []
    for item in value:
        text = _clean(item, item_limit)
        if text and text not in out:
            out.append(text)
        if len(out) >= max_items:
            break
    return out


def normalize_card(raw: dict, index: int = 0) -> dict | None:
    """把模型输出的一张卡归一为固定字段；必填缺失返回 None（字段齐全才算成功）。"""
    if not isinstance(raw, dict):
        return None
    card = {key: _clean(raw.get(key), limit) for key, limit in _TEXT_LIMITS.items()}
    card["highlights"] = _clean_list(raw.get("highlights"))
    if any(not card[key] for key in _REQUIRED) or not card["highlights"]:
        return None
    card["card_id"] = _clean(raw.get("card_id"), 16) or f"c{index + 1}"
    card["similarity_flag"] = bool(raw.get("similarity_flag"))
    return card


def parse_cards(data) -> list[dict]:
    """从 LLM JSON 对象中取卡片数组（兼容 {cards:[...]} / {card:{...}} / 单卡对象）。"""
    if not isinstance(data, dict):
        return []
    rows = data.get("cards")
    if not isinstance(rows, list):
        single = data.get("card")
        rows = [single] if isinstance(single, dict) else (
            [data] if "core_conflict" in data else [])
    out: list[dict] = []
    seen_titles: set[str] = set()
    for raw in rows:
        card = normalize_card(raw, len(out))
        if card is None or card["title"] in seen_titles:
            continue
        seen_titles.add(card["title"])
        out.append(card)
        if len(out) >= MAX_CARDS:
            break
    return out


def parse_single_card(data) -> dict | None:
    cards = parse_cards(data)
    if cards:
        return cards[0]
    return normalize_card(data.get("card") if isinstance(data, dict) else None, 0)


# ---------- 差异化判重（字符二元组 Jaccard + 最长公共子串） ----------

def _bigrams(text: str) -> set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1)} if len(text) > 1 else {text}


def _lcs_length(a: str, b: str) -> int:
    """最长公共子串长度（滚动数组，O(len(a)*len(b))；卡片文本 ≤200 字）。"""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0] * (len(b) + 1)
        for j, cb in enumerate(b, 1):
            if ca == cb:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def similarity(left: dict, right: dict) -> float:
    """两张卡立意接近程度：取二元组 Jaccard 与最长公共子串占比的较大值。"""
    a = "|".join([left.get("title", ""), left.get("logline", ""),
                  left.get("core_conflict", "")])
    b = "|".join([right.get("title", ""), right.get("logline", ""),
                  right.get("core_conflict", "")])
    set_a, set_b = _bigrams(a), _bigrams(b)
    jaccard = len(set_a & set_b) / len(set_a | set_b) if (set_a | set_b) else 0.0
    lcs = _lcs_length(a, b) / max(1, min(len(a), len(b)))
    return max(jaccard, lcs)


def mark_similarity(cards: list[dict]) -> int:
    """两两比对，与前面任一卡过于接近则标记 similarity_flag；返回被标记数量。"""
    flagged = 0
    for i, card in enumerate(cards):
        card["similarity_flag"] = any(
            similarity(card, cards[j]) >= SIMILARITY_THRESHOLD for j in range(i))
        flagged += 1 if card["similarity_flag"] else 0
    return flagged


def needs_extra(cards: Iterable[dict]) -> bool:
    cards = list(cards)
    return len(cards) < MAX_CARDS and any(c.get("similarity_flag") for c in cards)


# ---------- 提示词 ----------

def _samples_block(samples: list[dict]) -> str:
    if not samples:
        return "（拆书库暂无同题材样本；不要编造市场分布，只能给通用创作建议）"
    lines = []
    for i, s in enumerate(samples, 1):
        title = _clean(s.get("title"), 60)
        summary = _clean(s.get("summary"), 160)
        genre = _clean(s.get("genre"), 20)
        if title or summary:
            lines.append(f"{i}. [{genre}]《{title}》{summary}")
    return "\n".join(lines) or "（拆书库暂无同题材样本）"


_CARD_SCHEMA = (
    '{"title": "书名级标题（不超过 20 字）", '
    '"logline": "一句话梗概（不超过 80 字）", '
    '"core_conflict": "核心冲突（不超过 120 字）", '
    '"highlights": ["核心看点 1", "核心看点 2"], '
    '"audience": "受众定位（不超过 40 字）", '
    '"differentiation": "差异化点（不超过 120 字）", '
    '"opening_hook": "可写的开篇钩子（不超过 120 字）"}'
)


def build_propose_prompt(seed_text: str, genre: str, audience: str,
                         reference: str, samples: list[dict],
                         count: int = DEFAULT_CARDS) -> tuple[str, str]:
    """定向创意发散：按赛道/受众/参考作品产出 count 张立意不同的方案卡。"""
    count = max(MIN_CARDS, min(MAX_CARDS, int(count or DEFAULT_CARDS)))
    system = "\n".join([
        "你是中文网文与内容创作的资深选题策划，擅长把一句模糊想法拓展成可比较的完整方案。",
        "你只输出 JSON 对象，字段："
        '{"genre":"推断或给定的赛道","audience":"推断或给定的受众",'
        '"cards":[方案卡数组]}。',
        f"每张方案卡字段固定为：{_CARD_SCHEMA}。",
        "硬性要求：",
        f"1. 恰好输出 {count} 张卡，字段必须齐全；",
        "2. 方案之间必须立意不同——评审标准是「换掉主角姓名后仍是两个故事」，"
        "禁止同一套方案的措辞变体；",
        "3. 男频要给出带核心冲突与情绪爽点的设定梗；职场/现实类要结合当下真实痛点；",
        "4. 字段缺失或只写空泛套话的卡视为失败；",
        "5. 只输出 JSON 对象，不要 Markdown 代码块、不要解释文字。",
    ])
    parts = [MARK_PROPOSE, f"【作者的想法】{_clean(seed_text, MAX_SEED_CHARS)}"]
    if genre:
        parts.append(f"【赛道】{_clean(genre, 32)}")
    if audience:
        parts.append(f"【目标受众】{_clean(audience, 64)}")
    if reference:
        parts.append(f"【参考作品】{_clean(reference, MAX_REFERENCE_CHARS)}")
    parts.append("【同题材拆书库样本（可借鉴共性，不可照搬）】\n" + _samples_block(samples))
    parts.append(f"请给出 {count} 张立意不同的方案卡，只输出 JSON 对象。")
    return system, "\n\n".join(parts)


def build_expand_prompt(seed_text: str, genre: str, audience: str,
                        reference: str, samples: list[dict],
                        existing: list[dict]) -> tuple[str, str]:
    """单卡重生成：替换掉一张旧卡，必须与其余卡立意不同。"""
    system = "\n".join([
        "你是中文网文与内容创作的资深选题策划，正在替换一张选题方案卡。",
        '只输出 JSON 对象：{"card": 方案卡}。',
        f"方案卡字段固定为：{_CARD_SCHEMA}。",
        "新卡必须与已有方案立意不同（换掉主角姓名后仍是不同故事），字段必须齐全。",
        "只输出 JSON 对象，不要 Markdown 代码块、不要解释文字。",
    ])
    parts = [MARK_EXPAND, f"【作者的想法】{_clean(seed_text, MAX_SEED_CHARS)}"]
    if genre:
        parts.append(f"【赛道】{_clean(genre, 32)}")
    if audience:
        parts.append(f"【目标受众】{_clean(audience, 64)}")
    if reference:
        parts.append(f"【参考作品】{_clean(reference, MAX_REFERENCE_CHARS)}")
    parts.append("【同题材拆书库样本】\n" + _samples_block(samples))
    existing_lines = [
        f"- {_clean(c.get('title'), 40)}：{_clean(c.get('logline'), 80)}"
        for c in existing if isinstance(c, dict)
    ]
    if existing_lines:
        parts.append("【已有方案（不要重复）】\n" + "\n".join(existing_lines))
    parts.append("请输出 1 张全新的方案卡，只输出 JSON 对象。")
    return system, "\n\n".join(parts)


def build_validate_prompt(card: dict, samples: list[dict]) -> tuple[str, str]:
    """轻量可行性验证：只基于拆书库样本判断，无来源的一律标注推断。"""
    has_samples = bool(samples)
    system = "\n".join([
        "你是网文市场分析编辑，负责判断一个选题是否值得写、以及差异化空间在哪。",
        '只输出 JSON 对象：{"market": "同题材已有作品分布（无样本时必须为 null）", '
        '"saturation": "同质化程度（低/中/高 + 一句理由）", '
        '"strengths": ["优势 1"], "blind_spots": ["竞争盲区 1"], '
        '"angle": "差异化切入建议", '
        '"sources": [{"title": "来源作品", "note": "可借鉴点"}], '
        '"inference_flags": ["没有来源、属于推断的判断"]}。',
        "硬性要求：" + ("每条判断尽量对应样本来源；" if has_samples else
                        "拆书库无同题材样本：market 必须为 null、sources 必须为空数组，"
                        "所有判断都列入 inference_flags，严禁编造市场分布；"),
        "只输出 JSON 对象，不要 Markdown 代码块、不要解释文字。",
    ])
    parts = [MARK_VALIDATE, "【方案卡】",
             f"标题：{_clean(card.get('title'), 40)}",
             f"梗概：{_clean(card.get('logline'), 120)}",
             f"核心冲突：{_clean(card.get('core_conflict'), 200)}",
             f"受众：{_clean(card.get('audience'), 80)}",
             f"差异化点：{_clean(card.get('differentiation'), 200)}",
             "【同题材拆书库样本】\n" + _samples_block(samples),
             "请判断这个题已经谁在做、作者凭什么挤进去，只输出 JSON 对象。"]
    return system, "\n\n".join(parts)


def parse_validation(data, has_samples: bool) -> dict:
    """归一可行性验证结果；无样本时强制 market=None、sources=[]。"""
    data = data if isinstance(data, dict) else {}
    strengths = _clean_list(data.get("strengths"), max_items=5, item_limit=120)
    blind_spots = _clean_list(data.get("blind_spots"), max_items=5, item_limit=120)
    flags = _clean_list(data.get("inference_flags"), max_items=8, item_limit=120)
    sources = []
    if has_samples:
        for item in (data.get("sources") or []):
            if not isinstance(item, dict):
                continue
            title = _clean(item.get("title"), 60)
            note = _clean(item.get("note"), 120)
            if title:
                sources.append({"title": title, "note": note})
            if len(sources) >= 5:
                break
    else:
        if "暂无同题材样本" not in " ".join(flags):
            flags.insert(0, "暂无同题材样本，以下均为推断")
    market = data.get("market") if has_samples else None
    return {
        "market": _clean(market, 300) if market else None,
        "saturation": _clean(data.get("saturation"), 120),
        "strengths": strengths,
        "blind_spots": blind_spots,
        "angle": _clean(data.get("angle"), 200),
        "sources": sources,
        "inference_flags": flags,
    }
