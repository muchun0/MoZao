# -*- coding: utf-8 -*-
"""R35 选题方案与价值验证路由（/api/topics/*）。

开关 topic_solution 关闭时所有新接口 404，建书链路行为保持不变。
propose / validate 不进入计费链路；create-project 复用 POST /api/projects 的建书逻辑。
"""
from __future__ import annotations

from fastapi import Body

from ..core import *  # noqa: F401,F403  共享 app / 鉴权依赖 / 工具
from .. import core_topic as service
from ..core_topic import TopicError


def _fail(exc: TopicError) -> None:
    """业务异常 → HTTP（detail 带 code 前缀，前端可原样展示）。"""
    raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.detail}")


def _require_enabled() -> None:
    if not service.topic_enabled():
        raise HTTPException(status_code=404, detail="选题方案功能未开启")


def _guard_enabled() -> None:
    """依赖级开关守卫：先于鉴权解析，保证关闭态所有新接口一律 404（而非 401）。"""
    if not service.topic_enabled():
        raise HTTPException(status_code=404, detail="选题方案功能未开启")


@app.post("/api/topics/propose")
def topics_propose(req: dict = Body(...), _enabled=Depends(_guard_enabled),
                   user: dict = Depends(_require_user)):
    """一句想法 → 3~5 张方案卡（不计费，仅受每日次数限制）。"""
    _require_enabled()
    try:
        return service.propose(user, req)
    except TopicError as exc:
        _fail(exc)


@app.post("/api/topics/{proposal_id}/expand")
def topics_expand(proposal_id: str, req: dict = Body(...),
                  _enabled=Depends(_guard_enabled), user: dict = Depends(_require_user)):
    """单卡重生成（只替换一张，其余卡不变）。"""
    _require_enabled()
    try:
        return service.expand(user, proposal_id, req)
    except TopicError as exc:
        _fail(exc)


@app.post("/api/topics/{proposal_id}/validate")
def topics_validate(proposal_id: str, req: dict = Body(...),
                    _enabled=Depends(_guard_enabled), user: dict = Depends(_require_user)):
    """轻量可行性验证：来源与推断分开展示，无样本时只给推断。"""
    _require_enabled()
    try:
        return service.validate(user, proposal_id, req)
    except TopicError as exc:
        _fail(exc)


@app.post("/api/topics/{proposal_id}/create-project")
def topics_create_project(proposal_id: str, req: dict = Body(default={}),
                          _enabled=Depends(_guard_enabled), user: dict = Depends(_require_user)):
    """方案卡落地建书（原子：重复提交只建一个项目）。"""
    _require_enabled()
    try:
        return service.create_project(user, proposal_id, req)
    except TopicError as exc:
        _fail(exc)


@app.get("/api/topics")
def topics_list(status: str = "", _enabled=Depends(_guard_enabled),
                user: dict = Depends(_require_user)):
    """我的选题方案列表（按 user_id 隔离）。"""
    _require_enabled()
    try:
        return service.list_topics(user, status)
    except TopicError as exc:
        _fail(exc)
