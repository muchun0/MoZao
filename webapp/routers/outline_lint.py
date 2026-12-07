# -*- coding: utf-8 -*-
"""R38 文体适配大纲与节奏可视化：路由占位（R34 批次 0 脚手架）。

本批次只建文件并在 webapp/server.py 登记导入，不注册任何路由；
R38 功能会话在此文件内实现 /api/projects/{id}/outline/lint、/templates、/pacing，
开关 outline_genre_templates / outline_lint。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
