# -*- coding: utf-8 -*-
"""R42 发布导出增强与复盘：路由层（鉴权 + HTTP 装配，业务在 webapp/export_service）。

接口（TECH-R42 §三）：
- POST   /api/projects/{id}/export/check       导出前检查（问题清单）
- POST   /api/projects/{id}/export             发布包（zip：四格式 + 封面 + 简介 + 成稿副本）
- GET    /api/projects/{id}/export/presets     内置 + 自定义预设
- POST   /api/projects/{id}/export/presets     保存自定义预设
- POST   /api/projects/{id}/reading-stats      CSV 导入 / 手动录入
- GET    /api/projects/{id}/reading-stats      复盘曲线数据

开关 `export_preset` 关闭 → 导出预设/检查/打包接口 404；
开关 `export_review` 关闭 → 复盘导入/读取接口 404。导出全程只读、不计费。
"""
import json
from urllib.parse import quote

from fastapi import File, Form, UploadFile
from fastapi.responses import Response

from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
from .. import export_service as svc

_MAX_CSV_READ = 2 * 1024 * 1024 + 1


def _open(project_id: str, user: dict):
    """统一：项目权限校验 + 定位（开关校验由各接口按域调用）。"""
    _check_project_access(project_id, user)
    return _find_project(project_id)


# ---------------- 预设 / 检查 / 打包（开关 export_preset） ----------------

@app.get("/api/projects/{project_id}/export/presets")
def list_export_presets(project_id: str, user: dict = Depends(_require_user)):
    return svc.list_presets(user, _open(project_id, user))


@app.post("/api/projects/{project_id}/export/presets")
def save_export_preset(project_id: str, payload: dict, user: dict = Depends(_require_user)):
    return svc.save_preset(user, _open(project_id, user), payload or {})


@app.post("/api/projects/{project_id}/export/check")
def check_export(project_id: str, payload: dict | None = None,
                 user: dict = Depends(_require_user)):
    store = _open(project_id, user)
    svc.require_preset(store)
    ignored = (payload or {}).get("ignored")
    return svc.run_check(store, ignored if isinstance(ignored, list) else [])


@app.post("/api/projects/{project_id}/export")
def export_project(project_id: str, payload: dict | None = None,
                   user: dict = Depends(_require_user)):
    result = svc.export_bundle(user, _open(project_id, user), payload or {})
    filename = result["filename"]
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    return Response(content=result["data"], media_type="application/zip", headers=headers)


# ---------------- 阅读数据回填与复盘（开关 export_review） ----------------

@app.post("/api/projects/{project_id}/reading-stats")
async def import_reading_stats(project_id: str,
                               file: UploadFile | None = File(default=None),
                               rows: str = Form(default=""),
                               user: dict = Depends(_require_user)):
    store = _open(project_id, user)
    svc.require_review(store)
    if file is not None:
        raw = await file.read(_MAX_CSV_READ)
        return svc.import_reading_stats(user, store, filename=str(file.filename or ""),
                                        raw=raw)
    if rows.strip():
        try:
            manual = json.loads(rows)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="rows 不是合法 JSON") from exc
        if not isinstance(manual, list):
            raise HTTPException(status_code=400, detail="rows 必须是数组")
        return svc.import_reading_stats(user, store, manual_rows=manual)
    raise HTTPException(status_code=400, detail="缺少 CSV 文件或手动录入数据")


@app.get("/api/projects/{project_id}/reading-stats")
def get_reading_stats(project_id: str, user: dict = Depends(_require_user)):
    return svc.get_reading_stats(_open(project_id, user))
