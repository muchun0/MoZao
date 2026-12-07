# -*- coding: utf-8 -*-
"""R39 文风指纹与漂移（确定性、零 LLM、零计费）。

指纹字段（TECH-R39）：
- avg_sentence_len：平均句长（按中英文句末标点/换行切句）
- dialogue_ratio：对话字符占比（「」『』“”"" 内字符 / 全文有效字符）
- para_len_p50：段落长度中位数（按行分段；单段退化为全文长度）
- function_word_ratio：功能词字符占比（的/了/着/是/在……）
- metaphor_density：比喻标记密度（像/似/仿佛/如同/宛如/犹如，每千字）

设计要点：
1. 原子写 `projects/{id}/style_fingerprint.json`，复用 `store._write_json`（tmp+replace）。
2. 指纹只统计**正式稿**（`load_chapter` 读 HEAD），候选版本在选定前不参与。
3. 章后增量更新（`update_for_chapter`）只算当前章 + 按字数/段落数加权合并全书，
   避免每章 O(N) 重读全书；`compute_and_save` 用于全量重建。
4. 漂移读时算：优先用缓存指纹，缺失章节即时计算（不落盘），不阻塞接口。
"""
from __future__ import annotations

import re
import statistics
import time
from pathlib import Path

__all__ = [
    "METRICS",
    "compute_metrics",
    "compute_chapter_fingerprint",
    "compute_book_fingerprint",
    "compute_and_save",
    "update_for_chapter",
    "load_fingerprint",
    "fingerprint_path",
    "drift",
]

METRICS = ("avg_sentence_len", "dialogue_ratio", "para_len_p50",
           "function_word_ratio", "metaphor_density")

# 中文功能词（高频、体裁稳定，占比可反映句式口语化程度）
_FUNCTION_WORDS = ("的", "了", "着", "是", "在", "和", "也", "就", "都", "而",
                   "及", "与", "或", "被", "把", "让", "给", "对", "从", "向",
                   "于", "其", "这", "那", "不", "没", "很", "更", "最")

_METAPHOR_WORDS = ("仿佛", "如同", "宛如", "犹如", "好似", "像", "似")

_SENTENCE_RE = re.compile(r"[^。！？!?…\n]+")
_DIALOGUE_RE = re.compile(r"[「『“\"](.*?)[」』”\"]", re.S)
_WHITESPACE_RE = re.compile(r"\s+")


def _effective_chars(text: str) -> int:
    """有效字符数（去掉空白），作为各项比值的统一分母。"""
    return len(_WHITESPACE_RE.sub("", text or ""))


def compute_metrics(text: str) -> dict:
    """计算单段文本的五个指纹指标（空文本返回全 0，供降级展示）。"""
    text = text or ""
    total = _effective_chars(text)
    base = {
        "avg_sentence_len": 0.0, "dialogue_ratio": 0.0, "para_len_p50": 0.0,
        "function_word_ratio": 0.0, "metaphor_density": 0.0,
        "total_chars": total, "sentence_count": 0, "para_count": 0,
    }
    if total <= 0:
        return base

    sentences = [s.strip() for s in _SENTENCE_RE.findall(text) if s.strip()]
    sent_lengths = [_effective_chars(s) for s in sentences]
    sent_lengths = [n for n in sent_lengths if n > 0]
    avg_sent = (sum(sent_lengths) / len(sent_lengths)) if sent_lengths else 0.0

    dialogue_chars = sum(_effective_chars(m) for m in _DIALOGUE_RE.findall(text))

    paragraphs = [p.strip() for p in text.splitlines() if p.strip()]
    para_lengths = [_effective_chars(p) for p in paragraphs if _effective_chars(p) > 0]
    if not para_lengths:
        para_lengths, paragraphs = [total], [text]
    para_p50 = float(statistics.median(para_lengths))

    func_count = sum(text.count(w) for w in _FUNCTION_WORDS)
    metaphor_count = sum(text.count(w) for w in _METAPHOR_WORDS)

    return {
        "avg_sentence_len": round(avg_sent, 2),
        "dialogue_ratio": round(dialogue_chars / total, 4),
        "para_len_p50": round(para_p50, 2),
        "function_word_ratio": round(func_count / total, 4),
        "metaphor_density": round(metaphor_count * 1000.0 / total, 2),
        "total_chars": total,
        "sentence_count": len(sent_lengths),
        "para_count": len(paragraphs),
    }


