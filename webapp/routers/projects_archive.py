# -*- coding: utf-8 -*-
"""R37 设定档案开放与素材库：路由占位（R34 批次 0 脚手架）。

本批次只建文件并在 webapp/server.py 登记导入，不注册任何路由；
R37 功能会话在此文件内实现 /api/projects/{id}/archive、/materials，开关 author_archive。
"""
from ..core import *  # noqa: F401,F403  共享 app / 鉴权 / 项目定位
