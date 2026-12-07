# -*- coding: utf-8 -*-
"""R43 隐私脱敏与来源合规：路由层（鉴权 + HTTP 装配，业务在 webapp/privacy_service）。

接口（TECH-R43 §三）：
- GET / PUT /api/projects/{id}/privacy      项目档位与词表
- POST /api/privacy/redact-preview          本地脱敏预览（不落盘、不记日志）
- GET  /api/privacy/terms                   数据用途声明（带版本号）
- GET  /api/projects/{id}/sources           来源清单汇总（供导出/预览）
- PUT  /api/projects/{id}/materials/{mid}/source  补充素材来源字段

开关：`prompt_redaction` 关闭 → privacy / preview 404；`source_registry` 关闭 → sources 404；
两者皆关 → terms 404。导出附带来源清单由 R42 发布包接口按 `include_sources` 触发。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from .. import privacy_service as svc


def _open(project_id: str, user: dict):
    _check_project_access(project_id, user)
    return _find_project(project_id)


@app.get("/api/projects/{project_id}/privacy")
def get_project_privacy(project_id: str, user: dict = Depends(_require_user)):
    store = _open(project_id, user)
    svc.require_redaction(store)
    return svc.load_privacy(store)


@app.put("/api/projects/{project_id}/privacy")
def save_project_privacy(project_id: str, payload: dict,
                         user: dict = Depends(_require_user)):
    return svc.save_privacy(_open(project_id, user), user, payload or {})


@app.post("/api/privacy/redact-preview")
def preview_redaction(payload: dict, user: dict = Depends(_require_user)):
    payload = payload or {}
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise HTTPException(status_code=400, detail="缺少 project_id")
    store = _open(project_id, user)
    text = payload.get("text")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text 必须是字符串")
    return svc.redact_preview(
        store, text,
        level=str(payload.get("redact_level") or ""),
        whitelist=payload.get("name_whitelist"),
        terms=payload.get("custom_terms"),
    )


@app.get("/api/privacy/terms")
def get_privacy_terms(project_id: str = "", user: dict = Depends(_require_user)):
    """有 project_id 时按项目开关判定；没有时退回全局开关（sys_config 覆盖）。"""
    if project_id.strip():
        store = _open(project_id.strip(), user)
        svc.require_privacy(store)
    else:
        from novel_gen.config import NovelConfig
        from ..config_overrides import apply_global_overrides
        cfg = NovelConfig()
        apply_global_overrides(cfg)
        if not (getattr(cfg, "prompt_redaction", False)
                or getattr(cfg, "source_registry", False)):
            raise HTTPException(status_code=404, detail="隐私与来源能力未开启")
    return svc.privacy_terms()


@app.get("/api/projects/{project_id}/sources")
def list_project_sources(project_id: str, user: dict = Depends(_require_user)):
    return svc.collect_sources(_open(project_id, user))


@app.put("/api/projects/{project_id}/materials/{mid}/source")
def update_material_source(project_id: str, mid: str, payload: dict,
                           user: dict = Depends(_require_user)):
    """补齐/修改素材来源（导入时漏填可在列表里补，不留空壳）。"""
    from .. import archive_service
    return archive_service.update_material_source(_open(project_id, user), mid, payload or {})
