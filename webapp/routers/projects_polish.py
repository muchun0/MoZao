# -*- coding: utf-8 -*-
"""R36 分层润色与选句批注核销：路由层（只做 HTTP 输入输出与鉴权）。

全部接口受项目级开关 `polish_tiers` 门控；关闭时返回 404，关闭态整章润色行为不变。
业务编排在 `webapp/polish_service.py`，正文版本写入复用既有章节写通道。
```
POST /api/projects/{id}/chapters/{no}/polish                      创建三档润色会话
GET  /api/projects/{id}/polish/ledger                             核销台账（FR-6）
GET  /api/projects/{id}/polish/{session_id}                       会话与条目状态
POST /api/projects/{id}/polish/{session_id}/items/{iid}/accept    接受一条
POST /api/projects/{id}/polish/{session_id}/items/{iid}/reject    退回一条
POST /api/projects/{id}/polish/{session_id}/apply                 一次写成一个版本
POST /api/projects/{id}/chapters/{no}/rules-check                 规则型检查（零 LLM）
POST /api/projects/{id}/chapters/{no}/compress                    定向压缩
POST /api/projects/{id}/chapters/{no}/expand                      定向扩写
GET  /api/projects/{id}/chapters/{no}/ai-report                   AI 痕迹与重复度报告
```
"""
from fastapi import Body

from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from .. import polish_service
from novel_gen.pipeline.polish.session import BadAnchorError, PolishError, StaleBaseError


def _store_or_404(project_id: str, user: dict):
    """鉴权 + 项目定位 + 开关门控（关闭时映射为 HTTP 404）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    try:
        polish_service.ensure_enabled(store)
    except PolishError as exc:
        _raise_http(exc)
    return store


def _raise_http(exc: Exception):
    """把生成侧业务异常映射为 HTTP（409/404/400/500）。"""
    if isinstance(exc, StaleBaseError):
        raise HTTPException(status_code=409, detail=str(getattr(exc, "detail", exc)))
    if isinstance(exc, BadAnchorError):
        raise HTTPException(status_code=400, detail=str(getattr(exc, "detail", exc)))
    if isinstance(exc, PolishError):
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    raise exc


# ---------- 台账（必须早于 /polish/{session_id} 注册） ----------
@app.get("/api/projects/{project_id}/polish/ledger")
def polish_ledger(project_id: str, ch: int = 0, user: dict = Depends(_require_user)):
    """FR-6 核销台账：返回本项目的润色会话清单与状态计数（不写盘）。"""
    store = _store_or_404(project_id, user)
    return polish_service.ledger(store, chapter_no=ch or None)


@app.get("/api/projects/{project_id}/polish/{session_id}")
def get_polish_session(project_id: str, session_id: str, user: dict = Depends(_require_user)):
    """读取会话、条目状态与当前草稿（草稿由已接受条目实时派生，不落正文副本）。"""
    store = _store_or_404(project_id, user)
    try:
        return polish_service.get_session(store, session_id)
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)


# ---------- 创建三档润色 ----------
@app.post("/api/projects/{project_id}/chapters/{no}/polish")
def create_polish(project_id: str, no: int, req: dict = Body(default=None),
                  user: dict = Depends(_require_user)):
    """FR-1/FR-2：按档位与选区创建润色会话（规则层 + 一次模型调用）。"""
    store = _store_or_404(project_id, user)
    req = req or {}
    try:
        session = polish_service.create_polish_session(
            store, no, req.get("tier") or "L2", scope=req.get("scope"),
            instruction=str(req.get("instruction") or ""))
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)
    return polish_service.session_view(store, session)


# ---------- 逐条核销 ----------
@app.post("/api/projects/{project_id}/polish/{session_id}/items/{iid}/accept")
def accept_polish_item(project_id: str, session_id: str, iid: str,
                       user: dict = Depends(_require_user)):
    """接受一条：只改会话草稿，不新增版本；重复接受幂等。"""
    store = _store_or_404(project_id, user)
    try:
        return polish_service.accept(store, session_id, iid)
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)


@app.post("/api/projects/{project_id}/polish/{session_id}/items/{iid}/reject")
def reject_polish_item(project_id: str, session_id: str, iid: str,
                       req: dict = Body(default=None), user: dict = Depends(_require_user)):
    """退回一条：幂等；退回摘要写入唯一拒绝清单，后续同章不再重复提出。"""
    store = _store_or_404(project_id, user)
    reason = str((req or {}).get("reason") or "")
    try:
        return polish_service.reject(store, session_id, iid, reason)
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)


@app.post("/api/projects/{project_id}/polish/{session_id}/apply")
def apply_polish_session(project_id: str, session_id: str,
                         user: dict = Depends(_require_user)):
    """把已接受条目一次性写成一个版本（source=polish）；无改动时幂等返回当前版本。"""
    store = _store_or_404(project_id, user)
    try:
        return polish_service.apply(store, session_id)
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)


# ---------- 确定性规则检查 ----------
@app.post("/api/projects/{project_id}/chapters/{no}/rules-check")
def polish_rules_check(project_id: str, no: int, req: dict = Body(default=None),
                       user: dict = Depends(_require_user)):
    """FR-3 规则型检查：零模型调用，结果带字符区间与替换建议。"""
    store = _store_or_404(project_id, user)
    try:
        return polish_service.rules_check(store, no, scope=(req or {}).get("scope"))
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)


# ---------- 定向压缩 / 扩写 ----------
@app.post("/api/projects/{project_id}/chapters/{no}/compress")
def polish_compress(project_id: str, no: int, req: dict = Body(default=None),
                    user: dict = Depends(_require_user)):
    """FR-4 定向压缩：对选区精准压缩并回填信息点计数。"""
    store = _store_or_404(project_id, user)
    req = req or {}
    try:
        session = polish_service.create_special_session(
            store, no, mode="compress", scope=req.get("scope"),
            target_chars=int(req.get("target_chars") or 0),
            instruction=str(req.get("instruction") or ""))
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)
    return polish_service.session_view(store, session)


@app.post("/api/projects/{project_id}/chapters/{no}/expand")
def polish_expand(project_id: str, no: int, req: dict = Body(default=None),
                  user: dict = Depends(_require_user)):
    """FR-4 定向扩写：对选区补充感官细节或心理活动。"""
    store = _store_or_404(project_id, user)
    req = req or {}
    try:
        session = polish_service.create_special_session(
            store, no, mode="expand", scope=req.get("scope"),
            target_chars=int(req.get("target_chars") or 0),
            instruction=str(req.get("instruction") or ""))
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)
    return polish_service.session_view(store, session)


# ---------- AI 痕迹与重复度报告 ----------
@app.get("/api/projects/{project_id}/chapters/{no}/ai-report")
def polish_ai_report(project_id: str, no: int, user: dict = Depends(_require_user)):
    """FR-5 只读报告：段落级 AI 痕迹 + 章内重复片段 + 文风量化指标。"""
    store = _store_or_404(project_id, user)
    try:
        return polish_service.ai_report(store, no)
    except (PolishError, BadAnchorError, StaleBaseError) as exc:
        _raise_http(exc)
