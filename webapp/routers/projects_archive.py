# -*- coding: utf-8 -*-
"""R37 设定档案开放与素材库：路由层（鉴权 + HTTP 装配，业务在 archive_service）。

接口决策：档案列表用 `GET /api/projects/{project_id}/author-archive`，
不复用既有 `POST /api/projects/{project_id}/archive`（那是项目归档，语义不同）。
开关 `author_archive` 关闭时这些接口统一 404。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from fastapi import Query
from fastapi.responses import Response

from .. import archive_service as svc


def _open(project_id: str, user: dict):
    """统一：项目权限校验 + 开关校验（关闭即 404）。"""
    _check_project_access(project_id, user)
    store = _find_project(project_id)
    svc.require_enabled(store)
    return store


# ---------------- 档案（静态路径必须先于 /{eid} 注册） ----------------

@app.get("/api/projects/{project_id}/author-archive")
def list_author_archive(project_id: str, kind: str = "", q: str = "",
                        user: dict = Depends(_require_user)):
    """FR-1/FR-3：按类型分组列表 + 名称/别名检索。"""
    store = _open(project_id, user)
    return svc.list_archive(store, kind=kind, query=q)


@app.post("/api/projects/{project_id}/author-archive")
def create_author_archive(project_id: str, payload: dict,
                          user: dict = Depends(_require_user)):
    """FR-2：新增档案条目（写既有 world / canon，不新建状态文件）。"""
    store = _open(project_id, user)
    return svc.create_entity(store, payload)


@app.get("/api/projects/{project_id}/author-archive/export")
def export_author_archive(project_id: str, format: str = Query(default="json"),
                          user: dict = Depends(_require_user)):
    """FR-6：导出 Markdown / JSON（含来源字段）。"""
    store = _open(project_id, user)
    media_type, body = svc.export_archive(store, fmt=format)
    ext = "md" if "markdown" in media_type else "json"
    return Response(content=body, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="author-archive.{ext}"'})


@app.post("/api/projects/{project_id}/author-archive/import")
def import_author_archive(project_id: str, payload: dict,
                          user: dict = Depends(_require_user)):
    """FR-6：导入 JSON 恢复（幂等 upsert）。"""
    store = _open(project_id, user)
    return svc.import_archive(store, payload)


@app.post("/api/projects/{project_id}/author-archive/merge")
def merge_author_archive(project_id: str, payload: dict,
                         user: dict = Depends(_require_user)):
    """FR-2：合并同义条目（别名登记进 canon.terms）。"""
    store = _open(project_id, user)
    return svc.merge_entities(store, payload.get("from") or [], payload.get("into") or "",
                              expected_version=payload.get("expected_version"))


@app.post("/api/projects/{project_id}/author-archive/rebuild")
def rebuild_author_archive(project_id: str, user: dict = Depends(_require_user)):
    """显式重建索引（幂等；章末提交也会自动重建）。"""
    store = _open(project_id, user)
    return svc.rebuild(store)


@app.get("/api/projects/{project_id}/author-archive/{eid}")
def get_author_archive(project_id: str, eid: str, user: dict = Depends(_require_user)):
    """FR-1：条目详情 + 提及章节。"""
    return svc.get_entity(_open(project_id, user), eid)


@app.put("/api/projects/{project_id}/author-archive/{eid}")
def update_author_archive(project_id: str, eid: str, payload: dict,
                          user: dict = Depends(_require_user)):
    """FR-2：编辑条目（`expected_version` 冲突返回 409）。"""
    return svc.update_entity(_open(project_id, user), eid, payload)


@app.delete("/api/projects/{project_id}/author-archive/{eid}")
def delete_author_archive(project_id: str, eid: str, expected_version: str = "",
                          user: dict = Depends(_require_user)):
    """FR-2：删除条目。"""
    return svc.delete_entity(_open(project_id, user), eid, expected_version=expected_version)


# ---------------- 素材库 ----------------

@app.get("/api/projects/{project_id}/materials")
def list_project_materials(project_id: str, user: dict = Depends(_require_user)):
    """FR-4：素材列表（含来源与风险）。"""
    return svc.list_materials(_open(project_id, user))


@app.post("/api/projects/{project_id}/materials")
def import_project_materials(project_id: str, files: list[UploadFile] = File(default=None),
                             text: str = Form(default=""),
                             source_type: str = Form(default="manual"),
                             source_ref: str = Form(default=""),
                             source_note: str = Form(default=""),
                             source_url: str = Form(default=""),
                             license_note: str = Form(default=""),
                             user: dict = Depends(_require_user)):
    """FR-4：导入素材（.txt/.md/.docx ≤2MB 或粘贴文本），登记来源 + 风险排查。"""
    store = _open(project_id, user)
    uploaded: list[tuple[str, bytes]] = []
    for f in files or []:
        uploaded.append((f.filename or "", f.file.read()))
    return svc.import_materials(store, uploaded, text=text, source_type=source_type,
                                source_ref=source_ref, source_note=source_note,
                                source_url=source_url, license_note=license_note)


@app.get("/api/projects/{project_id}/materials/{mid}")
def get_project_material(project_id: str, mid: str, user: dict = Depends(_require_user)):
    """FR-4：素材详情（含原文与风险）。"""
    return svc.get_material(_open(project_id, user), mid)


@app.post("/api/projects/{project_id}/materials/{mid}/adopt")
def adopt_project_material(project_id: str, mid: str, payload: dict | None = None,
                           user: dict = Depends(_require_user)):
    """FR-4：采纳素材为档案条目（默认采纳启发式候选）。"""
    payload = payload or {}
    return svc.adopt_material(_open(project_id, user), mid,
                              items=payload.get("items"),
                              expected_version=payload.get("expected_version"))
