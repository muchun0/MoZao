# -*- coding: utf-8 -*-
"""R38 文体适配大纲与节奏可视化：模板 / 节奏 / 结构校验路由。

开关门控（关闭时返回 404，入口在前端同步隐藏）：
- outline_genre_templates：/outline/templates、/outline/pacing
- outline_lint：/outline/lint、/outline/lint/{iid}/ignore、/outline/lint/{iid}/apply
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from .. import outline_lint_service as service
from pydantic import BaseModel, Field


class OutlineLintReq(BaseModel):
    """重新校验开关；默认走同 outline_version 缓存，force=True 才重跑。"""

    force: bool = False


class OutlineLintIgnoreReq(BaseModel):
    reason: str = Field("", max_length=500)


@app.get("/api/projects/{project_id}/outline/templates")
def outline_templates(project_id: str, user: dict = Depends(_require_user)):
    """可用体裁模板（按项目题材给推荐）；开关关闭 → 404。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if not service.feature_on(store, "outline_genre_templates"):
        raise HTTPException(status_code=404, detail="体裁模板功能未开启")
    return service.templates_payload(store)


@app.get("/api/projects/{project_id}/outline/pacing")
def outline_pacing(project_id: str, from_ch: int = 0, to_ch: int = 0,
                   user: dict = Depends(_require_user)):
    """节奏带数据（读时计算，不落盘）；单次最多 200 章。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if not service.feature_on(store, "outline_genre_templates"):
        raise HTTPException(status_code=404, detail="节奏视图功能未开启")
    return service.pacing_payload(store, from_ch=from_ch, to_ch=to_ch)


@app.post("/api/projects/{project_id}/outline/lint")
def outline_lint_run(project_id: str, req: OutlineLintReq | None = None,
                     user: dict = Depends(_require_user)):
    """执行大纲结构校验；同 outline_version 直接返回缓存。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if not service.feature_on(store, "outline_lint"):
        raise HTTPException(status_code=404, detail="大纲结构校验功能未开启")
    return service.run_lint(store, force=bool(req.force) if req else False)


@app.post("/api/projects/{project_id}/outline/lint/{iid}/ignore")
def outline_lint_ignore(project_id: str, iid: str, req: OutlineLintIgnoreReq,
                        user: dict = Depends(_require_user)):
    """标记忽略某条问题并记录原因（结果过期 409）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if not service.feature_on(store, "outline_lint"):
        raise HTTPException(status_code=404, detail="大纲结构校验功能未开启")
    return service.ignore_issue(store, iid, req.reason)


@app.post("/api/projects/{project_id}/outline/lint/{iid}/apply")
def outline_lint_apply(project_id: str, iid: str, user: dict = Depends(_require_user)):
    """按建议生成候选大纲（只追加候选，不覆盖当前大纲）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    if not service.feature_on(store, "outline_lint"):
        raise HTTPException(status_code=404, detail="大纲结构校验功能未开启")
    return service.apply_issue(store, iid)
