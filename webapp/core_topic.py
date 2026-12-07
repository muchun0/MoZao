# -*- coding: utf-8 -*-
"""R35 选题方案服务编排：查拆书库 → 调 LLM → 判重 → 落地建书。

边界：本模块不写 SQL（走 webapp/db/topics.py）、不拼正文、不做 HTTP 异常映射；
路由只做鉴权与状态码映射。选题不产生正文，propose/validate 均不计费。
"""
from __future__ import annotations

import shutil
import threading

from fastapi import HTTPException

from novel_gen.config import (LLMConfig, NovelConfig, TOPIC_DAILY_LIMIT,
                              _apply_provider_defaults)
from novel_gen.llm.base import LLMError
from novel_gen.llm.factory import create_llm
from novel_gen.pipeline import topic as topic_pipeline

from . import db
from .config_overrides import apply_global_overrides
from .core_project import _guard_user_input, _user_llm_cfg, resolve_platform_llm
from .core_runtime import PROJECTS_DIR
from .logger import get_logger

logger = get_logger("topic")

__all__ = [
    "TopicError", "topic_enabled", "propose", "expand", "validate",
    "create_project", "list_topics",
]

MAX_SEED_CHARS = topic_pipeline.MAX_SEED_CHARS
_DEFAULT_TOKENS = 3000
_DEFAULT_TEMPERATURE = 0.85