def _merge(items: list[dict]) -> dict:
    """把逐章指纹合并为全书指纹：均值类按字数加权，段落中位数按段数加权。"""
    usable = [m for m in items if isinstance(m, dict) and int(m.get("total_chars") or 0) > 0]
    if not usable:
        return {**{k: 0 for k in METRICS}, "total_chars": 0,
                "sentence_count": 0, "para_count": 0, "chapter_count": 0}
    total = sum(int(m.get("total_chars") or 0) for m in usable)
    para_total = sum(int(m.get("para_count") or 0) for m in usable)

    def _wavg(key: str) -> float:
        return sum(float(m.get(key) or 0) * int(m.get("total_chars") or 0)
                   for m in usable) / total

    def _pavg(key: str) -> float:
        denom = para_total or len(usable)
        return sum(float(m.get(key) or 0) * int(m.get("para_count") or 1)
                   for m in usable) / denom

    return {
        "avg_sentence_len": round(_wavg("avg_sentence_len"), 2),
        "dialogue_ratio": round(_wavg("dialogue_ratio"), 4),
        "para_len_p50": round(_pavg("para_len_p50"), 2),
        "function_word_ratio": round(_wavg("function_word_ratio"), 4),
        "metaphor_density": round(_wavg("metaphor_density"), 2),
        "total_chars": total,
        "sentence_count": sum(int(m.get("sentence_count") or 0) for m in usable),
        "para_count": para_total,
        "chapter_count": len(usable),
    }


def fingerprint_path(store) -> Path:
    """指纹文件路径：`projects/{id}/style_fingerprint.json`（即 store.dir 下）。"""
    return store.dir / "style_fingerprint.json"


def _chapter_text(store, no: int) -> str:
    ch = store.load_chapter(no)
    return (getattr(ch, "content", "") or "") if ch is not None else ""


def compute_chapter_fingerprint(store, no: int) -> dict:
    """计算单章（正式稿 HEAD）指纹；章不存在返回空指标。"""
    return compute_metrics(_chapter_text(store, no))


def compute_book_fingerprint(store) -> dict:
    """全量重算全书指纹（只统计正式稿）。"""
    items = [compute_metrics(getattr(c, "content", "") or "") for c in store.list_chapters()]
    return _merge(items)


def load_fingerprint(store) -> dict:
    d = store._read_json(fingerprint_path(store), {})
    return d if isinstance(d, dict) else {}


def compute_and_save(store) -> dict:
    """全量重建并原子写指纹文件；返回文件内容。"""
    chapters = {str(c.no): compute_metrics(getattr(c, "content", "") or "")
                for c in store.list_chapters()}
    data = {
        "version": 1,
        "updated_at": int(time.time()),
        "book": _merge(list(chapters.values())),
        "chapters": chapters,
    }
    store._write_json(fingerprint_path(store), data)
    return data


def update_for_chapter(store, no: int) -> dict:
    """章后增量更新：重算本章 + 与已存逐章指纹加权合并全书，再原子写。

    只读本章正文 + 既有指纹文件，避免长篇每章重读全书。
    """
    data = load_fingerprint(store)
    chapters = data.get("chapters")
    if not isinstance(chapters, dict):
        chapters = {}
    chapters[str(no)] = compute_metrics(_chapter_text(store, no))
    data = {
        "version": 1,
        "updated_at": int(time.time()),
        "book": _merge(list(chapters.values())),
        "chapters": chapters,
    }
    store._write_json(fingerprint_path(store), data)
    return data


def _chapter_fp_for_drift(store, no: int, cached: dict) -> dict:
    item = cached.get(str(no)) if isinstance(cached, dict) else None
    if isinstance(item, dict):
        return item
    return compute_chapter_fingerprint(store, no)


def drift(store, from_ch: int, to_ch: int) -> dict:
    """两章之间的文风漂移（读时算）：返回两侧指纹、逐项差值/相对变化与漂移分。

    drift_score = 各指标相对变化绝对值的均值 × 100（越高漂移越大）。
    """
    if from_ch < 1 or to_ch < 1:
        raise ValueError("from_ch / to_ch 必须为正整数")
    if store.load_chapter(from_ch) is None or store.load_chapter(to_ch) is None:
        raise ValueError(f"章节不存在（from_ch={from_ch} to_ch={to_ch}）")
    cached = load_fingerprint(store).get("chapters") or {}
    f_fp = _chapter_fp_for_drift(store, from_ch, cached)
    t_fp = _chapter_fp_for_drift(store, to_ch, cached)

    delta: dict[str, float] = {}
    relative: dict[str, float] = {}
    for key in METRICS:
        base = float(f_fp.get(key) or 0.0)
        cur = float(t_fp.get(key) or 0.0)
        delta[key] = round(cur - base, 4)
        if abs(base) > 1e-9:
            relative[key] = round(abs(cur - base) / abs(base), 4)
        else:
            relative[key] = 0.0 if abs(cur) < 1e-9 else 1.0
    score = round(sum(relative.values()) / len(METRICS) * 100.0, 2)
    return {
        "from_ch": from_ch, "to_ch": to_ch,
        "from": f_fp, "to": t_fp,
        "delta": delta, "relative": relative,
        "drift_score": score,
    }
