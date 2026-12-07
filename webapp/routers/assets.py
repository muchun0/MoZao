# -*- coding: utf-8 -*-
"""R41 创作资产包：路由层（鉴权 + HTTP 装配，业务在 webapp/asset_service）。

接口（TECH-R41 §三）：
- GET    /api/assets?type=                 我的资产列表
- POST   /api/assets/distill               从项目沉淀 {project_id, types:[], name}
- POST   /api/assets/import                上传导入 .mzpack（先校验再确认冲突）
- GET    /api/assets/{id}                  详情（含引用书目）
- PUT    /api/assets/{id}                  编辑（名称、条目）
- DELETE /api/assets/{id}                  删除（有引用时需 force）
- POST   /api/assets/{id}/apply            应用到项目 {project_id, overwrite}
- GET    /api/assets/{id}/export           下载 .mzpack

全部按 user_id 归属校验（越权 403）；开关 asset_pack 关闭时统一 404。
"""
from fastapi import Query
from fastapi.responses import Response

from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from .. import asset_service as svc


def _store_of(project_id: str, user: dict):
    """项目权限校验 + 定位（apply/distill 共用）。"""
    _check_project_access(project_id, user)
    return _find_project(project_id)


# ---------------- 静态路径必须先于 /{ap_id} 注册 ----------------

@app.get("/api/assets")
def list_assets(asset_type: str = Query(default="", alias="type"),
                user: dict = Depends(_require_user)):
    svc.require_enabled()
    return svc.list_assets(user, asset_type=asset_type)


@app.post("/api/assets/distill")
def distill_assets(payload: dict, user: dict = Depends(_require_user)):
    svc.require_enabled()
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise HTTPException(status_code=400, detail="缺少 project_id")
    store = _store_of(project_id, user)
    types = payload.get("types")
    if types is not None and not isinstance(types, list):
        raise HTTPException(status_code=400, detail="types 必须是数组")
    return svc.distill_assets(user, store, types or [], str(payload.get("name") or ""))


@app.post("/api/assets/import")
async def import_asset(file: UploadFile = File(...), name: str = Form(default=""),
                       overwrite: bool = Form(default=False),
                       user: dict = Depends(_require_user)):
    svc.require_enabled()
    filename = str(file.filename or "")
    if not filename.lower().endswith(".mzpack"):
        raise HTTPException(status_code=400, detail="仅支持 .mzpack 资产包")
    raw = await file.read(1024 * 1024 * 20 + 1)  # 单包 ≤ 20 MB
    if len(raw) > 1024 * 1024 * 20:
        raise HTTPException(status_code=413, detail="资产包超过 20 MB 上限")
    return svc.import_bytes(user, raw, name=name, overwrite=overwrite)


# ---------------- 单资产 ----------------

@app.get("/api/assets/{ap_id}")
def get_asset(ap_id: str, user: dict = Depends(_require_user)):
    svc.require_enabled()
    return svc.get_asset(user, ap_id)


@app.put("/api/assets/{ap_id}")
def update_asset(ap_id: str, payload: dict, user: dict = Depends(_require_user)):
    svc.require_enabled()
    return svc.update_asset(user, ap_id, payload)


@app.delete("/api/assets/{ap_id}")
def delete_asset(ap_id: str, force: bool = Query(default=False),
                 user: dict = Depends(_require_user)):
    svc.require_enabled()
    return svc.delete_asset(user, ap_id, force=force)


@app.post("/api/assets/{ap_id}/apply")
def apply_asset(ap_id: str, payload: dict, user: dict = Depends(_require_user)):
    svc.require_enabled()
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise HTTPException(status_code=400, detail="缺少 project_id")
    store = _store_of(project_id, user)
    return svc.apply_asset(user, ap_id, store, overwrite=bool(payload.get("overwrite")))


@app.get("/api/assets/{ap_id}/export")
def export_asset(ap_id: str, user: dict = Depends(_require_user)):
    svc.require_enabled()
    filename, data = svc.export_bytes(user, ap_id)
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