# 同一 proposal 的建书串行化：DB 的 status 原子更新是跨进程唯一性兜底，
# 进程内再加锁避免同一请求并发时白白创建两个项目再回滚。
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class TopicError(Exception):
    """选题业务异常（路由层转换为 HTTP 状态码 + code 前缀）。"""

    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def _lock_for(proposal_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(proposal_id)
        if lock is None:
            lock = _LOCKS[proposal_id] = threading.Lock()
        return lock


# ---------- 开关 / 模型 / 拆书库 ----------

def topic_enabled() -> bool:
    """全局开关 topic_solution（sys_config 覆盖 → 注册表默认 False）。"""
    cfg = NovelConfig()
    apply_global_overrides(cfg)
    return bool(getattr(cfg, "topic_solution", False))


def _llm_for(uid: int):
    """用户自配 Key 优先，否则平台 Key；Key 只从服务端/加密库读取。"""
    try:
        user_cfg = _user_llm_cfg(uid)
        if user_cfg:
            cfg = LLMConfig(
                provider=user_cfg["provider"],
                model=user_cfg.get("model") or "",
                api_key=user_cfg.get("api_key") or "",
                base_url=user_cfg.get("base_url") or "",
                temperature=_DEFAULT_TEMPERATURE,
                max_tokens=_DEFAULT_TOKENS,
            )
            return create_llm(_apply_provider_defaults(cfg))
        return create_llm(resolve_platform_llm(
            temperature=_DEFAULT_TEMPERATURE, max_tokens=_DEFAULT_TOKENS))
    except LLMError as exc:
        logger.warning("选题：模型配置不可用 code=%s detail=%s", exc.code, exc)
        raise TopicError(502, "LLM_CONFIG", "模型配置不可用，可直接手动建书")
    except Exception:
        logger.exception("选题：模型初始化失败")
        raise TopicError(502, "LLM_CONFIG", "模型配置不可用，可直接手动建书")


def _samples(genre: str) -> list[dict]:
    """从 book_teardown 直接取同题材爆款（建书前无项目目录，不读 teardown_material.txt）。"""
    if not genre:
        return []
    try:
        rows = db.list_teardowns(genre=genre, page_size=5).get("items") or []
    except Exception:
        logger.exception("选题：拆书库查询失败（按无样本降级）: genre=%s", genre)
        return []
    return [{"title": r.get("title") or "", "summary": r.get("summary") or "",
             "genre": r.get("genre") or genre} for r in rows]


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _parse_propose_payload(payload) -> dict:
    if not isinstance(payload, dict):
        raise TopicError(400, "BAD_SEED", "请求体格式不正确")
    seed = _clean(payload.get("seed_text"), MAX_SEED_CHARS)
    if not seed:
        raise TopicError(400, "BAD_SEED", "请先输入一句想法")
    return {
        "seed_text": seed,
        "genre": _clean(payload.get("genre"), 32),
        "audience": _clean(payload.get("audience"), 64),
        "reference": _clean(payload.get("reference"), topic_pipeline.MAX_REFERENCE_CHARS),
    }


def _call_json(llm, system: str, user: str) -> dict:
    """一次结构化生成；失败统一转成可读的业务错误（补生成次数由调用方控制）。"""
    try:
        return llm.chat_json(system, user, temperature=_DEFAULT_TEMPERATURE,
                             max_tokens=_DEFAULT_TOKENS, retries=1)
    except LLMError as exc:
        logger.warning("选题：LLM 调用失败 code=%s detail=%s", exc.code, exc)
        raise TopicError(502, "LLM_FAILED", "方案生成失败，可直接手动建书")
    except Exception:
        logger.exception("选题：LLM 调用异常")
        raise TopicError(502, "LLM_FAILED", "方案生成失败，可直接手动建书")


# ---------- FR-1 / FR-2 / FR-5：定向创意发散 + 方案卡 ----------

def propose(user: dict, payload) -> dict:
    """一句想法 → 3~5 张立意不同的方案卡；不计费，仅受每日次数限制。"""
    if not topic_enabled():
        raise TopicError(404, "TOPIC_DISABLED", "选题方案功能未开启")
    req = _parse_propose_payload(payload)
    _guard_user_input(req["seed_text"], "选题想法")
    uid = int(user["id"])
    if db.count_created_today(uid) >= TOPIC_DAILY_LIMIT:
        raise TopicError(429, "TOPIC_RATE_LIMIT",
                         f"今日选题次数已达上限（{TOPIC_DAILY_LIMIT} 次），明天再来或直接手动建书")

    samples = _samples(req["genre"])
    llm = _llm_for(uid)
    system, prompt = topic_pipeline.build_propose_prompt(
        req["seed_text"], req["genre"], req["audience"], req["reference"], samples)
    data = _call_json(llm, system, prompt)
    cards = topic_pipeline.parse_cards(data)

    # 补生成上限 1 次：优先补足数量，其次替换同质化卡（两者共用一次额度）
    if len(cards) < topic_pipeline.MIN_CARDS:
        retry_data = _call_json(llm, system, prompt)
        retry_cards = topic_pipeline.parse_cards(retry_data)
        if len(retry_cards) > len(cards):
            cards = retry_cards
    topic_pipeline.mark_similarity(cards)
    if len(cards) >= topic_pipeline.MIN_CARDS and topic_pipeline.needs_extra(cards):
        system_x, prompt_x = topic_pipeline.build_expand_prompt(
            req["seed_text"], req["genre"], req["audience"], req["reference"],
            samples, cards)
        extra = topic_pipeline.parse_single_card(_call_json(llm, system_x, prompt_x))
        if extra and all(topic_pipeline.similarity(extra, c) <
                         topic_pipeline.SIMILARITY_THRESHOLD for c in cards):
            cards.append(extra)
        topic_pipeline.mark_similarity(cards)

    if len(cards) < topic_pipeline.MIN_CARDS:
        raise TopicError(422, "LLM_EMPTY", "模型未产出足够可用的方案卡，可直接手动建书")
    cards = cards[:topic_pipeline.MAX_CARDS]
    topic_pipeline.mark_similarity(cards)

    genre = _clean(data.get("genre"), 32) or req["genre"]
    audience = _clean(data.get("audience"), 64) or req["audience"]
    proposal_id = db.create_proposal(uid, req["seed_text"], genre, audience, cards)
    logger.info("选题方案生成: uid=%d proposal=%s cards=%d genre=%s",
                uid, proposal_id, len(cards), genre)
    return {"proposal_id": proposal_id, "seed_text": req["seed_text"],
            "genre": genre, "audience": audience, "cards": cards}


def expand(user: dict, proposal_id: str, payload) -> dict:
    """单卡重生成：只替换一张，其余卡逐字保留；已落地（used）后只读。"""
    prop = _owned(proposal_id, int(user["id"]))
    if prop["status"] != "draft":
        raise TopicError(409, "TOPIC_USED", "该方案已用于建书，卡片只读")
    card_id = _clean((payload or {}).get("card_id"), 16) if isinstance(payload, dict) else ""
    if not card_id:
        raise TopicError(400, "BAD_CARD", "缺少 card_id")
    cards = prop["cards"]
    target = next((c for c in cards if c.get("card_id") == card_id), None)
    if target is None:
        raise TopicError(404, "CARD_NOT_FOUND", "方案卡不存在")

    others = [c for c in cards if c.get("card_id") != card_id]
    samples = _samples(prop.get("genre") or "")
    system, prompt = topic_pipeline.build_expand_prompt(
        prop.get("seed_text") or "", prop.get("genre") or "",
        prop.get("audience") or "", "", samples, others)
    card = topic_pipeline.parse_single_card(_call_json(_llm_for(int(user["id"])), system, prompt))
    if card is None:
        raise TopicError(422, "LLM_EMPTY", "模型未产出可用方案卡，请重试")
    card["card_id"] = card_id  # 保持卡槽稳定，前端不需要换 key
    new_cards = [card if c.get("card_id") == card_id else c for c in cards]
    topic_pipeline.mark_similarity(new_cards)
    if not db.update_cards(proposal_id, int(user["id"]), new_cards):
        raise TopicError(409, "TOPIC_USED", "该方案状态已变化，请刷新后重试")
    logger.info("选题方案重生成: uid=%d proposal=%s card=%s",
                int(user["id"]), proposal_id, card_id)
    return {"proposal_id": proposal_id, "card": card, "cards": new_cards}


# ---------- FR-3：轻量可行性验证 ----------

def _merge_sources(parsed: dict, samples: list[dict]) -> dict:
    """样本来源兜底：模型没写 sources 时用拆书库样本回填，保证判断可溯源。"""
    if not samples:
        return parsed
    existing = {s.get("title") for s in parsed.get("sources") or []}
    for s in samples:
        title = _clean(s.get("title"), 60)
        if title and title not in existing:
            parsed["sources"].append({"title": title, "note": "拆书库同题材样本"})
            existing.add(title)
    return parsed


def validate(user: dict, proposal_id: str, payload) -> dict:
    """对选中卡输出市场分布/同质化/优势/盲区/切入建议；无样本时只给推断。"""
    prop = _owned(proposal_id, int(user["id"]))
    card_id = _clean((payload or {}).get("card_id"), 16) if isinstance(payload, dict) else ""
    if not card_id:
        raise TopicError(400, "BAD_CARD", "缺少 card_id")
    card = next((c for c in prop["cards"] if c.get("card_id") == card_id), None)
    if card is None:
        raise TopicError(404, "CARD_NOT_FOUND", "方案卡不存在")

    samples = _samples(prop.get("genre") or "")
    system, prompt = topic_pipeline.build_validate_prompt(card, samples)
    try:
        data = _call_json(_llm_for(int(user["id"])), system, prompt)
    except TopicError:
        if samples:
            raise
        # 冷门题材：模型不可用也不报错，给明确的无样本降级结果
        logger.warning("选题可行性验证：无样本且模型失败，按推断降级: proposal=%s", proposal_id)
        return topic_pipeline.parse_validation({}, False)

    result = topic_pipeline.parse_validation(data, bool(samples))
    if samples:
        result = _merge_sources(result, samples)
    logger.info("选题可行性验证: uid=%d proposal=%s card=%s samples=%d",
                int(user["id"]), proposal_id, card_id, len(samples))
    return result


# ---------- FR-4：方案落地建书 ----------

def _owned(proposal_id: str, uid: int) -> dict:
    prop = db.get_proposal(proposal_id)
    if prop is None:
        raise TopicError(404, "TOPIC_NOT_FOUND", "选题方案不存在或已失效")
    if int(prop.get("user_id") or 0) != uid:
        raise TopicError(403, "FORBIDDEN", "无权访问该选题方案")
    return prop


def _valid_override_keys() -> set[str]:
    from .core_models import ProjectCreateReq
    fields = getattr(ProjectCreateReq, "model_fields", None) or ProjectCreateReq.__fields__
    return set(fields)


def _build_create_req(prop: dict, card: dict, overrides: dict):
    """方案卡 → 建书请求：题材/受众/核心冲突/开篇钩子预填，作者可覆盖任意字段。"""
    from .core_models import ProjectCreateReq

    audience = _clean(card.get("audience") or prop.get("audience"), 80)
    differentiation = _clean(card.get("differentiation"), 200)
    hook = _clean(card.get("opening_hook"), 200)
    plot = _clean(card.get("core_conflict"), 200)
    if hook:
        plot = f"{plot}\n开篇钩子：{hook}"
    base = {
        "title": _clean(card.get("title"), 40) or "未命名选题",
        "genre": _clean(prop.get("genre"), 32) or "自定义",
        "premise": _clean(card.get("logline"), 120),
        "plot_direction": plot,
        "custom_prompt": f"目标读者：{audience}；差异化定位：{differentiation}",
    }
    if isinstance(overrides, dict):
        allowed = _valid_override_keys()
        base.update({k: v for k, v in overrides.items() if k in allowed and v is not None})
    try:
        return ProjectCreateReq(**base)
    except Exception as exc:
        raise TopicError(400, "BAD_OVERRIDES", f"建书参数不合法：{exc}")


def _discard_project(project_id: str) -> None:
    """并发落败时回滚自己刚建的项目（归属记录 + 项目目录），避免留下孤儿项目。"""
    try:
        db.delete_project_owner(project_id)
    except Exception:
        logger.exception("选题建书回滚：删除归属失败 project=%s", project_id)
    try:
        shutil.rmtree(PROJECTS_DIR / project_id, ignore_errors=True)
    except Exception:
        logger.exception("选题建书回滚：删除项目目录失败 project=%s", project_id)


def create_project(user: dict, proposal_id: str, payload) -> dict:
    """方案卡落地建书：复用 POST /api/projects 的逻辑，保证重复提交只建一个项目。"""
    uid = int(user["id"])
    _owned(proposal_id, uid)  # 先做一次存在性/归属校验，避免无意义加锁
    payload = payload if isinstance(payload, dict) else {}
    card_id = _clean(payload.get("card_id"), 16)
    overrides = payload.get("overrides") or {}

    with _lock_for(proposal_id):
        prop = _owned(proposal_id, uid)  # 锁内重读，拿到最新 status
        if prop["status"] == "used":
            existing = prop.get("project_id") or ""
            if existing:
                return {"project_id": existing, "status": "used", "already_used": True}
            raise TopicError(409, "TOPIC_USED", "该方案已用于建书，请到作品列表查看")
        if prop["status"] != "draft":
            raise TopicError(409, "TOPIC_STATUS", "该方案当前不可用于建书")

        cards = prop["cards"]
        card = next((c for c in cards if c.get("card_id") == card_id), None) if card_id else None
        if card is None:
            if card_id:
                raise TopicError(404, "CARD_NOT_FOUND", "方案卡不存在")
            card = cards[0] if cards else None
        if card is None:
            raise TopicError(400, "BAD_CARD", "方案卡为空，无法建书")

        req = _build_create_req(prop, card, overrides)
        from .routers import projects_base  # 延迟导入：复用既有建书路由逻辑
        try:
            result = projects_base.create_project(req, user)
        except HTTPException:
            raise
        except Exception:
            logger.exception("选题落地建书失败: uid=%d proposal=%s", uid, proposal_id)
            raise TopicError(500, "CREATE_FAILED", "建书失败，请重试或直接手动建书")

        project_id = str((result or {}).get("id") or "")
        if not project_id:
            raise TopicError(500, "CREATE_FAILED", "建书失败，请重试或直接手动建书")
        if not db.mark_used(proposal_id, uid, project_id):
            # 跨进程并发被抢先：回滚本次项目，返回已落地的那一个
            _discard_project(project_id)
            fresh = db.get_proposal(proposal_id) or {}
            existing = fresh.get("project_id") or ""
            if existing:
                return {"project_id": existing, "status": "used", "already_used": True}
            raise TopicError(409, "TOPIC_CONFLICT", "该方案已被使用，请刷新后重试")

        logger.info("选题落地建书: uid=%d proposal=%s project=%s",
                    uid, proposal_id, project_id)
        return {"project_id": project_id, "status": "used", "already_used": False,
                "title": (result or {}).get("title", "")}


# ---------- 我的选题 ----------

def list_topics(user: dict, status: str = "") -> dict:
    status = _clean(status, 16)
    if status and status not in ("draft", "used", "archived"):
        raise TopicError(400, "BAD_STATUS", "status 仅支持 draft/used/archived")
    rows = db.list_proposals(int(user["id"]), status)
    return {"items": rows}
